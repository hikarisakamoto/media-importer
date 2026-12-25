"""Offline tests for media_inbox.relay. `media_inbox.security.connection` is replaced by a recorder,
so no upstream is ever dialled: the only sockets are the test's own loopback requests to the relay.
Every name, address, tag and "canary" value is made up here.

    with Relay(clock) as relay:
        local = relay.issue(jid, vetted, size, etag, deadline)   # a security.Vetted on 127.0.0.1
"""

import contextlib
import hashlib
import http.client
import io
import ipaddress
import socket
import time
import unittest
from unittest.mock import patch

from media_inbox import security
from media_inbox.relay import BridgeRelay, Relay, surrogate
from media_inbox.settings import ConfigError, Settings

SIZE = 200_000
DATA = hashlib.shake_256(b"relay fixture").digest(SIZE)
ETAG = '"fixture-strong-tag"'
DATE = "Tue, 03 Mar 2026 09:15:42 GMT"      # an upstream that sends this and no ETag
TOKEN = "canary-target-token-0123456789"
HOST = "files.example.org"
TARGET = "/dl/object.mkv?token=" + TOKEN
PUBLIC = (ipaddress.ip_address("9.9.9.9"), ipaddress.ip_address("2620:fe::9"))
SPAN = (1000, 1999)
NOW = 1_700_000_000.0
JOB = "01JFIXTUREJOB0000000000000"


def upstream(scheme="https", host=HOST, port=443, target=TARGET, addresses=PUBLIC):
    return security.Vetted(security.Destination(scheme, host, port, target), tuple(addresses))


class Reply:
    """What `getresponse()` gives: a status, headers that include some the relay must not pass on, a body."""

    def __init__(self, status, body=b"", headers=()):
        self.status, self.body, self.headers = status, io.BytesIO(body), http.client.HTTPMessage()
        for name, value in (("Content-Length", str(len(body))), ("Set-Cookie", "upstream=canary-upstream-cookie"),
                            ("X-Provider-Trace", "canary-upstream-trace"), ("Server", "canary-upstream-server"),
                            *headers):
            self.headers[name] = value

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.body.close()

    def read(self, amount=-1):
        return self.body.read(amount)

    def getheader(self, name, default=None):
        return self.headers.get(name, default)

    def getheaders(self):
        return list(self.headers.items())


class Provider:
    """Stands in for `security.connection`: records every dial and request, and answers as `mode` says."""

    def __init__(self):
        self.mode, self.code, self.dialled, self.seen, self.closed = "", 302, [], [], 0
        self.validators = [("ETag", ETAG)]      # the validator fields of every 200 and 206

    def __call__(self, vetted, *args, **kwargs):
        self.dialled.append(vetted)
        return Wire(self, vetted)

    def reply(self, headers):
        if self.mode == "redirect":
            return Reply(self.code, b"canary-upstream-body: moved",
                         [("Location", "https://elsewhere.example.org/moved?token=canary-moved-token")])
        if self.mode == "denied":
            return Reply(self.code, b"canary-upstream-body: denied")
        span = headers.get("range")
        if span is None:
            return Reply(200, DATA, self.validators)
        start, _, end = span.removeprefix("bytes=").partition("-")
        start, end = int(start), int(end) if end else SIZE - 1
        return Reply(206, DATA[start:end + 1], [*self.validators, ("Content-Range", f"bytes {start}-{end}/{SIZE}")])


class Wire:
    def __init__(self, provider, vetted):
        self.provider, self.vetted, self.headers = provider, vetted, None

    def request(self, method, target, body=None, headers=None):
        self.headers = {name.lower(): value for name, value in (headers or {}).items()}
        self.provider.seen.append((self.vetted, method, target, body, self.headers))
        if self.provider.mode == "broken":
            raise OSError(f"cannot reach https://{HOST}{TARGET}")

    def getresponse(self):
        return self.provider.reply(self.headers)

    def close(self):
        self.provider.closed += 1


