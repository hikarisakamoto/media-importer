"""Offline tests of the direct file adapter with a real queue, link store and driver.

The origin is a scripted stand-in for `direct.request`, DNS is a table, aria2 is a recorder and the
clocks are fixed. `request` itself is exercised against an HTTP listener on 127.0.0.1. Hosts are
documentation names; `TOKEN` stands for anything secret a link or a reply might carry.
"""

import contextlib
import email.utils
import http.client
import http.server
import io
import ipaddress
import itertools
import ssl
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from media_inbox import direct as module
from media_inbox.aria2 import Driver
from media_inbox.db import Conflict, Queue
from media_inbox.direct import Direct, Held, Probe, Rejected, Retry, check, request, retry_after
from media_inbox.inputs import Inputs
from media_inbox.rpc import RpcError, Unguarded
from media_inbox.security import Destination, DestinationError, Vetted

NOW = 1_800_000_000.0
PUBLIC = "93.184.216.34"
TOKEN = "synthetic-token-725"
URL = f"https://files.example.org/{TOKEN}/Some.Title.2026.mkv?sig={TOKEN}"
CDN = f"https://cdn.example.net/store/{TOKEN}/object.mp4?key={TOKEN}"


def head(size=1000, etag='"v1"', **extra):
    headers = {"content-length": str(size), "etag": etag} | extra
    return Probe(200, {key: value for key, value in headers.items() if value is not None})


def part(size=1000, etag='"v1"', **extra):
    """The answer to `Range: bytes=0-0` from an origin that supports ranges."""
    headers = {"content-range": f"bytes 0-0/{size}", "content-length": "1", "etag": etag} | extra
    return Probe(206, {key: value for key, value in headers.items() if value is not None})


def moved(location, status=302):
    return Probe(status, {} if location is None else {"location": location})


class Origin:
    """Scripted replies per (method, URL); every request is recorded."""

    def __init__(self):
        self.routes, self.calls = {}, []

    def __call__(self, method, source, headers):
        url = source.destination.url
        self.calls.append((method, url, dict(headers)))
        reply = self.routes[method, url]
        if isinstance(reply, Exception):
            raise reply
        return reply

    def serve(self, url, head_reply=None, get_reply=None):
        self.routes["HEAD", url] = head() if head_reply is None else head_reply
        self.routes["GET", url] = part() if get_reply is None else get_reply

    def urls(self, method=None):
        return [url for verb, url, _ in self.calls if method in (None, verb)]


