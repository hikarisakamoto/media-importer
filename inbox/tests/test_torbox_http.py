"""Offline tests for media_inbox.torbox_http.Transport. `security.vet` and `security.connection`
are replaced by recorders, so nothing is resolved and nothing is dialled. Every key, name and address is
made up here.

    api = Transport(gate)                      # gate() -> bool
    status, retry_after, body = api(target, headers)          # a read
    status, retry_after, body = api(target, headers, form)    # the one write
"""

import contextlib
import http.client
import io
import ipaddress
import ssl
import traceback
import unittest
from unittest.mock import patch

from media_inbox import security
from media_inbox.direct import Held, Rejected
from media_inbox.torbox_http import BOUNDARY, Transport

MIB = 1 << 20
KEY = "canary-fixture-key-0123456789"
BEARER = {"Authorization": "Bearer " + KEY}
ORIGIN = ("https", "api.torbox.app", 443)
PUBLIC = (ipaddress.ip_address("9.9.9.9"), ipaddress.ip_address("2620:fe::9"))
LIST = "/v1/api/torrents/mylist?"
CATALOGUE = LIST + "limit=50"
ONE = "/v1/api/torrents/myitem?"
ITEM = ONE + "id=7"
LINK = "/v1/api/torrents/requestdl?"
RESOLVE = LINK + "torrent_id=42&file_id=3&token=" + KEY
PERMITTED = ((CATALOGUE, BEARER), (ITEM, BEARER), (ONE + "id=" + "9" * 19, BEARER), (RESOLVE, {}))
CREATE = "/v1/api/torrents/createtorrent"
FORM = {"magnet": "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567", "add_only_if_cached": "true"}
BODY = b'{"success":true,"data":[]}'
UNSET = object()


class Reply:
    """What `getresponse()` gives. Header pairs are kept as given, duplicates included."""

    def __init__(self, status=200, body=BODY, *pairs, length=True):
        self.status, self.body, self.taken = status, body, 0
        self.headers = self.msg = http.client.HTTPMessage()
        for name, value in ((("Content-Length", str(len(body))),) if length else ()) + pairs:
            self.headers[name] = value

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def close(self):
        pass

    def read(self, amount=None):
        start = self.taken
        self.taken = len(self.body) if amount is None or amount < 0 else min(len(self.body), start + amount)
        return self.body[start:self.taken]

    def getheader(self, name, default=None):
        return self.headers.get(name, default)

    def getheaders(self):
        return list(self.headers.items())


class Wire:
    """Stands in for the pinned connection and records the one request made on it."""

    def __init__(self, case, vetted):
        self.case, self.vetted, self.sent, self.closed = case, vetted, [], 0

    def request(self, method, url, body=None, headers=None, **extra):
        self.case.events.append("request")
        self.sent.append((method, url, body, dict(headers or {}), extra))
        if self.case.fault is not None:
            raise self.case.fault

    def getresponse(self):
        if isinstance(self.case.reply, BaseException):
            raise self.case.reply
        return self.case.reply

    def close(self):
        self.closed += 1