class RelayCase(unittest.TestCase):
    def setUp(self):
        self.out = io.StringIO()
        self.enterContext(contextlib.redirect_stdout(self.out))
        self.enterContext(contextlib.redirect_stderr(self.out))
        self.provider = Provider()
        self.enterContext(patch("media_inbox.security.connection", self.provider))
        self.resolved = self.enterContext(patch("media_inbox.security.system_resolve", side_effect=AssertionError("resolved")))
        self.now = NOW
        self.relay = self.enterContext(Relay(lambda: self.now))
        self.vetted = upstream()
        self.local = self.issue()

    def tearDown(self):
        self.assertNotIn("canary", self.out.getvalue().lower(), "the relay printed a secret")
        self.assertNotIn(HOST, self.out.getvalue(), "the relay printed the upstream")
        self.resolved.assert_not_called()  # the pinned addresses are all the relay may use
        for vetted in self.provider.dialled:
            self.assertEqual(vetted.destination.origin, ("https", HOST, 443))
            self.assertTrue(set(vetted.addresses) <= set(PUBLIC))

    def issue(self, jid=JOB, *, vetted=None, size=SIZE, etag=ETAG, deadline=NOW + 600, **more):
        return self.relay.issue(jid, vetted or self.vetted, size, etag, deadline, **more)

    def get(self, local=None, span="bytes=%d-%d" % SPAN, *, target=None, headers=None):
        """One request to the relay, as the engine makes it. Returns status, lower-cased headers and body."""
        local = local or self.local
        sent = dict(headers or {})
        if span is not None:
            sent["Range"] = span
        connection = http.client.HTTPConnection(str(local.addresses[0]), local.destination.port, timeout=10)
        try:
            connection.request("GET", target or local.destination.target, headers=sent)
            reply = connection.getresponse()
            status, replied, body = reply.status, reply.getheaders(), reply.read()
        finally:
            connection.close()
        head = "\n".join(f"{name}: {value}" for name, value in replied).lower()
        for secret in ("canary", "token", HOST, "/dl/", "9.9.9.9", "2620:fe"):
            self.assertNotIn(secret, head, "an upstream value in the relay's response headers")
        if not 200 <= status < 300:
            self.assertNotIn(b"canary", body.lower(), "a secret in an error body")
            self.assertNotIn(DATA[:16], body, "object bytes in a refusal")
        return status, {name.lower(): value for name, value in replied}, body

    def closed(self):
        """Upstream connections closed so far. The relay closes one just after it has answered the engine."""
        deadline = time.monotonic() + 5
        while self.provider.closed < len(self.provider.dialled) and time.monotonic() < deadline:
            time.sleep(0.01)
        return self.provider.closed

    def refused(self, *args, **kwargs):
        status, headers, _ = self.get(*args, **kwargs)
        self.assertFalse(200 <= status < 400, f"HTTP {status} for a request that must be refused")
        self.assertNotIn("location", headers)
        return status

    # -- what issue() accepts ------------------------------------------------------------------

    def test_issue_gives_a_loopback_destination_that_names_nothing_of_the_upstream(self):
        other = self.issue("01JFIXTUREJOB0000000000001")
        for local in (self.local, other):
            self.assertIs(type(local), security.Vetted)
            destination = local.destination
            self.assertEqual((destination.scheme, destination.host, destination.port),
                             ("http", "127.0.0.1", self.relay.server_port))
            self.assertEqual(local.addresses, (ipaddress.ip_address("127.0.0.1"),))
            self.assertRegex(destination.target, r"^/[A-Za-z0-9_-]{32,}$")  # unguessable, and no query of its own
            pieces = {TOKEN[index:index + 8] for index in range(len(TOKEN) - 7)}
            for secret in (TOKEN, "canary", "token", "?", "/dl/", "object", HOST, "9.9.9.9", *pieces):
                self.assertNotIn(secret, destination.url + repr(local))
        self.assertNotEqual(self.local.destination.target, other.destination.target)
        self.assertEqual(self.provider.dialled, [])  # issuing dials nothing

    def test_issue_refuses_an_upstream_that_is_not_https_on_443(self):
        for scheme, port in (("http", 443), ("http", 80), ("https", 80), ("https", 8443), ("https", 444),
                             ("https", 0), ("ftp", 443), ("HTTPS", 443), ("", 443)):
            with self.subTest(scheme=scheme, port=port), self.assertRaises(ValueError):
                self.issue(vetted=upstream(scheme, HOST, port))

    def test_issue_refuses_addresses_that_are_not_public_or_are_missing(self):
        for address in ("127.0.0.1", "127.0.0.2", "10.0.0.9", "172.16.0.1", "192.168.1.1", "169.254.169.254",
                        "100.64.0.1", "0.0.0.0", "224.0.0.1", "255.255.255.255", "192.0.2.1", "::1", "::",
                        "fe80::1", "fd00::1", "fc00::1", "ff02::1", "2001:db8::1", "::ffff:9.9.9.9",
                        "::ffff:127.0.0.1", "64:ff9b::909:909"):
            private = ipaddress.ip_address(address)
            for addresses in ((private,), (PUBLIC[0], private), (private, PUBLIC[1])):  # one bad answer is enough
                with self.subTest(addresses=addresses), self.assertRaises(ValueError):
                    self.issue(vetted=upstream(addresses=addresses))
        for addresses in ((), []):
            with self.subTest(addresses=addresses), self.assertRaises(ValueError):
                self.issue(vetted=upstream(addresses=addresses))
        for host in ("localhost", "engine.internal", "relay.local"):  # nor a name that is never public
            with self.subTest(host=host), self.assertRaises(ValueError):
                self.issue(vetted=upstream(host=host))
        for literal in ("127.0.0.1", "10.0.0.9", "::1"):  # nor an address literal that vets to itself
            with self.subTest(literal=literal), self.assertRaises(ValueError):
                self.issue(vetted=upstream(host=literal, addresses=(ipaddress.ip_address(literal),)))

    def test_issue_refuses_weak_or_malformed_tags(self):
        for etag in ('W/"fixture-strong-tag"', 'w/"fixture-strong-tag"', 'W/""', "fixture-strong-tag", '"', '""',
                     '"open', 'closed"', '"two" "tags"', '"a", "b"', '"line\r\nX-Injected: 1"', "", None, "*"):
            with self.subTest(etag=etag), self.assertRaises(ValueError):
                self.issue(etag=etag)

    def test_issue_refuses_a_deadline_that_has_passed(self):
        for deadline in (NOW, NOW - 0.001, NOW - 1, NOW - 86400, 0, -1):
            with self.subTest(deadline=deadline), self.assertRaises(ValueError):
                self.issue(deadline=deadline)
        self.now = NOW + 600
        with self.assertRaises(ValueError):
            self.issue()  # the usual deadline, once the clock has reached it

    def test_a_refused_issue_grants_nothing_and_dials_nothing(self):
        for bad in ({"vetted": upstream("http", HOST, 80)}, {"vetted": upstream(addresses=())},
                    {"vetted": upstream(addresses=(ipaddress.ip_address("10.0.0.9"),))},
                    {"etag": 'W/"fixture-strong-tag"'}, {"deadline": NOW - 1}):
            with self.assertRaises(ValueError) as caught:
                self.issue("01JFIXTUREJOB0000000000002", **bad)
            self.assertNotIn("canary", str(caught.exception).lower())
            self.assertNotIn(HOST, str(caught.exception))
        self.assertEqual(self.provider.dialled, [])
        self.assertEqual(self.get()[0], 206)  # and the earlier grant still stands

    # -- what a request does -------------------------------------------------------------------

    def test_a_range_goes_to_the_pinned_upstream_only(self):
        sent = {"Authorization": "Bearer canary-client-auth", "Cookie": "session=canary-client-cookie",
                "X-Api-Key": "canary-client-key", "Referer": "https://inbox.example.org/canary-client-referer"}
        status, headers, body = self.get(headers=sent)
        self.assertEqual((status, body), (206, DATA[SPAN[0]:SPAN[1] + 1]))
        self.assertEqual(headers.get("content-range"), "bytes %d-%d/%d" % (*SPAN, SIZE))
        self.assertEqual(headers.get("content-length"), str(SPAN[1] - SPAN[0] + 1))
        self.assertEqual(headers.get("etag", ETAG), ETAG)
        for name in ("set-cookie", "x-provider-trace", "location"):
            self.assertNotIn(name, headers)
        self.assertEqual(len(self.provider.dialled), 1)
        self.assertIs(self.provider.dialled[0], self.vetted)  # the vetted object itself: same name, same addresses
        (vetted, method, target, payload, forwarded), = self.provider.seen
        self.assertIs(vetted, self.vetted)
        self.assertEqual((method, target, payload), ("GET", TARGET, None))  # the query goes upstream and nowhere else
        self.assertEqual(forwarded.get("range"), "bytes=%d-%d" % SPAN)
        self.assertEqual(forwarded.get("if-match", ETAG), ETAG)
        for name in ("authorization", "cookie", "x-api-key", "referer", "host"):
            self.assertNotIn(name, forwarded)
        self.assertNotIn("canary", "\n".join(forwarded.values()).lower())
        self.assertEqual(self.closed(), 1)

    # -- an upstream that names the identity coding --------------------------------------------

    def test_the_identity_coding_is_accepted_and_never_passed_on(self):
        for coding in ("identity", "Identity"):
            for span, status, body in (("bytes=%d-%d" % SPAN, 206, DATA[SPAN[0]:SPAN[1] + 1]), (None, 200, DATA)):
                with self.subTest(coding=coding, span=span):
                    self.provider.validators = [("ETag", ETAG), ("Content-Encoding", coding)]
                    got, headers, received = self.get(span=span)
                    self.assertEqual((got, received), (status, body))
                    self.assertNotIn("content-encoding", headers)     # the engine refuses the field
        local = self.dated()
        self.provider.validators = [("Last-Modified", DATE), ("Content-Encoding", "identity")]
        got, headers, _ = self.get(local)
        self.assertEqual((got, headers.get("etag")), (206, surrogate(SIZE, DATE)))
        self.assertNotIn("content-encoding", headers)

    def test_any_other_coding_is_refused(self):
        for codings in (["gzip"], ["br"], ["identity, gzip"], [""], ["identity", "identity"], ["identity", "gzip"]):
            with self.subTest(codings=codings):
                self.provider.validators = [("ETag", ETAG), *(("Content-Encoding", coding) for coding in codings)]
                self.assertEqual(self.get()[0], 502)
                self.assertEqual(self.get(span=None)[0], 502)
        self.provider.validators = [("ETag", ETAG), ("Content-Encoding", "identity"), ("Transfer-Encoding", "chunked")]
        self.assertEqual(self.get()[0], 502)

    # -- an upstream without an ETag -----------------------------------------------------------

    def dated(self, date=DATE):
        """A grant for an upstream that sends a Last-Modified date and no ETag."""
        self.provider.validators = [("Last-Modified", DATE)]
        return self.issue(etag=surrogate(SIZE, date), modified=date)

    def test_the_surrogate_tag_is_strong_and_follows_length_and_date(self):
        tag = surrogate(SIZE, DATE)
        self.assertRegex(tag, r'^"lm-[0-9a-f]{40}"$')
        self.assertEqual(tag, surrogate(SIZE, DATE))
        self.assertNotEqual(tag, surrogate(SIZE + 1, DATE))
        self.assertNotEqual(tag, surrogate(SIZE, "Tue, 03 Mar 2026 09:15:43 GMT"))

    def test_a_dated_upstream_is_checked_by_date_and_the_engine_gets_the_surrogate_tag(self):
        local = self.dated()
        for span, status, body in (("bytes=%d-%d" % SPAN, 206, DATA[SPAN[0]:SPAN[1] + 1]), (None, 200, DATA)):
            with self.subTest(span=span):
                self.provider.seen.clear()
                got, headers, received = self.get(local, span)
                self.assertEqual((got, received), (status, body))
                self.assertEqual(headers.get("etag"), surrogate(SIZE, DATE))
                self.assertNotIn("last-modified", headers)      # the engine is given the tag alone
                (_, method, target, _, forwarded), = self.provider.seen
                self.assertEqual((method, target), ("GET", TARGET))
                for name in ("if-match", "if-unmodified-since", "if-range", "if-none-match"):
                    self.assertNotIn(name, forwarded)     # no precondition: the reply's date is checked

    def test_a_dated_upstream_that_changes_or_drops_its_date_is_refused(self):
        local = self.dated()
        for validators in ([("Last-Modified", "Tue, 03 Mar 2026 09:15:43 GMT")], [], [("ETag", ETAG)],
                           [("Last-Modified", DATE), ("Last-Modified", DATE)]):
            with self.subTest(validators=validators):
                self.provider.validators = validators
                self.assertEqual(self.get(local)[0], 502)
                self.assertEqual(self.get(local, None)[0], 502)
        self.provider.validators = [("Last-Modified", DATE), ("ETag", '"new-upstream-tag"')]
        status, headers, _ = self.get(local)     # an ETag the upstream sends as well is not passed on
        self.assertEqual((status, headers.get("etag")), (206, surrogate(SIZE, DATE)))

    def test_an_etag_grant_still_requires_the_etag_whatever_the_date(self):
        self.provider.validators = [("Last-Modified", DATE)]
        self.assertEqual(self.get()[0], 502)
        self.provider.validators = [("ETag", ETAG), ("Last-Modified", DATE)]
        self.assertEqual(self.get()[0], 206)

    def test_a_dated_grant_needs_a_well_formed_date_and_its_own_tag(self):
        for date in ("", "yesterday", "Tue, 03 Mar 2026 09:15:42", "Tue, 03 Mar 2026 09:15:42 UTC",
                     "Tuesday, 03-Mar-26 09:15:42 GMT", "Tue Mar  3 09:15:42 2026", DATE + " ", " " + DATE,
                     DATE + "\r\nX: y", 0):
            with self.subTest(date=date), self.assertRaises(ValueError):
                self.issue("01JFIXTUREJOB0000000000003", etag=surrogate(SIZE, str(date)), modified=date)
        for tag in (ETAG, surrogate(SIZE + 1, DATE), surrogate(SIZE, "Wed, 04 Mar 2026 09:15:42 GMT")):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                self.issue("01JFIXTUREJOB0000000000003", etag=tag, modified=DATE)
        self.assertEqual(self.provider.dialled, [])
        self.assertEqual(self.get()[0], 206)      # the earlier grant still stands

    def test_a_request_without_a_range_returns_the_whole_object(self):
        status, headers, body = self.get(span=None)
        self.assertEqual((status, len(body)), (200, SIZE))
        self.assertEqual(hashlib.sha256(body).digest(), hashlib.sha256(DATA).digest())
        self.assertNotIn("content-range", headers)
        (vetted, method, target, _, forwarded), = self.provider.seen
        self.assertIs(vetted, self.vetted)
        self.assertEqual((method, target), ("GET", TARGET))
        self.assertIn(forwarded.get("range"), (None, "bytes=0-", f"bytes=0-{SIZE - 1}"))

    def test_redirects_are_refused_and_never_followed(self):
        self.provider.mode = "redirect"
        for code in (301, 302, 303, 307, 308):
            self.provider.code = code
            with self.subTest(code=code):
                self.refused()
                self.refused(span=None)
        self.assertEqual(len(self.provider.dialled), 10)  # one dial for each request: no second hop
        self.assertTrue(all(vetted is self.vetted for vetted in self.provider.dialled))
        self.assertEqual({(method, target) for _, method, target, _, _ in self.provider.seen}, {("GET", TARGET)})
        self.assertEqual(self.closed(), 10)
        self.provider.mode = ""
        self.assertEqual(self.get()[0], 206)

    def test_expiry_codes_are_distinct_from_invalid_responses(self):
        self.provider.mode = "denied"
        for code in (401, 403, 410, 404, 416, 503):
            with self.subTest(code=code):
                self.provider.code = code
                status, _, body = self.get()
                self.assertEqual(status, 403 if code in (401, 403, 410) else 502)
                self.assertEqual(body, b"")

    def test_upstream_refusals_and_failures_say_nothing(self):
        self.provider.code = 403
        for mode in ("denied", "broken"):
            self.provider.mode = mode
            with self.subTest(mode=mode):
                self.refused()
                self.refused(span=None)
        self.assertEqual(len(self.provider.dialled), 4)
        self.assertEqual(self.closed(), 4)

    def test_the_query_never_comes_back_and_is_not_accepted_as_a_key(self):
        path = self.local.destination.target
        for target in (TARGET, "/dl/object.mkv", path + "?token=" + TOKEN, path + "?", path + "/",
                       path + "x", path[:-1], "/", "/?token=" + TOKEN, "https://" + HOST + TARGET,
                       f"http://127.0.0.1:{self.relay.server_port}{path}"):
            with self.subTest(target=target[:12]):
                self.refused(target=target)
        for span in ("bytes=0-1,5-6", "bytes=-500", "bytes=5-2", f"bytes={SIZE}-", "items=0-1"):
            with self.subTest(span=span):
                self.refused(span=span)
        self.assertEqual(self.provider.dialled, [])
        self.assertEqual(self.get()[0], 206)

    def test_an_expired_or_replaced_grant_is_refused_without_a_dial(self):
        self.now = NOW + 599
        self.assertEqual(self.get()[0], 206)
        self.now = NOW + 600
        self.refused()
        self.now = NOW
        replacement = self.issue()
        self.assertNotEqual(replacement.destination.target, self.local.destination.target)
        self.refused()
        self.assertEqual(len(self.provider.dialled), 1)
        self.assertEqual(self.get(replacement)[0], 206)

    def test_nothing_answers_after_the_relay_closes(self):
        with Relay(lambda: self.now) as relay:
            local = relay.issue(JOB, self.vetted, SIZE, ETAG, NOW + 600)
            self.assertEqual(self.get(local)[0], 206)
        with self.assertRaises(OSError):
            self.get(local)
        self.assertEqual(self.get()[0], 206)  # the other relay is untouched