class Case(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        key = self.root / "key"
        key.write_text("0f" * 32 + "\n")  # a fixed synthetic key
        self.now = NOW
        self.queue = Queue(self.root / "jobs.db", clock=lambda: self.now, jitter=lambda: 0)
        self.inputs = Inputs(self.queue, key)
        self.rows, self.sent, self.open = {}, [], True
        self.rpc = mock.Mock()
        self.rpc.snapshot.side_effect = lambda: dict(self.rows)
        self.rpc.call.side_effect = self.engine
        self.storage = mock.Mock(maximum=120 << 30)
        self.storage.healthy.return_value = True
        self.storage.admit.return_value = True
        (self.root / "incoming").mkdir()
        self.driver = Driver(self.queue, self.rpc, storage=self.storage, gate=lambda *_: self.open,
                             incoming=self.root / "incoming", clock=itertools.count(step=5).__next__)
        self.origin = Origin()
        self.names, self.lookups = {}, []
        self.direct = Direct(self.inputs, self.driver, resolve=self.lookup, send=self.origin)

    def lookup(self, host, port):
        self.lookups.append(host)
        answer = self.names.get(host, [PUBLIC])
        if isinstance(answer, Exception):
            raise answer
        return answer

    def engine(self, method, *arguments):
        """Stands for aria2: accepts addUri and reports the transfer as active."""
        if method != "addUri":
            return "OK"
        urls, options = arguments
        self.sent.append((urls, dict(options)))
        self.rows[options["gid"]] = {"gid": options["gid"], "dir": options["dir"], "status": "active",
                                     "completedLength": "0", "totalLength": options["expected-size"],
                                     "errorCode": None}
        return options["gid"]

    def submit(self, url=URL, **serve):
        job = self.inputs.direct(url, submitter="fixture")
        self.origin.serve(url, **serve)
        return job

    def row(self, job):
        return self.queue.get(job)

    def outcome(self, job):
        row = self.row(job)
        return row["state"], row["last_error_code"]

    def dump(self):
        with self.queue._connection() as db:
            return "\n".join(db.iterdump())


class Resolve(Case):
    def test_ranged_file_is_dispatched(self):
        job = self.submit()
        self.direct.tick()
        self.assertEqual(self.outcome(job), ("downloading", None))
        self.assertEqual(self.origin.calls, [("HEAD", URL, {}), ("GET", URL, {"Range": "bytes=0-0"})])
        (urls, options), = self.sent
        self.assertEqual(urls, [URL])
        self.assertEqual((options["out"], options["expected-size"], options["expected-etag"], options["continue"]),
                         ("media.mkv", "1000", '"v1"', "false"))
        self.assertEqual(options["dir"], f"/downloads/{job}")
        row = self.row(job)
        self.assertEqual((row["transfer_name"], row["expected_size"], row["attempts"]), ("media.mkv", 1000, 0))
        self.assertRegex(row["transfer_identity"], r"\A[0-9a-f]{64}\Z")
        self.direct.tick()
        self.assertEqual(len(self.sent), 1)   # a downloading job is not probed again
        self.assertEqual(len(self.origin.calls), 2)

    def test_no_head_support_falls_back_to_the_ranged_get(self):
        for status in (405, 501):
            with self.subTest(head=status):
                url = f"https://files.example.org/{status}/a.mkv"
                job = self.submit(url, head_reply=Probe(status, {"content-type": "text/html"}))
                self.direct.tick()
                self.assertEqual(self.outcome(job), ("downloading", None))
                self.assertEqual(self.origin.urls("GET")[-1], url)
                self.assertEqual(self.sent[-1][1]["expected-size"], "1000")

    def test_no_head_and_no_ranges_uses_the_full_reply_length(self):
        job = self.submit(head_reply=Probe(405), get_reply=head(size=4096))
        self.direct.tick()
        self.assertEqual(self.outcome(job), ("downloading", None))
        self.assertEqual(self.sent[0][1]["expected-size"], "4096")
        transfers = []
        other = self.submit("https://files.example.org/b.mkv", head_reply=Probe(501), get_reply=head(size=4096))
        with mock.patch.object(self.driver, "dispatch", side_effect=lambda jid, transfer: transfers.append(transfer)):
            self.direct.tick()
        self.assertEqual((transfers[0].size, transfers[0].range_verified), (4096, False))
        self.assertEqual(self.row(other)["state"], "resolving")

    def test_a_date_is_reported_only_when_head_and_get_agree_and_reaches_no_engine_option(self):
        date, later = "Wed, 21 Oct 2026 07:28:00 GMT", "Thu, 22 Oct 2026 07:28:00 GMT"
        dated = {"last-modified": date}
        cases = {"both": (head(**dated), part(**dated), date), "get only": (head(), part(**dated), date),
                 "no head": (Probe(405), part(**dated), date), "head only": (head(**dated), part(), None),
                 "they differ": (head(**{"last-modified": later}), part(**dated), None),
                 "malformed": (head(), part(**{"last-modified": "21 Oct 2026"}), None), "none": (head(), part(), None)}
        for number, (name, (first, second, expected)) in enumerate(cases.items()):
            with self.subTest(replies=name):
                job = self.submit(f"https://files.example.org/{number}/a.mkv", head_reply=first, get_reply=second)
                transfers = []
                with mock.patch.object(self.driver, "dispatch", side_effect=lambda jid, transfer: transfers.append(transfer)):
                    self.direct.tick()
                (transfer,) = transfers
                self.assertEqual((transfer.modified, transfer.etag, transfer.range_verified), (expected, '"v1"', True))
                self.assertNotIn("modified", repr(transfer))
                self.queue.request_control(job, "cancel")
                self.queue.finish_control(job, "cancel")
        job = self.submit(head_reply=head(**dated), get_reply=part(**dated))
        self.direct.tick()
        self.assertEqual(self.outcome(job), ("downloading", None))
        self.assertNotIn("07:28:00", repr(self.sent[-1]))   # the engine is told the ETag alone
        self.assertNotIn(date, self.dump())

    def test_head_without_metadata_is_enough(self):
        job = self.submit(head_reply=Probe(200))
        self.direct.tick()
        self.assertEqual(self.outcome(job), ("downloading", None))

    def test_range_not_satisfiable(self):
        job = self.submit(get_reply=Probe(416, {"content-range": "bytes */0"}))
        self.direct.tick()
        self.assertEqual(self.outcome(job), ("failed", "invalid-response"))
        other = self.submit("https://files.example.org/b.mkv", head_reply=Probe(405),
                            get_reply=Probe(416, {"content-range": "bytes */1000"}))
        self.direct.tick()
        self.assertEqual(self.outcome(other), ("failed", "invalid-response"))
        self.assertEqual(self.sent, [])

    def test_statuses(self):
        cases = {
            401: ("failed", "link-expired-resubmit"), 403: ("failed", "link-expired-resubmit"),
            410: ("failed", "link-expired-resubmit"), 404: ("failed", "object-missing"),
            408: ("queued", None), 429: ("queued", None), 500: ("queued", None), 502: ("queued", None),
            503: ("queued", None), 599: ("queued", None),
            204: ("failed", "invalid-response"), 304: ("failed", "invalid-response"),
            400: ("failed", "invalid-response"), 416: ("failed", "invalid-response"),
            451: ("failed", "invalid-response"), 100: ("failed", "invalid-response"),
        }
        for method in ("HEAD", "GET"):
            for status, expected in cases.items():
                with self.subTest(method=method, status=status):
                    url = f"https://files.example.org/{method}/{status}/a.mkv"
                    reply = Probe(status, {"content-length": "1000"})
                    job = self.submit(url, **({"head_reply": reply} if method == "HEAD" else {"get_reply": reply}))
                    self.direct.tick()
                    self.assertEqual(self.outcome(job), expected)
                    self.assertEqual(self.row(job)["attempts"], 1 if expected[0] == "queued" else 0)
                    if method == "HEAD":
                        self.assertNotIn(url, self.origin.urls("GET"))   # no GET after a refused HEAD
                    self.now += 7200   # let the retried ones come due; they are refused again below
                    self.origin.serve(url, head_reply=Probe(404))
                    self.direct.tick()
                    self.assertEqual(self.row(job)["state"], "failed")
        self.assertEqual(self.sent, [])

    def test_invalid_headers(self):
        ok = part()
        cases = {
            "head is partial": (Probe(206, {"content-range": "bytes 0-0/1000", "content-length": "1"}), ok),
            "head has a range": (head(**{"content-range": "bytes 0-999/1000"}), ok),
            "head is chunked": (head(**{"transfer-encoding": "chunked"}), ok),
            "head is compressed": (head(**{"content-encoding": "gzip"}), ok),
            "head is a web page": (head(**{"content-type": "text/html; charset=utf-8"}), ok),
            "no content-range": (None, Probe(206, {"content-length": "1"})),
            "unknown total": (None, part(**{"content-range": "bytes 0-0/*"})),
            "zero total": (None, part(size=0)),
            "leading zero": (None, part(**{"content-range": "bytes 0-0/01000"})),
            "twenty digits": (None, part(**{"content-range": "bytes 0-0/" + "9" * 20})),
            "negative total": (None, part(**{"content-range": "bytes 0-0/-5"})),
            "wider range": (None, part(**{"content-range": "bytes 0-1/1000"})),
            "other range": (None, part(**{"content-range": "bytes 5-5/1000"})),
            "other unit": (None, part(**{"content-range": "items 0-0/1000"})),
            "trailing text": (None, part(**{"content-range": "bytes 0-0/1000, bytes 1-1/1000"})),
            "part longer than one byte": (None, part(**{"content-length": "1000"})),
            "part without length": (None, part(**{"content-length": None})),
            "part is chunked": (None, part(**{"transfer-encoding": "chunked"})),
            "part is compressed": (None, part(**{"content-encoding": "br"})),
            # The engine fetches a direct link itself and refuses the field whatever it says.
            "part names the identity coding": (None, part(**{"content-encoding": "identity"})),
            "head names the identity coding": (head(**{"content-encoding": "identity"}), ok),
            "full reply with a range": (None, head(**{"content-range": "bytes 0-999/1000"})),
            "full reply without length": (None, Probe(200, {"etag": '"v1"'})),
            "full reply, length zero": (None, head(size=0)),
            "full reply, length not a number": (None, head(size="1e3")),
            "full reply, length with sign": (None, head(size="+1000")),
            "full reply, two lengths": (None, head(size="1000, 1000")),
            "full reply is chunked": (None, head(**{"transfer-encoding": "chunked"})),
            "web page": (None, part(**{"content-type": "text/html"})),
            "plain text": (None, part(**{"content-type": "TEXT/Plain; charset=utf-8"})),
            "json": (None, part(**{"content-type": "application/json"})),
            "hls playlist": (None, part(**{"content-type": "application/vnd.apple.mpegurl"})),
            "dash manifest": (None, part(**{"content-type": " application/dash+xml ;q=1"})),
        }
        for number, (name, (head_reply, get_reply)) in enumerate(cases.items()):
            with self.subTest(case=name):
                job = self.submit(f"https://files.example.org/{number}/a.mkv", head_reply=head_reply,
                                  get_reply=get_reply)
                self.direct.tick()
                self.assertEqual(self.outcome(job), ("failed", "invalid-response"))
        self.assertEqual(self.sent, [])

    def test_harmless_content_types_pass(self):
        for number, mime in enumerate(("video/x-matroska", "application/octet-stream", "binary/octet-stream", "")):
            with self.subTest(mime=mime):
                job = self.submit(f"https://files.example.org/{number}/a.mkv",
                                  get_reply=part(**{"content-type": mime}))
                self.direct.tick()
                self.assertEqual(self.outcome(job), ("downloading", None))

    def test_head_and_get_must_describe_the_same_object(self):
        cases = {
            "length": (head(size=999), part(size=1000)),
            "length against a full reply": (head(size=999), head(size=1000)),
            "validator": (head(etag='"v1"'), part(etag='"v2"')),
            "validator strength": (head(etag='W/"v1"'), part(etag='"v1"')),
            "validator only on head": (head(etag='"v1"'), part(etag=None)),
        }
        for number, (name, (head_reply, get_reply)) in enumerate(cases.items()):
            with self.subTest(changed=name):
                job = self.submit(f"https://files.example.org/{number}/a.mkv", head_reply=head_reply,
                                  get_reply=get_reply)
                self.direct.tick()
                self.assertEqual(self.outcome(job), ("failed", "invalid-response"))
        self.assertEqual(self.sent, [])

    def test_weak_or_malformed_validators_are_not_trusted(self):
        for number, etag in enumerate(('W/"v1"', "v1", '""', '"a b"', '"a"b"', '"' + "x" * 257 + '"', '"café"', None)):
            with self.subTest(etag=etag):
                job = self.submit(f"https://files.example.org/{number}/a.mkv", head_reply=head(etag=etag),
                                  get_reply=part(etag=etag))
                self.direct.tick()
                self.assertEqual(self.outcome(job), ("downloading", None))
                self.assertNotIn("expected-etag", self.sent[-1][1])
                self.assertIsNone(self.row(job)["transfer_identity"])   # nothing to resume against

    def test_oversized_file_waits_for_space(self):
        job = self.submit(head_reply=head(size=2**62), get_reply=part(size=2**62))
        self.direct.tick()
        self.assertEqual(self.outcome(job), ("waiting-space", None))
        self.assertEqual(self.sent, [])

    def test_names_come_from_a_fixed_list(self):
        cases = {
            "/a/Film.2026.MKV": "media.mkv", "/a/film.mp4?name=x.avi": "media.mp4", "/a/film.m2ts": "media.m2ts",
            "/a/film.webm": "media.webm", "/a/film.ts": "media.ts", "/a/film.mov": "media.mov",
            "/a/film.m4v": "media.m4v", "/a/film.avi": "media.avi",
            "/a/film": "media.unknown", "/a/film.exe": "media.unknown", "/a/film.mkv.exe": "media.unknown",
            "/a/film.mkv/": "media.unknown", "/a/get?file=film.mkv": "media.unknown", "/": "media.unknown",
            "/a/film.mkv%00.html": "media.unknown", "/a/..%2f..%2fetc%2fpasswd": "media.unknown",
        }
        for path, expected in cases.items():
            with self.subTest(path=path):
                url = f"https://names.example.org{path}"
                job = self.submit(url, get_reply=part(**{"content-disposition": 'attachment; filename="../x.sh"'}))
                self.direct.tick()
                self.assertEqual(self.outcome(job), ("downloading", None))
                self.assertEqual(self.sent[-1][1]["out"], expected)
                self.queue.request_control(job, "cancel")   # free the way for the next case
                self.rows.clear()
                self.driver.poll()

    def test_a_stored_profile_name_is_ignored(self):
        # The column stays in the schema; an older database may hold a name in it. No credential
        # is ever added: the job is fetched like any other direct link.
        job = self.submit()
        with self.queue._write() as db:
            db.execute("UPDATE jobs SET auth_profile='site' WHERE id=?", (job,))
        self.direct.tick()
        self.assertEqual(self.outcome(job), ("downloading", None))
        self.assertNotIn("header", self.sent[-1][1])

    def test_lost_link_key(self):
        lost = self.submit("https://files.example.org/lost.mkv")
        self.inputs.key.unlink()
        self.direct.tick()
        self.assertEqual(self.outcome(lost), ("failed", "link-expired-resubmit"))
        self.assertEqual(self.origin.calls, [])


class RetryAfter(Case):
    def date(self, seconds):
        return email.utils.formatdate(NOW + seconds, usegmt=True)

    def test_values(self):
        cases = {
            "120": 120, "0": 0, "007": 7, "9999999999": 9999999999,
            self.date(7200): 7200, self.date(1): 1, self.date(0): 0, self.date(-3600): 0,
            email.utils.formatdate(NOW + 600): 0,                                 # "-0000": no zone given
            email.utils.format_datetime(email.utils.localtime(email.utils.parsedate_to_datetime(self.date(600)))): 600,
            "Wed, 21 Oct 2026 07:28:00": 0,                                       # no zone: not a moment
            "Sun Nov  6 08:49:37 2094": 0,                                        # asctime carries no zone
            "": 0, " ": 0, "soon": 0, "-5": 0, "+5": 0, "1.5": 0, "1e3": 0, "12 seconds": 0, "0x10": 0,
            "99999999999": 0, "٣٠": 0, "Thu, 99 Abc 9999 99:99:99 GMT": 0,
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(retry_after(value, NOW), expected)
        self.assertEqual(retry_after("Sunday, 06-Nov-94 08:49:37 GMT", NOW), 0)   # RFC 850 form, long past

    def test_http_date_sets_the_earliest_retry(self):
        for method in ("HEAD", "GET"):
            for status in (429, 503):
                with self.subTest(method=method, status=status):
                    self.now = NOW
                    url = f"https://files.example.org/{method}/{status}/a.mkv"
                    busy = Probe(status, {"retry-after": self.date(7200)})
                    job = self.submit(url, **({"head_reply": busy} if method == "HEAD" else {"get_reply": busy}))
                    self.direct.tick()
                    row = self.row(job)
                    self.assertEqual((row["state"], row["attempts"], row["next_attempt_at"]),
                                     ("queued", 1, NOW + 7200))
                    seen = len(self.origin.calls)
                    self.now = NOW + 7199
                    self.direct.tick()
                    self.assertEqual(len(self.origin.calls), seen)   # not due: the origin is left alone
                    self.origin.serve(url)
                    self.now = NOW + 7200
                    self.direct.tick()
                    self.assertEqual(self.outcome(job), ("downloading", None))

    def test_past_absent_and_unreadable_dates_use_the_normal_backoff(self):
        for number, value in enumerate((self.date(-60), None, "soon", "Wed, 21 Oct 2026 07:28:00", "30")):
            with self.subTest(value=value):
                job = self.submit(f"https://files.example.org/{number}/a.mkv",
                                  get_reply=Probe(503, {} if value is None else {"retry-after": value}))
                self.direct.tick()
                self.assertEqual(self.row(job)["next_attempt_at"], NOW + 60)   # first backoff step, no jitter

    def test_delay_in_seconds_and_the_longer_of_the_two(self):
        job = self.submit(get_reply=Probe(429, {"retry-after": "900"}))
        self.direct.tick()
        self.assertEqual(self.row(job)["next_attempt_at"], NOW + 900)

    def test_check_carries_only_the_delay(self):
        with self.assertRaises(Retry) as caught:
            check(Probe(503, {"retry-after": self.date(90), "location": URL}), NOW)
        self.assertEqual(caught.exception.args, (90,))
        with self.assertRaises(Retry) as caught:
            check(Probe(500), NOW)
        self.assertEqual(caught.exception.args, (0,))


class Redirects(Case):
    def chain(self, *hops, final=None):
        """Serve first -> ... -> last for both methods, with the file at the last URL."""
        for current, following in zip(hops, hops[1:]):
            self.origin.serve(current, head_reply=moved(following), get_reply=moved(following))
        self.origin.serve(hops[-1], **(final or {}))

    def test_final_location_is_what_the_engine_gets(self):
        job = self.inputs.direct(URL, submitter="fixture")
        self.chain(URL, "https://files.example.org/moved/a.mkv", CDN,
                   final={"head_reply": head(etag='"cdn"'), "get_reply": part(etag='"cdn"')})
        self.direct.tick()
        self.assertEqual(self.outcome(job), ("downloading", None))
        (urls, options), = self.sent
        self.assertEqual(urls, [CDN])
        self.assertEqual((options["out"], options["expected-etag"]), ("media.mp4", '"cdn"'))   # the final path names it
        self.assertEqual(self.origin.urls("HEAD"), [URL, "https://files.example.org/moved/a.mkv", CDN])
        self.assertEqual(self.origin.urls("GET"), [URL, "https://files.example.org/moved/a.mkv", CDN])
        self.assertTrue(all(headers == {"Range": "bytes=0-0"} for verb, _, headers in self.origin.calls
                            if verb == "GET"))
        self.assertTrue(all(headers == {} for verb, _, headers in self.origin.calls if verb == "HEAD"))

    def test_every_redirect_status_and_relative_locations(self):
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status=status):
                url = f"https://files.example.org/{status}/a.mkv"
                job = self.inputs.direct(url, submitter="fixture")
                reply = moved(f"../moved/{status}.mkv?v=1", status)
                self.origin.serve(url, head_reply=reply, get_reply=reply)
                self.origin.serve(f"https://files.example.org/moved/{status}.mkv?v=1")
                self.direct.tick()
                self.assertEqual(self.outcome(job), ("downloading", None))
                self.assertEqual(self.sent[-1][0], [f"https://files.example.org/moved/{status}.mkv?v=1"])

    def test_identity_follows_the_final_location(self):
        first = self.inputs.direct(URL, submitter="fixture")
        self.chain(URL, CDN)
        self.direct.tick()
        identity = self.row(first)["transfer_identity"]
        self.rows[self.row(first)["aria2_gid"]].update(status="error", errorCode="22")
        self.direct.tick()                       # the engine's failure sends the job back for a new probe
        self.now += 3600
        self.chain(URL, "https://mirror.example.net/object.mp4")
        self.direct.tick()                       # same validator at another location: not the same object
        self.assertEqual(self.outcome(first)[0], "review")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.row(first)["transfer_identity"], identity)

    def test_unsafe_targets_are_never_requested(self):
        targets = {
            "plain http": "http://files.example.org/a.mkv",
            "private address": "https://10.0.0.9/a.mkv",
            "loopback": "https://127.0.0.1/a.mkv",
            "metadata address": "//169.254.169.254/latest/a.mkv",
            "carrier-grade NAT": "https://100.64.0.7/a.mkv",
            "IPv6 loopback": "https://[::1]/a.mkv",
            "mapped IPv4": "https://[::ffff:10.0.0.9]/a.mkv",
            "decimal address": "https://2130706433/a.mkv",
            "local name": "https://localhost/a.mkv",
            "internal name": "https://nas.home.arpa/a.mkv",
            "credentials": f"https://user:{TOKEN}@cdn.example.net/a.mkv",
            "other port": "https://cdn.example.net:8080/a.mkv",
            "other scheme": "ftp://cdn.example.net/a.mkv",
            "file scheme": "file:///etc/passwd",
            "addon host": "https://addon.strem.fun/a.mkv",
            "addon route": "https://cdn.example.net/resolve/a.mkv",
            "empty": "",
            "blank": "   ",
            "missing": None,
            "control characters": "https://cdn.example.net/a.mkv\r\nX-Injected: 1",
            "not ASCII": "https://cdn.example.net/café.mkv",
        }
        for method in ("HEAD", "GET"):
            for number, (name, target) in enumerate(targets.items()):
                with self.subTest(method=method, target=name):
                    url = f"https://files.example.org/{method}/{number}/a.mkv"
                    job = self.inputs.direct(url, submitter="fixture")
                    replies = {"head_reply": moved(target)} if method == "HEAD" else {"get_reply": moved(target)}
                    self.origin.serve(url, **replies)
                    self.origin.calls.clear()
                    self.direct.tick()
                    self.assertEqual(self.outcome(job), ("failed", "unsafe-source"))
                    self.assertEqual(set(self.origin.urls()), {url})
        self.assertEqual(self.sent, [])
        self.assertNotIn(TOKEN, self.dump())

    def test_redirect_to_a_name_with_a_private_answer(self):
        job = self.inputs.direct(URL, submitter="fixture")
        self.chain(URL, "https://rebind.example.net/a.mkv")
        self.names["rebind.example.net"] = [PUBLIC, "192.168.1.10"]
        self.direct.tick()
        self.assertEqual(self.outcome(job), ("failed", "unsafe-source"))
        self.assertEqual(self.origin.urls(), [URL])

    def test_redirect_limit(self):
        job = self.inputs.direct(URL, submitter="fixture")
        hops = [URL] + [f"https://files.example.org/hop/{n}.mkv" for n in range(1, 8)]
        self.chain(*hops)
        self.direct.tick()
        self.assertEqual(self.outcome(job), ("failed", "unsafe-source"))
        self.assertEqual(self.origin.urls(), hops[:6])   # the request and five redirects, HEAD only
        again = "https://files.example.org/loop.mkv"
        loop = self.submit(again, head_reply=moved(again), get_reply=moved(again))
        self.origin.calls.clear()
        self.direct.tick()
        self.assertEqual(self.outcome(loop), ("failed", "unsafe-source"))
        self.assertEqual(self.origin.urls(), [again] * 6)

    def test_five_redirects_are_allowed(self):
        job = self.inputs.direct(URL, submitter="fixture")
        self.chain(URL, *[f"https://files.example.org/hop/{n}.mkv" for n in range(1, 6)])
        self.direct.tick()
        self.assertEqual(self.outcome(job), ("downloading", None))
        self.assertEqual(self.sent[0][0], ["https://files.example.org/hop/5.mkv"])

    def test_redirect_to_a_stream_or_provider_page_is_refused(self):
        targets = {
            "hls playlist": "https://cdn.example.net/a/master.m3u8",
            "dash manifest": "https://cdn.example.net/a/manifest.mpd",
            "stream route": "https://cdn.example.net/stream/a.mkv",
            "provider host": "https://store.torbox.app/a.mkv",
            "request route": "https://cdn.example.net/requestdl/a.mkv",
        }
        for number, (name, target) in enumerate(targets.items()):
            with self.subTest(target=name):
                url = f"https://files.example.org/{number}/a.mkv"
                job = self.inputs.direct(url, submitter="fixture")
                self.origin.serve(url, head_reply=moved(target), get_reply=moved(target))
                self.direct.tick()               # must not raise: one bad link cannot stop the worker
                self.assertEqual(self.outcome(job), ("failed", "unsafe-source"))
                self.assertNotIn(target, self.origin.urls())
        self.assertEqual(self.sent, [])