class TransportCase(unittest.TestCase):
    def setUp(self):
        self.open, self.reply, self.fault, self.lookup = True, Reply(), None, None
        self.events, self.asked, self.answers, self.wires = [], [], [], []
        self.output = io.StringIO()
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(contextlib.redirect_stdout(self.output))
        stack.enter_context(contextlib.redirect_stderr(self.output))
        stack.enter_context(patch("media_inbox.torbox_http.security.vet", self.vet))
        stack.enter_context(patch("media_inbox.torbox_http.security.connection", self.dial))
        self.resolver = stack.enter_context(
            patch("media_inbox.torbox_http.security.system_resolve", side_effect=AssertionError("resolver used")))
        self.api = Transport(self.gate)

    def tearDown(self):
        self.resolver.assert_not_called()
        self.assertNotIn(KEY, self.output.getvalue())
        for destination in self.asked:
            self.assertEqual(destination.origin, ORIGIN)
        for wire in self.wires:
            self.assertEqual(len(wire.sent), 1)
            self.assertGreaterEqual(wire.closed, 1)

    def gate(self):
        self.events.append("gate")
        return self.open

    def vet(self, destination, *args, **kwargs):
        self.events.append("vet")
        self.asked.append(destination)
        if isinstance(self.lookup, BaseException):
            raise self.lookup
        if callable(self.lookup):
            self.lookup()
        self.answers.append(security.Vetted(destination, PUBLIC))
        return self.answers[-1]

    def dial(self, vetted, *args, **kwargs):
        self.events.append("connect")
        self.assertIs(vetted, self.answers[-1])  # dialled with the very answer of this call's lookup
        self.wires.append(Wire(self, vetted))
        return self.wires[-1]

    def call(self, target=CATALOGUE, headers=UNSET):
        return self.api(target, dict(BEARER) if headers is UNSET else headers)

    def refused(self, target=CATALOGUE, headers=UNSET):
        """Rejected before any lookup or connection, with no key in the error."""
        with self.assertRaises(Rejected) as caught:
            self.call(target, headers)
        self.assertNotIn(KEY, repr(caught.exception))
        self.assertEqual((self.asked, self.wires), ([], []))

    def invalid(self, reply):
        """One request, answered with something the transport must not hand on."""
        self.reply, before = reply, len(self.wires)
        with self.assertRaises(Rejected) as caught:
            self.call()
        self.assertNotIn(KEY, repr(caught.exception))
        self.assertEqual(len(self.wires), before + 1)  # one dial, nothing followed or retried

    def test_each_permitted_call_goes_to_the_fixed_api_only(self):
        for index, (target, headers) in enumerate(PERMITTED, 1):
            with self.subTest(target=target.replace(KEY, "<key>")):
                self.reply = Reply()
                self.assertEqual(self.api(target, dict(headers)), (200, None, BODY))
                self.assertEqual((len(self.asked), len(self.wires)), (index, index))  # no kept session
                self.assertEqual(self.asked[-1].origin, ORIGIN)
                self.assertEqual(self.wires[-1].sent, [("GET", target, None, headers, {})])
                self.assertEqual(self.wires[-1].closed, 1)

    def test_a_closed_gate_holds_before_lookup_and_connection(self):
        for answer in (False, None, 0, 1, "true", [True]):
            with self.subTest(gate=answer):
                self.open = answer
                for target, headers in PERMITTED:
                    with self.assertRaises(Held):
                        self.api(target, dict(headers))
                self.assertEqual((self.asked, self.wires), ([], []))
        self.open = True
        self.events.clear()
        self.call()
        self.assertEqual(self.events[0], "gate")  # asked again for this call, before anything else
        self.assertLess(self.events.index("vet"), self.events.index("connect"))

    def test_a_gate_that_closes_during_the_lookup_holds_before_connection(self):
        def close():
            self.open = False

        self.lookup = close
        with self.assertRaises(Held):
            self.call()
        self.assertEqual((len(self.asked), self.wires), (1, []))

    def test_a_failed_lookup_dials_nothing(self):
        self.lookup = security.DestinationError("dns")
        with self.assertRaises(Exception) as caught:
            self.call(RESOLVE, {})
        self.assertNotIn(KEY, repr(caught.exception))
        self.assertEqual(self.wires, [])

    def test_other_targets_are_rejected(self):
        listed = ("", "limit=5", "limit=51", "limit=050", "limit=50&offset=50", "limit=50&id=7", "limit=50&limit=50",
                  "limit=50#x", "limit=50 ", "limit=50%20", "LIMIT=50", "limit=50&token=" + KEY,
                  "id=7", "id=" + "9" * 19)       # one item is asked for on its own route only
        single = ("", "limit=50", "id=", "id=abc", "id=-1", "id=1.5", "id=0x7", "id=７", "id=" + "9" * 20,
                  "id=7&id=8", "id=7&limit=50", "id=7&bypass_cache=true", "id=7#x", "id=7 HTTP/1.1",
                  "id=7\r\nX-Injected: 1", "id=7&token=" + KEY, "ID=7")
        paths = ("", "/", "?limit=50", "?id=7", "/v1/api/torrents/mylist", "/v1/api/torrents/myitem",
                 "/v1/api/torrents/myitem/?id=7", "/v1/api/torrents/mylist/?limit=50",
                 "//v1/api/torrents/myitem?id=7", "/v1/api/torrents/../torrents/myitem?id=7",
                 "/v1/api/torrents/%6dyitem?id=7", "/V1/API/TORRENTS/MYITEM?id=7", "/v2/api/torrents/myitem?id=7",
                 "/v1/api/webdl/myitem?id=7", "/v1/api/webdl/mylist?limit=50", "/v1/api/usenet/myitem?id=7",
                 "/v1/api/torrents/torrentinfo?id=7", "/v1/api/user/me?id=7",
                 "/v1/api/torrents/createtorrent?id=7", "/v1/api/torrents/controltorrent?id=7",
                 "https://api.torbox.app" + ITEM, "http://api.torbox.app" + ITEM, "//api.torbox.app" + ITEM,
                 "https://files.example.org" + ITEM, "//files.example.org" + ITEM, " " + ITEM, ITEM + "\n",
                 None, 7, ITEM.encode(), [ITEM])
        for target in (*(LIST + query for query in listed), *(ONE + query for query in single), *paths):
            for headers in (BEARER, {}):
                with self.subTest(target=str(target).replace(KEY, "<key>"), bearer=bool(headers)):
                    self.refused(target, dict(headers))

    # -- the one write: add a torrent by its info hash, only if the provider already holds it ----

    def test_the_add_is_one_fixed_form_posted_to_the_fixed_api(self):
        self.assertEqual(self.api(CREATE, dict(BEARER), dict(FORM)), (200, None, BODY))
        (method, target, body, headers, extra), = self.wires[-1].sent
        self.assertEqual((method, target, extra, self.asked[-1].origin), ("POST", CREATE, {}, ORIGIN))
        self.assertEqual(headers, {**BEARER, "Content-Type": "multipart/form-data; boundary=" + BOUNDARY})
        self.assertEqual(body, (
            f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="magnet"\r\n\r\n{FORM["magnet"]}\r\n'
            f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="add_only_if_cached"\r\n\r\ntrue\r\n'
            f"--{BOUNDARY}--\r\n").encode())
        self.assertNotIn(BOUNDARY.encode(), body.replace(b"--" + BOUNDARY.encode(), b""))
        self.assertEqual(self.wires[-1].closed, 1)

    def test_no_other_form_is_posted(self):
        magnet = FORM["magnet"]
        forms = ({}, {"magnet": magnet}, {"add_only_if_cached": "true"}, dict(FORM, add_only_if_cached="false"),
                 dict(FORM, add_only_if_cached=True), dict(FORM, add_only_if_cached="True"),
                 dict(FORM, as_queued="true"), dict(FORM, seed="1"), dict(FORM, name="x"), dict(FORM, file="x"),
                 dict(FORM, magnet=magnet.upper()), dict(FORM, magnet=magnet[:-1]), dict(FORM, magnet=magnet + "0"),
                 dict(FORM, magnet=magnet + "&dn=name"), dict(FORM, magnet=magnet + "&tr=udp://tracker.example.org"),
                 dict(FORM, magnet=magnet + "\r\n--" + BOUNDARY), dict(FORM, magnet="https://files.example.org/a.torrent"),
                 dict(FORM, magnet=magnet.replace("btih", "btmh")), dict(FORM, magnet=magnet.encode()),
                 dict(FORM, magnet=None), list(FORM.items()), "magnet=" + magnet, b"", 7)
        for form in forms:
            with self.subTest(form=str(form)[:60]):
                with self.assertRaises(Rejected):
                    self.api(CREATE, dict(BEARER), form)
        for target in (CREATE + "?", CREATE + "?add_only_if_cached=false", CREATE + "/", CREATE.upper(),
                       "/v1/api/torrents/asynccreatetorrent", "/v1/api/torrents/controltorrent", CATALOGUE, ITEM,
                       RESOLVE, "/v1/api/webdl/createwebdownload", "https://api.torbox.app" + CREATE):
            with self.subTest(target=target.replace(KEY, "<key>")):
                with self.assertRaises(Rejected):
                    self.api(target, dict(BEARER), dict(FORM))
        for headers in ({}, {"Authorization": "Bearer "}, {"Authorization": KEY}, dict(BEARER, Cookie="a=b"),
                        {"authorization": "Bearer " + KEY}):
            with self.subTest(headers=sorted(headers)):
                with self.assertRaises(Rejected):
                    self.api(CREATE, headers, dict(FORM))
        with self.assertRaises(Rejected):
            self.api(CREATE, dict(BEARER))           # the route without its form
        self.assertEqual((self.asked, self.wires), ([], []))

    def test_the_add_is_gated_and_its_reply_bounded_like_a_read(self):
        self.open = False
        with self.assertRaises(Held):
            self.api(CREATE, dict(BEARER), dict(FORM))
        self.assertEqual((self.asked, self.wires), ([], []))
        self.open = True
        for reply in (Reply(302, b"", ("Location", "https://files.example.org/x")),
                      Reply(200, BODY, ("Content-Encoding", "gzip")), Reply(200, b"x" * (MIB + 1))):
            self.reply = reply
            with self.assertRaises(Rejected):
                self.api(CREATE, dict(BEARER), dict(FORM))
        self.reply = Reply(404, b'{"success":false,"error":"DOWNLOAD_NOT_CACHED"}')
        self.assertEqual(self.api(CREATE, dict(BEARER), dict(FORM))[0], 404)

    def test_other_download_requests_are_rejected(self):
        token = "&token=" + KEY
        queries = ("", "torrent_id=42&file_id=3", "torrent_id=42&file_id=3&token=", "torrent_id=42" + token,
                   "file_id=3" + token, "web_id=42&file_id=3" + token, "torrent_id=abc&file_id=3" + token,
                   "torrent_id=4.2&file_id=3" + token, "torrent_id=&file_id=3" + token,
                   "torrent_id=42&file_id=-1" + token, "torrent_id=42&file_id=３" + token,
                   "torrent_id=%34%32&file_id=3" + token, "torrent_id=" + "9" * 20 + "&file_id=3" + token,
                   "torrent_id=42&torrent_id=43&file_id=3" + token, "torrent_id=42&file_id=3" + token + token,
                   "torrent_id=42&file_id=3" + token + "&redirect=true",
                   "torrent_id=42&file_id=3" + token + "&zip_link=true",
                   "torrent_id=42&file_id=3" + token + "&user_ip=10.0.0.9", "torrent_id=42&file_id=3" + token + "#x",
                   "torrent_id=42&file_id=3" + token + "&", "torrent_id=42&file_id=3&token=a b",
                   "torrent_id=42&file_id=3&token=a+b", "torrent_id=42&file_id=3&token=a%0d%0ab",
                   "torrent_id=42&file_id=3" + token + "\r\nX-Injected: 1")
        for query in queries:
            with self.subTest(query=query.replace(KEY, "<key>")):
                self.refused(LINK + query, {})
        for path in ("/v1/api/webdl/requestdl?", "/v1/api/torrents/requestdl/?", "/v1/api/torrents/requestzip?",
                     "https://api.torbox.app" + LINK, "https://files.example.org" + LINK):
            with self.subTest(path=path):
                self.refused(path + "torrent_id=42&file_id=3" + token, {})

    def test_other_headers_are_rejected(self):
        value = BEARER["Authorization"]
        bad = ({}, None, [], "Authorization: " + value, (("Authorization", value),),
               {"Authorization": KEY}, {"Authorization": "Basic " + KEY}, {"Authorization": "Bearer "},
               {"Authorization": "Bearer a b"}, {"Authorization": value + "\r\nX-Injected: 1"},
               {"Authorization": value + "\n"}, {"Authorization": value + "é"},
               {"Authorization": value.encode()}, {"Authorization": None}, {"Authorization": [value]},
               {**BEARER, "Cookie": "session=fixture"}, {**BEARER, "Host": "files.example.org"},
               {**BEARER, "X-Forwarded-For": "10.0.0.9"}, {**BEARER, "Accept-Encoding": "gzip"},
               {**BEARER, "Range": "bytes=0-0"}, {"Cookie": "session=fixture"})
        for headers in bad:
            for target in (CATALOGUE, ITEM):
                with self.subTest(target=target, headers=repr(headers).replace(KEY, "<key>")):
                    self.refused(target, headers)
        for headers in (dict(BEARER), {"Cookie": "session=fixture"}, {"Host": "files.example.org"}, None, []):
            with self.subTest(target="requestdl", headers=repr(headers).replace(KEY, "<key>")):
                self.refused(RESOLVE, headers)  # the query token is the only credential it may carry

    def test_the_status_and_one_retry_after_are_handed_on(self):
        date = "Wed, 21 Oct 2037 07:28:00 GMT"
        for status, pairs, delay in ((200, (), None), (401, (), None), (403, (), None), (404, (), None),
                                     (429, (("Retry-After", "30"),), "30"), (500, (), None),
                                     (503, (("Retry-After", date),), date)):
            with self.subTest(status=status):
                self.reply = Reply(status, b"fixture body", *pairs)
                self.assertEqual(self.call(), (status, delay, b"fixture body"))
        self.invalid(Reply(429, BODY, ("Retry-After", "30"), ("Retry-After", "1")))

    def test_redirects_are_rejected_and_never_followed(self):
        for status in (300, 301, 302, 303, 304, 307, 308):
            for location in ("https://files.example.org" + ITEM, "https://api.torbox.app" + CATALOGUE, CATALOGUE):
                with self.subTest(status=status, location=location):
                    self.invalid(Reply(status, b"", ("Location", location)))
        self.invalid(Reply(302, b""))

    def test_encoded_replies_are_rejected(self):
        for coding in ("gzip", "br", "deflate", "zstd"):
            with self.subTest(content=coding):
                self.invalid(Reply(200, BODY, ("Content-Encoding", coding)))
        for pairs in ((("Transfer-Encoding", "gzip"),), (("Transfer-Encoding", "gzip, chunked"),),
                      (("Transfer-Encoding", "chunked"), ("Transfer-Encoding", "chunked"))):
            with self.subTest(transfer=pairs):
                self.invalid(Reply(200, BODY, *pairs, length=False))
        self.invalid(Reply(200, BODY, ("Transfer-Encoding", "chunked")))  # with a length as well
        self.reply = Reply(200, BODY, ("Transfer-Encoding", "chunked"), length=False)
        self.assertEqual(self.call(), (200, None, BODY))  # plain chunked framing alone is accepted

    def test_duplicate_or_malformed_lengths_are_rejected(self):
        size = str(len(BODY))
        for values in ((size, size), (size, "1"), ("1", size), ("abc",), ("-1",), ("+" + size,), ("",),
                       (size + ", " + size,), ("9" * 11,)):
            with self.subTest(lengths=values):
                self.invalid(Reply(200, BODY, *(("Content-Length", value) for value in values), length=False))
        self.reply = Reply(200, BODY, ("Content-Length", str(len(BODY) + 5)), length=False)
        with self.assertRaises((Rejected, OSError)):  # a body shorter than declared is never a result
            self.call()

    def test_a_body_over_one_mebibyte_is_rejected(self):
        whole = b"x" * MIB
        for reply in (Reply(200, whole), Reply(200, whole, ("Transfer-Encoding", "chunked"), length=False)):
            with self.subTest(declared="Content-Length" in reply.headers):
                self.reply = reply
                self.assertEqual(self.call(), (200, None, whole))
        self.invalid(Reply(200, whole + b"x"))
        huge = Reply(200, b"x" * (4 * MIB), ("Transfer-Encoding", "chunked"), length=False)
        self.invalid(huge)
        self.assertLess(huge.taken, 2 * MIB)  # the read itself is bounded

    def test_failures_say_nothing_of_the_request(self):
        secret = "cannot reach " + RESOLVE
        for fault, expected in ((ConnectionResetError(secret), OSError), (TimeoutError(secret), OSError),
                                (http.client.BadStatusLine(secret), OSError),
                                (ssl.SSLCertVerificationError(1, secret), Rejected)):
            for stage in ("request", "response"):
                with self.subTest(fault=type(fault).__name__, stage=stage):
                    self.fault, self.reply = (fault, Reply()) if stage == "request" else (None, fault)
                    with self.assertRaises(expected) as caught:
                        self.call(RESOLVE, {})
                    self.assertNotIn(KEY, "".join(traceback.format_exception(caught.exception)))
                    self.assertEqual(self.wires[-1].closed, 1)
        self.fault, self.reply = None, Reply()
        self.assertEqual(self.call(), (200, None, BODY))  # a later call starts afresh


if __name__ == "__main__":
    unittest.main()