class BridgeRelayFromSettings(unittest.TestCase):
    """The bridge relay listens where RELAY_BIND says and serves only RELAY_PEER, the engine."""

    def settings(self, **env):
        return Settings.from_env({"LIBRARY_ID": "37d35b16-9752-4c72-8503-84d0e06b445a",
                                  "PUBLIC_ORIGIN": "https://media.example.test", "TORBOX_AUTH": "query",
                                  "TORBOX_LIFETIME_SECONDS": "600"} | env)

    def ask(self, relay, source):
        """Everything the relay sends to a request for an unknown grant from `source`, up to its close."""
        with socket.create_connection(relay.server_address, timeout=5, source_address=(source, 0)) as connection:
            connection.sendall(b"GET /unknown HTTP/1.1\r\nHost: relay\r\n\r\n")
            received = b""
            while chunk := connection.recv(4096):
                received += chunk
        return received

    def test_the_configured_peer_is_served_and_any_other_refused(self):
        settings = self.settings(RELAY_BIND="127.0.0.1", RELAY_PEER="127.0.0.2")
        relay = self.enterContext(BridgeRelay(time.time, settings.relay_bind, settings.relay_peer, port=0))
        self.assertEqual(relay.server_address[0], "127.0.0.1")
        self.assertTrue(relay.verify_request(None, ("127.0.0.2", 40000)))
        for other in ("127.0.0.1", "127.0.0.3", "10.90.1.2", "10.90.1.3", "::ffff:127.0.0.2", ""):
            with self.subTest(peer=other):
                self.assertFalse(relay.verify_request(None, (other, 40000)))
        self.assertTrue(self.ask(relay, "127.0.0.2").startswith(b"HTTP/1.0 403"))
        self.assertEqual(self.ask(relay, "127.0.0.3"), b"")  # closed unread, no reply

    def test_the_port_stays_fixed(self):
        self.assertEqual(BridgeRelay.PORT, 6801)

    def test_a_missing_address_is_named(self):
        for bind, peer, key in ((None, "10.90.1.2", "RELAY_BIND"), ("10.90.1.3", None, "RELAY_PEER")):
            with self.subTest(key=key), self.assertRaisesRegex(ConfigError, f"^{key}$"):
                BridgeRelay(time.time, bind, peer, port=0)


if __name__ == "__main__":
    unittest.main()