class Unsafe(Case):
    def test_private_answers_for_the_stored_name(self):
        answers = {
            "private": ["10.0.0.5"], "loopback": ["127.0.0.1"], "link-local": ["169.254.169.254"],
            "carrier-grade NAT": ["100.64.0.1"], "IPv6 loopback": ["::1"], "unique local": ["fd00::1"],
            "mapped IPv4": ["::ffff:93.184.216.34"], "NAT64": ["64:ff9b::a00:1"], "unspecified": ["0.0.0.0"],
            "multicast": ["224.0.0.1"], "one of two": [PUBLIC, "10.0.0.9"], "not an address": ["files.example.org"],
        }
        for number, (name, answer) in enumerate(answers.items()):
            with self.subTest(answer=name):
                host = f"n{number}.example.org"
                job = self.submit(f"https://{host}/a.mkv")
                self.names[host] = answer
                self.direct.tick()
                expected = ("queued", None) if name == "not an address" else ("failed", "unsafe-source")
                self.assertEqual(self.outcome(job), expected)
        self.assertEqual(self.origin.calls, [])
        self.assertEqual(self.sent, [])

    def test_lookup_failures_are_retried(self):
        for number, answer in enumerate((OSError("synthetic"), [], TimeoutError())):
            with self.subTest(answer=repr(answer)):
                host = f"d{number}.example.org"
                job = self.submit(f"https://{host}/a.mkv")
                self.names[host] = answer
                self.direct.tick()
                row = self.row(job)
                self.assertEqual((row["state"], row["attempts"], row["next_attempt_at"]), ("queued", 1, NOW + 60))
        self.assertEqual(self.origin.calls, [])

    def test_answer_that_turns_private_before_the_get(self):
        job = self.submit()
        answers = iter(([PUBLIC], ["10.0.0.9"]))
        self.direct.dns = lambda host, port: next(answers)
        self.direct.tick()
        self.assertEqual(self.outcome(job), ("failed", "unsafe-source"))
        self.assertEqual(self.origin.urls(), [URL])   # the HEAD only

    def test_transport_faults(self):
        cases = {
            "untrusted certificate": (ssl.SSLCertVerificationError(1, f"mismatch {TOKEN}"), ("failed", "unsafe-source")),
            "tls failure": (ssl.SSLError(1, "handshake"), ("queued", None)),
            "refused": (ConnectionRefusedError(111, "refused"), ("queued", None)),
            "timeout": (TimeoutError("timed out"), ("queued", None)),
            "reset": (ConnectionResetError(104, "reset"), ("queued", None)),
            "bad status line": (http.client.BadStatusLine(f"junk {TOKEN}"), ("queued", None)),
            "truncated": (http.client.IncompleteRead(b""), ("queued", None)),
            "duplicate header": (Rejected("invalid-response"), ("failed", "invalid-response")),
        }
        for method in ("HEAD", "GET"):
            for number, (name, (fault, expected)) in enumerate(cases.items()):
                with self.subTest(method=method, fault=name):
                    url = f"https://files.example.org/{method}/{number}/a.mkv"
                    job = self.submit(url, **({"head_reply": fault} if method == "HEAD" else {"get_reply": fault}))
                    self.direct.tick()
                    self.assertEqual(self.outcome(job), expected)
                    self.assertEqual(self.row(job)["attempts"], int(expected[0] == "queued"))
        self.assertEqual(self.sent, [])
        self.assertNotIn(TOKEN, self.dump())

    def test_stored_link_is_vetted_again(self):
        """A link accepted under an older policy is checked against today's before any request."""
        job = self.submit("https://files.example.org:8443/a.mkv")
        strict = Direct(Inputs(self.queue, self.inputs.key, module.security.Policy(allowed_ports=frozenset({443}))),
                        self.driver, resolve=self.lookup, send=self.origin)
        strict.tick()
        self.assertEqual(self.outcome(job), ("failed", "unsafe-source"))
        self.assertEqual(self.origin.calls, [])

    def test_address_literals_are_refused_before_any_request(self):
        """A literal passes the submission's form check; its address is judged when the job is resolved."""
        jobs = [self.submit(url) for url in ("https://10.0.0.9/a.mkv", "https://127.0.0.1/a.mkv",
                                             "https://169.254.169.254/a.mkv", "https://[::1]/a.mkv")]
        self.direct.tick()
        for job in jobs:
            self.assertEqual(self.outcome(job), ("failed", "unsafe-source"))
        self.assertEqual((self.origin.calls, self.lookups, self.sent), ([], [], []))

    def test_unsafe_links_are_refused_at_submission(self):
        for url in ("http://files.example.org/a.mkv", "https://localhost/a.mkv", "https://2130706433/a.mkv",
                    f"https://user:{TOKEN}@files.example.org/a.mkv", "https://files.example.org:22/a.mkv",
                    "https://files.example.org/a/master.m3u8", "https://files.example.org/a.mkv#frag",
                    "https://files.example.org/stream/a.mkv", "file:///etc/passwd"):
            with self.subTest(url=url.replace(TOKEN, "…")):
                with self.assertRaises(ValueError) as caught:
                    self.inputs.direct(url, submitter="fixture")
                self.assertNotIn(TOKEN, str(caught.exception))
        self.assertEqual(self.queue.pending(), [])


class Recheck(Case):
    def fail_download(self, job, code="22"):
        self.rows[self.row(job)["aria2_gid"]].update(status="error", errorCode=code)

    def test_successful_recheck_costs_an_attempt_and_waits(self):
        job = self.submit()
        self.direct.tick()
        self.fail_download(job)
        self.direct.tick()   # the engine's GET failed; HEAD and the ranged GET still succeed
        row = self.row(job)
        self.assertEqual((row["state"], row["attempts"], row["last_error_code"], row["next_attempt_at"]),
                         ("queued", 1, None, NOW + 60))
        self.assertEqual(len(self.sent), 1)                # no second start in the same pass
        self.assertEqual(len(self.origin.calls), 4)        # but the source was probed again
        self.now = NOW + 59
        self.direct.tick()
        self.assertEqual((len(self.sent), len(self.origin.calls)), (1, 4))
        self.now = NOW + 60
        self.direct.tick()
        self.assertEqual(self.outcome(job), ("downloading", None))
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.sent[1][0], [URL])
        self.assertNotEqual(self.sent[0][1]["gid"], self.sent[1][1]["gid"])

    def test_a_source_that_always_probes_well_cannot_loop_forever(self):
        job = self.submit()
        self.direct.tick()
        delays = []
        for _ in range(20):
            if self.row(job)["state"] != "downloading":
                break
            self.fail_download(job)
            self.direct.tick()
            row = self.row(job)
            if row["state"] == "queued":
                delays.append(row["next_attempt_at"] - self.now)
                self.now = row["next_attempt_at"]
                self.direct.tick()
        self.assertEqual(self.outcome(job), ("failed", "retry-exhausted"))
        self.assertEqual(self.row(job)["attempts"], 8)
        self.assertEqual(len(self.sent), 8)                # the first start and seven restarts
        self.assertEqual(delays, [60, 120, 240, 480, 960, 1920, 3600])
        calls = len(self.origin.calls)
        self.now += 86400
        self.direct.tick()
        self.assertEqual((len(self.sent), len(self.origin.calls)), (8, calls))

    def test_recheck_that_finds_the_link_gone(self):
        for number, (reply, expected) in enumerate((
                (Probe(403), ("failed", "link-expired-resubmit")), (Probe(410), ("failed", "link-expired-resubmit")),
                (Probe(404), ("failed", "object-missing")), (Probe(503, {"retry-after": "300"}), ("queued", None)))):
            with self.subTest(status=reply.status):
                self.now = NOW
                url = f"https://files.example.org/{number}/a.mkv"
                job = self.submit(url)
                self.direct.tick()
                self.fail_download(job)
                self.origin.serve(url, get_reply=reply)
                self.direct.tick()
                self.assertEqual(self.outcome(job), expected)
                if expected[0] == "queued":
                    self.assertEqual(self.row(job)["next_attempt_at"], NOW + 300)

    def test_recheck_that_finds_another_object_goes_to_review(self):
        changes = {"validator": {"etag": '"v2"'}, "length": {"size": 2000}, "validator dropped": {"etag": None}}
        for number, (name, change) in enumerate(changes.items()):
            with self.subTest(changed=name):
                url = f"https://files.example.org/{number}/a.mkv"
                job = self.submit(url)
                self.direct.tick()
                started = len(self.sent)
                self.fail_download(job)
                self.direct.tick()
                self.now = self.row(job)["next_attempt_at"]
                self.origin.serve(url, head_reply=head(**change), get_reply=part(**change))
                self.direct.tick()
                self.assertEqual(self.outcome(job)[0], "review")
                self.assertEqual(len(self.sent), started)   # never restarted over the old partial

    def test_other_engine_errors_do_not_ask_for_a_recheck(self):
        job = self.submit()
        self.direct.tick()
        self.fail_download(job, code="2")                    # a timeout: plain retry
        self.direct.tick()
        row = self.row(job)
        self.assertEqual((row["state"], row["attempts"], row["last_error_code"]), ("queued", 1, None))
        self.assertEqual(len(self.origin.calls), 2)          # not probed in that pass
        self.now = row["next_attempt_at"]
        self.direct.tick()
        self.assertEqual(self.outcome(job), ("downloading", None))


class Gates(Case):
    def test_closed_gate_holds_everything(self):
        job = self.submit()
        self.open = False
        self.direct.tick()
        self.assertEqual(self.outcome(job), ("queued", None))
        self.assertEqual((self.origin.calls, self.lookups), ([], []))
        self.open = True
        self.direct.tick()
        self.assertEqual(self.outcome(job), ("downloading", None))

    def test_gate_closing_between_the_probes_stops_before_the_next_request(self):
        job = self.submit()
        self.driver.gate = lambda *_: not self.origin.calls
        self.direct.tick()
        row = self.row(job)
        self.assertEqual((row["state"], row["attempts"], row["last_error_code"]), ("resolving", 0, None))
        self.assertEqual(self.origin.calls, [("HEAD", URL, {})])
        self.assertEqual(self.lookups, ["files.example.org"])   # the GET's lookup was not made
        self.assertEqual(self.sent, [])
        with self.assertRaises(Held):
            self.driver.gate = lambda *_: False
            self.direct.resolve(self.row(job))
        self.driver.gate = lambda *_: True
        self.direct.tick()
        self.assertEqual(self.outcome(job), ("downloading", None))

    def test_gate_closing_after_the_lookup_sends_nothing(self):
        job = self.submit()
        self.driver.gate = lambda *_: not self.lookups
        self.direct.tick()
        self.assertEqual(self.outcome(job), ("resolving", None))
        self.assertEqual((self.lookups, self.origin.calls, self.sent), (["files.example.org"], [], []))

    def test_unhealthy_storage_holds_new_work(self):
        job = self.submit()
        self.storage.healthy.return_value = False
        self.direct.tick()
        self.assertEqual(self.outcome(job), ("queued", None))
        self.assertEqual(self.origin.calls, [])

    def test_a_download_paused_by_a_lapse_starts_again_with_no_request(self):
        job = self.submit()
        self.direct.tick()
        (gid,) = self.rows
        self.open = False
        with contextlib.redirect_stderr(io.StringIO()):
            self.direct.tick()                       # the poll pauses the transfer
            self.rpc.call.assert_called_with("forcePause", gid)
            self.rows[gid]["status"] = "paused"
            self.direct.tick()
            self.assertEqual(self.outcome(job), ("paused", "paused-by-inbox"))
            self.open = True
            self.direct.tick()                       # the inbox's own resume removes the paused transfer
            self.rpc.call.assert_called_with("forceRemove", gid)
            del self.rows[gid]
            self.direct.tick()                       # then the link is probed and sent again
        self.assertEqual(self.outcome(job), ("downloading", None))
        self.assertEqual([options["dir"] for _, options in self.sent], [f"/downloads/{job}"] * 2)

    def test_only_direct_jobs_without_pending_intent_are_taken(self):
        other = self.inputs.torbox(7, None, submitter="fixture")
        held = self.submit("https://files.example.org/held.mkv")
        self.queue.request_control(held, "cancel")
        self.rpc.snapshot.side_effect = None
        self.rpc.snapshot.return_value = {}
        with mock.patch.object(self.driver, "poll") as poll:
            self.direct.tick()
            poll.assert_called_once_with()            # reconciliation comes first
        self.assertEqual(self.row(other)["state"], "queued")
        self.assertEqual(self.row(held)["control"], "cancel")
        self.assertEqual(self.origin.calls, [])
        self.assertTrue(Direct.matches({"provider": "direct"}))
        for provider in ("torbox", None, "volatile"):
            self.assertFalse(Direct.matches({"provider": provider}))

    def test_one_bad_source_does_not_block_the_next(self):
        bad = self.submit("https://files.example.org/bad.mkv", get_reply=Probe(404))
        good = self.submit("https://files.example.org/good.mkv")
        self.direct.tick()
        self.assertEqual(self.outcome(bad), ("failed", "object-missing"))
        self.assertEqual(self.outcome(good), ("downloading", None))


class Isolation(Case):
    """One job's dispatch conflict holds that job for a person and leaves the rest of the pass alone."""

    def test_a_symlinked_staging_folder_sends_only_its_job_to_review(self):
        bad = self.submit("https://files.example.org/bad.mkv")
        good = self.submit("https://files.example.org/good.mkv")
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        (self.root / "incoming" / bad).symlink_to(elsewhere)
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            self.direct.tick()
        row = self.row(bad)
        self.assertEqual((row["state"], row["review_reason"], row["control"]), ("review", "dispatch-refused", None))
        self.assertEqual(self.outcome(good), ("downloading", None))
        self.assertEqual([options["dir"] for _, options in self.sent], [f"/downloads/{good}"])
        self.assertEqual(errors.getvalue(), f"media-inbox: job {bad} needs review (dispatch-refused)\n")
        self.assertEqual(list(elsewhere.iterdir()), [])
        self.queue.request_control(bad, "cancel")       # a person can then discard it
        self.driver.poll()
        self.assertEqual(self.row(bad)["state"], "cancelled")
        self.assertTrue((self.root / "incoming" / bad).is_symlink())

    def test_a_transfer_still_in_the_engine_holds_only_its_job(self):
        bad = self.submit("https://files.example.org/bad.mkv")
        good = self.submit("https://files.example.org/good.mkv")
        self.rows["0123456789abcdef"] = {"gid": "0123456789abcdef", "dir": f"/downloads/{bad}",
                                         "status": "paused", "completedLength": "0", "totalLength": "1000",
                                         "errorCode": None}
        with mock.patch.object(self.driver, "poll"), contextlib.redirect_stderr(io.StringIO()):
            self.direct.tick()
        self.assertEqual((self.row(bad)["state"], self.row(bad)["review_reason"]), ("review", "dispatch-refused"))
        self.assertEqual(self.outcome(good), ("downloading", None))

    def test_an_engine_without_the_guard_holds_every_job_and_refuses_none(self):
        first = self.submit("https://files.example.org/first.mkv")
        second = self.submit("https://files.example.org/second.mkv")
        self.rpc.ensure_guard.side_effect = Unguarded
        with contextlib.redirect_stderr(io.StringIO()):
            for _ in range(3):
                self.direct.tick()
        # The gate is closed before any probe: nothing is asked of the source or the engine.
        self.assertEqual((self.origin.calls, self.sent), ([], []))
        self.assertEqual([self.outcome(first), self.outcome(second)], [("queued", None)] * 2)

        # The guard is lost after the probes, under the dispatch: the pass ends as for an engine outage.
        def lost(*_, **__):
            if any(method == "GET" for method, *_ in self.origin.calls):
                raise Unguarded

        self.rpc.ensure_guard.side_effect = lost
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(RpcError):
            self.direct.tick()
        self.assertTrue(self.origin.calls)
        self.assertEqual(self.sent, [])
        for job in (first, second):
            row = self.row(job)
            self.assertIn(row["state"], {"queued", "resolving"})
            self.assertEqual((row["review_reason"], row["attempts"]), (None, 0))

        self.rpc.ensure_guard.side_effect = None    # the right engine again: both go out
        self.direct.tick()
        self.assertEqual([self.outcome(first), self.outcome(second)], [("downloading", None)] * 2)

    def test_a_gate_closing_under_the_dispatch_holds_the_pass(self):
        first = self.submit("https://files.example.org/first.mkv")
        second = self.submit("https://files.example.org/second.mkv")
        def closing(*_):
            self.open = False
            raise Conflict("Transfer gates closed")

        # Open for the pass and both probes; the driver's own check finds it closed.
        with mock.patch.object(self.driver, "_check", side_effect=closing), \
                contextlib.redirect_stderr(io.StringIO()) as errors:
            self.direct.tick()
        self.assertEqual(self.outcome(first), ("resolving", None))
        self.assertEqual(self.outcome(second), ("queued", None))
        self.assertEqual((self.sent, errors.getvalue()), ([], ""))

    def test_a_conflict_after_a_control_leaves_the_job_to_the_poll(self):
        job = self.submit()
        real = self.driver.dispatch

        def raced(jid, transfer):
            self.queue.request_control(jid, "cancel")
            return real(jid, transfer)

        with mock.patch.object(self.driver, "dispatch", side_effect=raced), \
                contextlib.redirect_stderr(io.StringIO()) as errors:
            self.direct.tick()
        row = self.row(job)
        self.assertEqual((row["state"], row["control"], row["review_reason"]), ("resolving", "cancel", None))
        self.assertEqual(errors.getvalue(), "")

    def test_storage_faults_still_end_the_pass(self):
        self.submit("https://files.example.org/first.mkv")
        second = self.submit("https://files.example.org/second.mkv")
        with mock.patch.object(module.Direct, "resolve", side_effect=[mock.DEFAULT, None]), \
                mock.patch.object(self.driver, "dispatch", side_effect=OSError(28, "No space left")):
            with self.assertRaises(OSError):
                self.direct.tick()
        self.assertEqual(self.outcome(second), ("queued", None))


class Redaction(Case):
    def test_nothing_secret_reaches_state_text_or_errors(self):
        transfers = []
        dispatch = self.driver.dispatch
        self.driver.dispatch = lambda jid, transfer: (transfers.append(transfer), dispatch(jid, transfer))[1]
        ok = self.inputs.direct(URL, submitter="fixture")
        self.origin.serve(URL, head_reply=moved(CDN), get_reply=moved(CDN))
        self.origin.serve(CDN, head_reply=head(etag=f'"{TOKEN}"', **{"set-cookie": f"s={TOKEN}"}),
                          get_reply=part(etag=f'"{TOKEN}"', **{"content-disposition": f'filename="{TOKEN}.mkv"'}))
        refused = self.submit(f"https://files.example.org/{TOKEN}/gone.mkv?sig={TOKEN}", get_reply=Probe(403))
        unsafe = self.submit(f"https://files.example.org/{TOKEN}/away.mkv",
                             head_reply=moved(f"https://10.0.0.9/{TOKEN}"))
        busy = self.submit(f"https://files.example.org/{TOKEN}/busy.mkv",
                           get_reply=Probe(503, {"retry-after": "60", "location": CDN}))
        self.direct.tick()
        self.assertEqual([self.row(job)["state"] for job in (ok, refused, unsafe, busy)],
                         ["downloading", "failed", "failed", "queued"])
        text = [self.dump()]
        for job in (ok, refused, unsafe, busy):
            row = self.row(job)
            text += [repr(dict(row))]
            self.assertEqual(row["input_redacted"], "direct")
            self.assertIsNone(row["last_error_text"])
        transfer, = transfers
        text += [repr(transfer), str(transfer), repr(self.origin.routes["GET", CDN]),
                 str(self.origin.routes["HEAD", CDN]), repr(self.inputs.recover(ok))]
        self.assertEqual(transfer.name, "media.mp4")
        for path in self.root.glob("jobs.db*"):
            self.assertNotIn(TOKEN.encode(), path.read_bytes())
        self.assertNotIn(TOKEN, "\n".join(text))
        (urls, options), = self.sent                     # the engine needs the link and the validator, nothing more
        self.assertEqual(urls, [CDN])
        self.assertEqual([key for key, value in options.items() if TOKEN in value], ["expected-etag"])
        self.assertNotIn("header", options)

    def test_errors_from_resolve_carry_fixed_codes(self):
        cases = {
            "expired": ({"get_reply": Probe(403, {"location": CDN})}, Rejected, ("link-expired-resubmit",)),
            "missing": ({"head_reply": Probe(404)}, Rejected, ("object-missing",)),
            "invalid": ({"get_reply": part(**{"content-range": f"bytes 0-0/{TOKEN}"})}, Rejected, ("invalid-response",)),
            "changed": ({"head_reply": head(etag=f'"{TOKEN}"')}, Rejected, ("invalid-response",)),
            "busy": ({"get_reply": Probe(429, {"retry-after": TOKEN})}, Retry, (0,)),
            "unsafe": ({"head_reply": moved(f"https://127.0.0.1/{TOKEN}")}, DestinationError, ("address",)),
            "downgrade": ({"head_reply": moved(f"http://files.example.org/{TOKEN}")}, DestinationError, ("scheme",)),
        }
        for number, (name, (serve, kind, arguments)) in enumerate(cases.items()):
            with self.subTest(case=name):
                job = self.submit(f"https://files.example.org/{TOKEN}/{number}.mkv?sig={TOKEN}", **serve)
                self.queue.transition(job, "resolving")
                with self.assertRaises(kind) as caught:
                    self.direct.resolve(self.row(job))
                self.assertEqual(caught.exception.args, arguments)
                self.assertNotIn(TOKEN, f"{caught.exception!r} {caught.exception}")
                self.assertIsNone(caught.exception.__cause__)

    def test_probe_and_transfer_do_not_print_their_contents(self):
        probe = Probe(200, {"location": CDN, "etag": f'"{TOKEN}"'})
        self.assertNotIn(TOKEN, f"{probe!r} {probe}")
        self.assertEqual(probe.location, CDN)
        self.assertIsNone(Probe(200).location)
        with self.assertRaises(Exception):
            probe.status = 500   # frozen


class Listener(http.server.ThreadingHTTPServer):
    """A plain HTTP origin on loopback that answers with the raw header lines it is given."""
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.status, self.lines, self.body, self.seen = 200, [], b"", []
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def handle_error(self, request, client_address):
        pass


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def handle_one_request(self):
        self.raw_requestline = self.rfile.readline(65537)
        if not self.raw_requestline or not self.parse_request():
            self.close_connection = True
            return
        server = self.server
        server.seen.append((self.command, self.path, dict(self.headers.items())))
        lines = [f"HTTP/1.1 {server.status} Synthetic", *server.lines, "Connection: close", "", ""]
        self.wfile.write("\r\n".join(lines).encode("latin-1") + server.body)
        self.close_connection = True

    def log_message(self, *arguments):
        pass


class Request(unittest.TestCase):
    """`direct.request` over a real socket: loopback stands in for the vetted address."""

    def setUp(self):
        self.peer = Listener()
        self.addCleanup(self.peer.server_close)
        self.addCleanup(self.peer.shutdown)
        destination = Destination("http", "files.example.org", self.peer.server_port, f"/{TOKEN}/a.mkv?sig={TOKEN}")
        self.source = Vetted(destination, (ipaddress.ip_address("127.0.0.1"),))

    def ask(self, method, status, lines, body=b"", headers=None):
        self.peer.status, self.peer.lines, self.peer.body = status, lines, body
        return request(method, self.source, headers or {})

    def test_request_line_and_headers(self):
        reply = self.ask("GET", 206, ["Content-Range: bytes 0-0/1000", "Content-Length: 1", 'ETag: "v1"'], b"x",
                         {"Range": "bytes=0-0"})
        self.assertEqual((reply.status, reply.headers), (206, {
            "content-range": "bytes 0-0/1000", "content-length": "1", "etag": '"v1"'}))
        method, path, headers = self.peer.seen[0]
        self.assertEqual((method, path), ("GET", f"/{TOKEN}/a.mkv?sig={TOKEN}"))
        self.assertEqual(headers["Range"], "bytes=0-0")
        self.assertEqual(headers["Host"], f"files.example.org:{self.peer.server_port}")   # the name, not the address
        self.assertFalse({"Authorization", "Cookie", "Referer"} & set(headers))

    def test_only_listed_headers_are_kept(self):
        reply = self.ask("HEAD", 200, [
            "Content-Length:   1000  ", 'ETAG: "v1"', "Content-Type: video/x-matroska", "Retry-After: 5",
            f"Set-Cookie: session={TOKEN}", f'Content-Disposition: attachment; filename="{TOKEN}.mkv"',
            f"X-Amz-Request-Id: {TOKEN}", f"Link: <https://cdn.example.net/{TOKEN}>; rel=duplicate",
            "Accept-Ranges: bytes", "Last-Modified: Wed, 21 Oct 2026 07:28:00 GMT", "Server: synthetic"])
        self.assertEqual(reply.headers, {"content-length": "1000", "etag": '"v1"',
                                         "content-type": "video/x-matroska", "retry-after": "5",
                                         "last-modified": "Wed, 21 Oct 2026 07:28:00 GMT"})
        self.assertNotIn(TOKEN, repr(reply.headers))

    def test_a_date_is_kept_only_once_and_well_formed(self):
        date = "Wed, 21 Oct 2026 07:28:00 GMT"
        for name, lines in {"twice": [f"Last-Modified: {date}"] * 2,
                            "two dates": [f"Last-Modified: {date}", "Last-Modified: Thu, 22 Oct 2026 07:28:00 GMT"],
                            "no zone": ["Last-Modified: Wed, 21 Oct 2026 07:28:00"],
                            "older form": ["Last-Modified: Wednesday, 21-Oct-26 07:28:00 GMT"],
                            "not a date": [f"Last-Modified: {TOKEN}"], "empty": ["Last-Modified:"]}.items():
            with self.subTest(date=name):      # dropped, and never a reason to refuse the reply
                self.assertEqual(self.ask("HEAD", 200, ["Content-Length: 5", *lines]).headers, {"content-length": "5"})
        self.assertEqual(self.ask("HEAD", 200, ["Content-Length: 5", f"LAST-MODIFIED:  {date} "]).headers,
                         {"content-length": "5", "last-modified": date})

    def test_repeated_headers_are_refused(self):
        repeats = {
            "length": ["Content-Length: 1000", "Content-Length: 1000"],
            "conflicting length": ["Content-Length: 1000", "content-length: 9"],
            "validator": ['ETag: "v1"', 'ETag: "v2"'],
            "location": ["Location: https://files.example.org/a", "Location: https://10.0.0.9/b"],
            "range": ["Content-Range: bytes 0-0/10", "Content-Range: bytes 0-0/20"],
            "retry": ["Retry-After: 1", "Retry-After: 9999"],
            "type": ["Content-Type: video/mp4", "Content-Type: text/html"],
            "encoding": ["Content-Encoding: gzip", "Content-Encoding: identity"],
        }
        for name, lines in repeats.items():
            with self.subTest(repeated=name), self.assertRaises(Rejected) as caught:
                self.ask("HEAD", 200, lines)
            self.assertEqual(caught.exception.args, ("invalid-response",))
        self.assertEqual(self.ask("HEAD", 200, ["X-Note: 1", "X-Note: 2", "Content-Length: 5"]).headers,
                         {"content-length": "5"})   # repeats of other headers do not matter

    def test_partial_reply_must_be_exactly_one_byte(self):
        range_line = "Content-Range: bytes 0-0/1000"
        bad = {
            "longer than asked": ([range_line, "Content-Length: 1000"], b"x" * 1000),
            "no length": ([range_line], b"x"),
            "empty": ([range_line, "Content-Length: 0"], b""),
            "length without the byte": ([range_line, "Content-Length: 1"], b""),
            "chunked": ([range_line, "Transfer-Encoding: chunked"], b"1\r\nx\r\n0\r\n\r\n"),
            "chunked with a length": ([range_line, "Content-Length: 1", "Transfer-Encoding: chunked"], b"1\r\nx\r\n0\r\n\r\n"),
        }
        for name, (lines, body) in bad.items():
            with self.subTest(reply=name), self.assertRaises(Rejected) as caught:
                self.ask("GET", 206, lines, body, {"Range": "bytes=0-0"})
            self.assertEqual(caught.exception.args, ("invalid-response",))
        self.assertEqual(self.ask("GET", 206, [range_line, "Content-Length: 1"], b"x").status, 206)

    def test_full_reply_is_not_downloaded(self):
        # The origin ignores Range and announces 1 GiB; only the headers are read.
        reply = self.ask("GET", 200, [f"Content-Length: {1 << 30}", 'ETag: "v1"'], b"x" * 4096,
                         {"Range": "bytes=0-0"})
        self.assertEqual((reply.status, reply.headers["content-length"]), (200, str(1 << 30)))

    def test_statuses_and_redirects_are_reported_not_followed(self):
        reply = self.ask("HEAD", 302, [f"Location: https://cdn.example.net/{TOKEN}"])
        self.assertEqual((reply.status, reply.location), (302, f"https://cdn.example.net/{TOKEN}"))
        self.assertEqual(len(self.peer.seen), 1)
        self.assertEqual(self.ask("HEAD", 405, ["Allow: GET"]).status, 405)
        self.assertEqual(self.ask("GET", 416, ["Content-Range: bytes */0"], b"").headers,
                         {"content-range": "bytes */0"})
        self.assertEqual(self.ask("GET", 503, ["Retry-After: Wed, 21 Oct 2026 07:28:00 GMT"]).headers,
                         {"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"})

    def test_transport_faults_surface_as_errors(self):
        self.peer.shutdown()
        self.peer.server_close()
        with self.assertRaises(OSError):
            request("HEAD", self.source, {})
        self.peer = Listener()   # for the cleanups


if __name__ == "__main__":
    unittest.main()
