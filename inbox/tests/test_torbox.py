import contextlib
import hashlib
import http.client
import io
import ipaddress
import json
import struct
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import quote

from media_inbox import security
from media_inbox.addon import Hint
from media_inbox.aria2 import Driver
from media_inbox.db import Capacity, Conflict, Duplicate, Queue
from media_inbox.direct import Held, Probe, Rejected, Retry
from media_inbox.inputs import Inputs
from media_inbox.relay import Relay, surrogate
from media_inbox.settings import ConfigError, Settings
from media_inbox.torbox import CATALOGUE_FOR, WINDOW, TorBox, window


KEY = "synthetic-account+canary"
URL = "https://cdn.example.org/file?signature=temporary-canary"
ENV = dict(PUBLIC_ORIGIN="https://inbox.example.org", LIBRARY_ID="1" * 32,
           TORBOX_AUTH="query", TORBOX_LIFETIME_SECONDS="3600", TORBOX_SPLITS="4",
           RELAY_BIND="10.90.1.3", RELAY_PEER="10.90.1.2")
# The private URL the relay grants for one transfer; the engine gets only this.
LOCAL = security.Vetted(security.Destination("http", "127.0.0.1", 6801, "/grant-fixture"),
                        (ipaddress.ip_address("127.0.0.1"),))
DATE = "Tue, 03 Mar 2026 09:15:42 GMT"   # the Last-Modified date of a file server that sends no ETag
BIG = 3 * WINDOW + 5                     # a file long enough for both windows of its OpenSubtitles hash
BYTES = hashlib.shake_256(b"torbox fixture").digest(BIG)


def oshash(data):
    """The OpenSubtitles hash: the length plus the 64-bit sums of the first and the last 64 KiB."""
    total = len(data) + sum(struct.unpack("<8192Q", data[:WINDOW])) + sum(struct.unpack("<8192Q", data[-WINDOW:]))
    return f"{total & 0xFFFFFFFFFFFFFFFF:016x}"


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.secret = self.root / "providers"
        self.secret.write_text(f'[torbox]\napi_key="{KEY}"')
        self.secret.chmod(0o600)
        self.now = 1700000000
        self.q = Queue(self.root / "db", clock=lambda: self.now, jitter=lambda: 0)
        self.inputs = Inputs(self.q)
        self.jid = self.inputs.torbox(7, 0, submitter="test")
        self.rpc = Mock()
        self.rpc.snapshot.return_value = {}
        self.rpc.call.side_effect = lambda method, urls, options: options["gid"]
        self.driver = Driver(self.q, self.rpc, gate=lambda *_: True, incoming=self.root,
                             storage=Mock(maximum=100), clock=self.q.clock)
        self.files = [{"id": 0, "name": "filename-canary.mp4", "size": 20}]
        self.item = dict(id=7, files=self.files, download_finished=True)
        self.url = URL
        self.api = Mock(side_effect=self.reply)
        self.tag, self.date, self.size = '"stable"', None, 20
        self.send = Mock(side_effect=self.probe)
        self.read = Mock(side_effect=lambda source, start, length, total, modified: BYTES[start:start + length])
        self.relay = Mock(name="relay")
        self.relay.issue.return_value = LOCAL
        self.worker = TorBox(self.inputs, self.driver, Settings.from_env(ENV), relay=self.relay,
                             secret=self.secret, api=self.api, resolve=lambda *_: ["1.1.1.1"], send=self.send,
                             read=self.read)

    def reply(self, target, headers):
        data = self.item if "/mylist?" in target or "/myitem?" in target else self.url
        return 200, "", json.dumps(dict(success=True, data=data)).encode()

    def probe(self, method, source, headers):
        self.assertNotIn(KEY, repr(headers))
        validators = {name: value for name, value in (("etag", self.tag), ("last-modified", self.date)) if value}
        if method == "HEAD":
            return Probe(200, {"content-length": str(self.size)} | validators)
        return Probe(206, {"content-length": "1", "content-range": f"bytes 0-0/{self.size}"} | validators)

    def undated(self, size=20, digest=None):
        """A file server that sends a Last-Modified date and no ETag."""
        self.tag, self.date, self.size = None, DATE, size
        self.files[0]["size"] = size
        if digest is not None:
            self.files[0]["opensubtitles_hash"] = digest
        self.driver.storage.maximum = max(100, size)

    def logged(self):
        """Run one pass and return what it wrote to standard error."""
        out = io.StringIO()
        with contextlib.redirect_stderr(out):
            self.worker.tick()
        for secret in (KEY, "temporary-canary", "filename-canary", "cdn.example.org", DATE):
            self.assertNotIn(secret, out.getvalue())
        return out.getvalue()

    def test_auto_label_is_from_selected_file_not_signed_url(self):
        self.worker.settings = replace(self.worker.settings, import_auto_accept=True)
        self.files[0]["name"] = "Folder/North Wind (2012).mp4"
        self.worker.tick()
        self.assertEqual(self.q.get(self.jid)["title_hint"], "North Wind (2012)")

    def test_disabled_gate_and_missing_transport(self):
        configured = self.worker.settings
        self.worker.settings = Settings.from_env({**ENV, "TORBOX_AUTH": "disabled"})
        self.worker.tick()
        self.rpc.snapshot.assert_not_called()
        self.worker.settings = configured
        self.worker.api = None
        self.worker.tick()
        self.worker.api = self.api
        self.driver.gate = lambda *_: False
        self.worker.tick()
        self.api.assert_not_called()
        self.send.assert_not_called()
        self.assertEqual(self.q.get(self.jid)["state"], "queued")

    def test_config(self):
        for field, value in [("TORBOX_AUTH", "yes"), ("TORBOX_SPLITS", "5"),
                             ("TORBOX_LIFETIME_SECONDS", "0"), ("TORBOX_LIFETIME_SECONDS", "86401")]:
            with self.assertRaises(ConfigError):
                Settings.from_env({**ENV, field: value})

    def test_only_the_relay_grant_reaches_rpc(self):
        self.worker.tick()
        self.assertEqual(self.api.call_args_list[0].args[1], {"Authorization": "Bearer " + KEY})
        target, headers = self.api.call_args.args
        self.assertEqual(headers, {})
        self.assertEqual(target, "/v1/api/torrents/requestdl?torrent_id=7&file_id=0&token=" + quote(KEY))
        self.assertEqual(self.api.call_args_list[0].args[0], "/v1/api/torrents/myitem?id=7")
        (jid, upstream, size, tag, deadline, modified), = [call.args for call in self.relay.issue.call_args_list]
        self.assertEqual((jid, upstream.destination.url, size, tag, deadline, modified),
                         (self.jid, URL, 20, self.tag, self.now + 3600, None))
        self.read.assert_not_called()      # an ETag is the validator: the content is not sampled
        method, urls, opts = self.rpc.call.call_args.args
        self.assertEqual((method, urls, opts["out"]), ("addUri", [LOCAL.destination.url], "media.mp4"))
        self.assertEqual((opts["split"], opts["max-connection-per-server"]), ("4", "4"))
        self.assertNotIn(KEY, repr(opts))
        for path in self.root.glob("db*"):
            for value in (KEY, quote(KEY), "temporary-canary", "filename-canary"):
                self.assertNotIn(value.encode(), path.read_bytes())

    def test_lease_loss_after_probe_holds_without_spending_retry(self):
        relay = self.worker.relay = Mock()
        relay.issue.side_effect = PermissionError
        self.worker.tick()
        relay.issue.assert_called_once()
        self.rpc.call.assert_not_called()
        job = self.q.get(self.jid)
        self.assertEqual((job["state"], job["attempts"]), ("resolving", 0))
        relay.retain.assert_called_once_with(set())

    def test_encoded_key_never_reaches_probe(self):
        for index, value in enumerate((KEY, quote(KEY), quote(quote(KEY)))):
            self.url = "https://cdn.example.org/" + value + "?signature=temporary-canary"
            self.item["id"] = 7 + index
            jid = self.jid if not index else self.inputs.torbox(7 + index, 0, submitter="test")
            self.worker.tick()
            self.assertEqual(self.q.get(jid)["last_error_code"], "provider-key-exposed")
        self.send.assert_not_called()
        self.rpc.call.assert_not_called()

    def test_relay_does_not_authorise_path_keys_or_redirects(self):
        relay = self.worker.relay = Mock()
        self.url = "https://issued.example.org/" + quote(KEY) + "?token=other"
        self.worker.tick()
        self.send.assert_not_called()
        self.assertEqual(self.q.get(self.jid)["last_error_code"], "provider-key-exposed")
        self.item["id"] = 8
        jid = self.inputs.torbox(8, 0, submitter="test")
        self.url = "https://issued.example.org/media?token=" + quote(KEY)
        self.send.side_effect = lambda *_: Probe(302, {"location": URL})
        self.worker.tick()
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.q.get(jid)["last_error_code"], "unsafe-source")
        relay.issue.assert_not_called()
        self.rpc.call.assert_not_called()

    def test_relay_requires_strong_identity_even_for_first_dispatch(self):
        relay = self.worker.relay = Mock()
        self.tag = 'W/"weak"'
        self.worker.tick()
        self.assertEqual(self.q.get(self.jid)["last_error_code"], "invalid-response")
        relay.issue.assert_not_called()
        self.rpc.call.assert_not_called()

    def test_denial_and_wrong_file(self):
        self.files[0]["id"] = 123
        self.worker.tick()
        self.assertEqual(self.q.get(self.jid)["last_error_code"], "object-missing")
        jid = self.inputs.torbox(9, 0, submitter="test")
        self.api.side_effect = lambda *_: (403, "", KEY.encode())
        self.worker.tick()
        self.assertEqual(self.q.get(jid)["last_error_code"], "provider-denied")
        self.rpc.call.assert_not_called()

    def test_throttle_survives_restart_and_holds_other_jobs(self):
        self.inputs.torbox(8, 0, submitter="test")
        self.api.side_effect = lambda *_: (429, "900", b"")
        self.worker.tick()
        self.assertEqual(self.q.get(self.jid)["next_attempt_at"], self.now + 900)
        self.now += 899
        TorBox(self.inputs, self.driver, self.worker.settings, relay=self.relay, secret=self.secret,
               api=self.api).tick()
        self.api.assert_called_once()
        self.send.assert_not_called()

    def test_slot_and_space_before_mint(self):
        self.driver.poll()
        rows = self.rpc.snapshot.return_value
        rows.update(a={"status": "active"}, b={"status": "waiting"})
        self.worker.tick()
        self.api.assert_not_called()
        rows.clear()
        self.driver.storage.admit.return_value = False
        self.worker.tick()
        self.api.assert_called_once()
        self.assertEqual(self.q.get(self.jid)["state"], "waiting-space")

    def test_link_expires_during_probe(self):
        self.worker.settings = replace(self.worker.settings, torbox_lifetime=1)
        def delayed(*args):
            self.now += 1
            return self.probe(*args)
        self.send.side_effect = delayed
        self.worker.tick()
        self.rpc.call.assert_not_called()
        self.assertEqual(self.q.get(self.jid)["attempts"], 1)

    def test_expired_transfer_changed_tag_holds_partial(self):
        self.worker.tick()
        gid = self.q.get(self.jid)["aria2_gid"]
        self.rpc.snapshot.return_value[gid] = dict(status="error", errorCode="22", dir="/downloads/"+self.jid)
        self.now += 6
        self.worker.tick()
        self.now += 60
        self.tag = '"changed"'
        self.url += "2"
        self.worker.tick()
        self.assertEqual(self.q.get(self.jid)["state"], "review")
        self.rpc.call.assert_called_once()

    def pack(self):
        self.q.request_control(self.jid, "cancel")
        self.q.finish_control(self.jid, "cancel")
        self.jid = self.inputs.torbox(7, None, submitter="test")
        self.files[0]["id"] = 20
        self.files.append({"id": 31, "size": 20, "name": "Other.mkv"})
        return dict(type="torbox", kind="torrent", item=7, file=31)

    # -- a file server that sends no ETag ------------------------------------------------------

    def test_without_an_etag_the_length_and_date_stand_in(self):
        self.undated()
        self.assertEqual(self.logged(), "")
        self.assertEqual(self.q.get(self.jid)["state"], "downloading")
        tag = surrogate(20, DATE)
        (jid, upstream, size, granted, deadline, modified), = [call.args for call in self.relay.issue.call_args_list]
        self.assertEqual((jid, upstream.destination.url, size, granted, deadline, modified),
                         (self.jid, URL, 20, tag, self.now + 3600, DATE))
        method, urls, opts = self.rpc.call.call_args.args
        self.assertEqual((method, urls), ("addUri", [LOCAL.destination.url]))
        self.assertEqual((opts["expected-size"], opts["expected-etag"]), ("20", tag))
        self.assertEqual((opts["split"], opts["max-connection-per-server"]), ("4", "4"))
        self.read.assert_not_called()      # 20 bytes hold no two 64 KiB windows

    def test_without_an_etag_or_a_usable_date_nothing_is_fetched(self):
        for date in (None, "", "yesterday", "Tue, 03 Mar 2026 09:15:42", "Tue, 03 Mar 2026 09:15:42 UTC",
                     "Tuesday, 03-Mar-26 09:15:42 GMT", "Tue Mar  3 09:15:42 2026", DATE.lower(), DATE + " "):
            with self.subTest(date=date):
                self.setUp()        # a new queue and job for each date
                self.undated()
                self.date = date
                self.assertEqual(self.logged(), f"media-inbox: job {self.jid} provider reply refused (validator)\n")
                job = self.q.get(self.jid)
                self.assertEqual((job["state"], job["attempts"], job["last_error_code"]),
                                 ("failed", 0, "invalid-response"))
                self.relay.issue.assert_not_called()
                self.rpc.call.assert_not_called()
                self.read.assert_not_called()

    def test_a_date_that_differs_between_head_and_get_is_no_validator(self):
        self.undated()
        self.send.side_effect = lambda method, source, headers: (
            Probe(200, {"content-length": "20", "last-modified": "Tue, 03 Mar 2026 09:15:43 GMT"})
            if method == "HEAD" else
            Probe(206, {"content-length": "1", "content-range": "bytes 0-0/20", "last-modified": DATE}))
        self.assertEqual(self.logged(), f"media-inbox: job {self.jid} provider reply refused (validator)\n")
        self.assertEqual(self.q.get(self.jid)["last_error_code"], "invalid-response")
        self.relay.issue.assert_not_called()

    # -- a file server that names the identity coding ------------------------------------------

    def coded(self, coding, methods=("HEAD", "GET")):
        """Every probe reply of `methods` carries this Content-Encoding."""
        def reply(method, source, headers):
            answer = self.probe(method, source, headers)
            if method not in methods:
                return answer
            return Probe(answer.status, answer.headers | {"content-encoding": coding})
        self.send.side_effect = reply

    def test_the_identity_coding_is_no_coding(self):
        for coding, methods in (("identity", ("GET",)), ("identity", ("HEAD", "GET")), ("Identity", ("GET",)),
                                ("IDENTITY", ("HEAD",))):
            for dated in (True, False):
                with self.subTest(coding=coding, methods=methods, dated=dated):
                    self.setUp()
                    if dated:
                        self.undated(BIG, oshash(BYTES))
                    self.coded(coding, methods)
                    self.assertEqual(self.logged(), "")
                    self.assertEqual(self.q.get(self.jid)["state"], "downloading")
                    self.relay.issue.assert_called_once()
                    options = self.rpc.call.call_args.args[2]
                    self.assertNotIn("identity", repr(options).lower())    # nothing of it reaches the engine

    def test_any_other_coding_is_still_refused(self):
        for coding in ("gzip", "br", "deflate", "identity, gzip", "gzip, identity", "identity, identity",
                       "identity;q=1", "x-identity", " identity", ""):
            for methods in (("HEAD",), ("GET",)):
                with self.subTest(coding=coding, methods=methods):
                    self.setUp()
                    self.undated()
                    self.coded(coding, methods)
                    self.assertEqual(self.logged(), f"media-inbox: job {self.jid} provider reply refused (probe)\n")
                    job = self.q.get(self.jid)
                    self.assertEqual((job["state"], job["last_error_code"]), ("failed", "invalid-response"))
                    self.relay.issue.assert_not_called()
                    self.rpc.call.assert_not_called()

    def test_without_an_etag_the_content_is_compared_with_the_providers_hash(self):
        self.undated(BIG, oshash(BYTES))
        self.assertEqual(self.logged(), "")
        self.assertEqual(self.q.get(self.jid)["state"], "downloading")
        self.assertEqual([call.args[1:] for call in self.read.call_args_list],
                         [(0, WINDOW, BIG, DATE), (BIG - WINDOW, WINDOW, BIG, DATE)])
        for call in self.read.call_args_list:
            self.assertEqual(call.args[0].destination.url, URL)     # the vetted upstream, not the relay's URL
        self.assertEqual(self.relay.issue.call_args.args[3:], (surrogate(BIG, DATE), self.now + 3600, DATE))
        self.assertEqual(self.rpc.call.call_args.args[2]["expected-etag"], surrogate(BIG, DATE))

    def test_content_that_is_not_the_listed_file_goes_to_review_before_any_download(self):
        for position in (0, WINDOW - 1, BIG - WINDOW, BIG - 1):
            with self.subTest(position=position):
                self.setUp()
                listed = BYTES[:position] + bytes([BYTES[position] ^ 1]) + BYTES[position + 1:]
                self.undated(BIG, oshash(listed))
                self.assertEqual(self.logged(), f"media-inbox: job {self.jid} needs review (provider content differs)\n")
                job = self.q.get(self.jid)
                self.assertEqual((job["state"], job["attempts"], job["last_error_code"]), ("review", 0, None))
                self.relay.issue.assert_not_called()
                self.rpc.call.assert_not_called()

    def test_the_content_is_not_sampled_without_a_well_formed_hash_or_for_a_short_file(self):
        right = oshash(BYTES)
        cases = [(BIG, digest) for digest in (None, "", right[:15], right + "0", right.upper(), "g" * 16,
                                              right + "\n", int(right, 16), [right])]
        cases.append((2 * WINDOW - 1, right))
        for size, digest in cases:
            with self.subTest(size=size, digest=digest):
                self.setUp()
                self.undated(size)
                self.files[0]["opensubtitles_hash"] = digest
                self.assertEqual(self.logged(), "")
                self.assertEqual(self.q.get(self.jid)["state"], "downloading")
                self.read.assert_not_called()

    def test_a_window_that_cannot_be_read_spends_a_retry_or_is_refused(self):
        self.undated(BIG, oshash(BYTES))
        self.read.side_effect = Retry(0)
        self.assertEqual(self.logged(), "")
        job = self.q.get(self.jid)
        self.assertEqual((job["state"], job["attempts"]), ("queued", 1))
        self.now += 60
        self.read.side_effect = Rejected("invalid-response")
        self.assertEqual(self.logged(), f"media-inbox: job {self.jid} provider reply refused (content)\n")
        self.assertEqual(self.q.get(self.jid)["last_error_code"], "invalid-response")
        self.relay.issue.assert_not_called()
        self.rpc.call.assert_not_called()

    def test_a_closed_gate_holds_before_the_content_is_read(self):
        self.undated(BIG, oshash(BYTES))
        self.driver.gate = lambda *_: self.send.call_count < 2      # closes once the probe has answered
        self.assertEqual(self.logged(), "")
        self.assertEqual(self.send.call_count, 2)
        self.read.assert_not_called()
        self.relay.issue.assert_not_called()
        job = self.q.get(self.jid)
        self.assertEqual((job["state"], job["attempts"]), ("resolving", 0))

    def test_the_providers_hash_is_never_listed(self):
        self.pack()
        for entry in self.files:
            entry["opensubtitles_hash"] = oshash(BYTES)
        self.worker.tick()
        listing = self.worker.choices(self.jid)
        self.assertEqual([sorted(row) for row in listing["files"]], [["file", "name", "size"]] * 2)
        self.assertNotIn(oshash(BYTES), repr(listing))

    def test_each_refused_step_is_named_once_and_nothing_else_is_said(self):
        def item():
            self.item["download_finished"] = "yes"

        def link():
            self.url = [URL]

        def probe():
            self.send.side_effect = lambda method, source, headers: (
                Probe(200, {"content-length": "20"}) if method == "HEAD" else
                Probe(206, {"content-length": "2", "content-range": "bytes 0-1/20"}))

        def grant():
            self.relay.issue.side_effect = ValueError("invalid grant")

        for spoil in (item, link, probe, grant):
            with self.subTest(step=spoil.__name__):
                self.setUp()
                spoil()
                self.assertEqual(self.logged(),
                                 f"media-inbox: job {self.jid} provider reply refused ({spoil.__name__})\n")
                job = self.q.get(self.jid)
                self.assertEqual((job["state"], job["last_error_code"]), ("failed", "invalid-response"))
                self.rpc.call.assert_not_called()

    def test_other_refusals_are_not_logged_as_replies(self):
        self.api.side_effect = lambda target, headers: (403, "", b"{}")
        self.assertEqual(self.logged(), "")
        self.assertNotEqual(self.q.get(self.jid)["last_error_code"], "invalid-response")
        self.rpc.call.assert_not_called()

    def test_pending_pack_requires_fresh_file_id(self):
        choice = self.pack()
        self.item.update(download_finished=False, files=None)
        for delay in (30, 60, 120):
            self.worker.tick()
            job = self.q.get(self.jid)
            self.assertEqual((job["state"], job["next_attempt_at"]), ("pending-provider", self.now + delay))
            self.now += delay - 1
            calls = self.api.call_count
            self.worker.tick()
            self.assertEqual(self.api.call_count, calls)
            self.now += 1
        self.item.update(download_finished=True, files=self.files)
        self.worker.tick()
        listing = self.worker.choices(self.jid)
        self.assertEqual([row["file"] for row in listing["files"]], [20, 31])
        for change in ({"file": 1}, {"item": 9}, {"kind": "webdl"}, {"file": True}):
            with self.assertRaises(ValueError):
                self.worker.select(self.jid, {**choice, **change})
        removed = self.files.pop()
        with self.assertRaises(ValueError):
            self.worker.select(self.jid, choice)
        self.files.insert(0, removed)
        self.rpc.call.assert_not_called()
        self.worker.select(self.jid, choice)
        with self.assertRaises(Conflict):
            self.worker.select(self.jid, choice)
        with self.assertRaises(Duplicate):
            self.inputs.torbox(7, 31, submitter="test")
        self.worker.tick()
        self.assertIn("file_id=31", self.api.call_args.args[0])
        self.rpc.call.assert_called_once()

    def test_existing_job_wins_selection(self):
        choice = self.pack()
        self.worker.tick()
        existing = self.inputs.torbox(7, 31, submitter="test")
        with self.assertRaises(Duplicate) as error:
            self.worker.select(self.jid, choice)
        self.assertEqual(error.exception.job_id, existing)
        self.assertEqual(self.q.get(self.jid)["state"], "pending-selection")

    def test_cancel_pending_stops_polling(self):
        self.item.update(download_finished=False)
        self.worker.tick()
        self.driver.control(self.jid, "cancel")
        self.now += 901
        self.worker.tick()
        self.api.assert_called_once()
        self.assertEqual(self.q.get(self.jid)["state"], "cancelled")
        self.rpc.call.assert_not_called()

    def test_a_stored_web_download_is_never_looked_up_as_a_torrent(self):
        # An older database may hold a web download; retrying one must not fetch torrent 7.
        self.q.request_control(self.jid, "cancel")
        self.q.finish_control(self.jid, "cancel")
        legacy = "01JABCDEFGHJKMNPQRSTVWXYZ0"
        with self.q._write() as db:
            db.execute("""INSERT INTO jobs(id, created_at, updated_at, submitter, state, provider,
                                           input_sha256, input_redacted, resource_ref)
                          VALUES(?, ?, ?, 'test', 'queued', 'torbox', ?, 'torbox', ?)""",
                       (legacy, self.now, self.now, hashlib.sha256(b"torbox:webdl:7:0").hexdigest(),
                        json.dumps({"item": 7, "file": 0, "webdl": 1})))
        self.worker.tick()
        job = self.q.get(legacy)
        self.assertEqual((job["state"], job["last_error_code"]), ("failed", "unsafe-source"))
        self.api.assert_not_called()
        self.rpc.call.assert_not_called()

    # -- catalogue: one bounded listing, identifiers and name digests only --------------------

    def listing(self, *items, data=None):
        self.now += CATALOGUE_FOR    # a new provider state is asked for after the kept listing has lapsed
        reply = list(items) if data is None else data
        self.api.side_effect = lambda *_: (200, "", json.dumps(dict(success=True, data=reply)).encode())

    def video(self, item, name="clip.mkv", **fields):
        return dict(id=item, download_finished=True, files=[{"id": 0, "name": name, "size": 20, **fields}])

    def refused(self, *items, data=None):
        self.listing(*items, data=data)
        with self.assertRaises(Rejected) as error:
            self.worker.catalogue()
        for value in ("canary", KEY, quote(KEY)):
            self.assertNotIn(value, str(error.exception))

    def test_catalogue_lists_once_without_names(self):
        pack = dict(id=9, download_finished=True, files=[
            {"id": 0, "name": "Pack/Extras/notes-canary.txt", "size": 5},
            {"id": 1, "name": "Pack/Cafe\u0301 Canary (2012).mkv", "size": 30},  # decomposed accent
            {"id": 2, "name": "Pack/cover-canary.jpg", "size": 7},
            {"id": 3, "name": "Pack/film-canary.mkv.nfo", "size": 3}])
        self.listing(self.item, dict(id=8, download_finished=False, files=None), pack)
        result = self.worker.catalogue()
        self.api.assert_called_once_with("/v1/api/torrents/mylist?limit=50", {"Authorization": "Bearer " + KEY})
        digest = lambda name: hashlib.sha256(name.encode("utf-8")).hexdigest()
        self.assertIs(type(result), dict)
        self.assertEqual(result, {"limited": False, "files": [
            {"item": 7, "file": 0, "size": 20, "digest": digest("filename-canary.mp4")},
            {"item": 9, "file": 1, "size": 30, "digest": digest("Caf\u00e9 Canary (2012).mkv")}]})
        for row in result["files"]:
            self.assertEqual({key: type(value) for key, value in row.items()},
                             {"item": int, "file": int, "size": int, "digest": str})
            self.assertRegex(row["digest"], r"\A[0-9a-f]{64}\Z")
        text = json.dumps(result)
        for value in ("canary", "Caf", "Pack", ".mkv", ".mp4", KEY):
            self.assertNotIn(value, text)
        self.send.assert_not_called()
        self.rpc.call.assert_not_called()
        self.assertEqual(self.q.get(self.jid)["state"], "queued")
        for path in self.root.glob("db*"):
            # The schema itself has a column named canary: look for the fixture's names.
            for value in (b"filename-canary", b"notes-canary", b"Canary (2012)", b"cover-canary",
                          KEY.encode(), quote(KEY).encode()):
                self.assertNotIn(value, path.read_bytes())

    def test_catalogue_is_listed_once_for_requests_close_together(self):
        self.listing(self.video(7))
        first = self.worker.catalogue()
        self.listing_changes(self.video(7), self.video(8))
        self.now += CATALOGUE_FOR - 1
        self.assertEqual(self.worker.catalogue(), first)
        self.assertEqual(self.api.call_count, 1)             # the second request made no provider call
        self.driver.gate = lambda *_: False                  # a closed gate is not answered from the kept listing
        with self.assertRaises(Held):
            self.worker.catalogue()
        self.driver.gate = lambda *_: True
        self.now += 1
        self.assertEqual([row["item"] for row in self.worker.catalogue()["files"]], [7, 8])
        self.assertEqual(self.api.call_count, 2)

    def test_catalogue_fault_is_not_kept(self):
        self.now += CATALOGUE_FOR
        self.api.side_effect = lambda *_: (500, "", b"")
        with self.assertRaises(Retry):
            self.worker.catalogue()
        self.listing_changes(self.video(7))
        self.assertEqual(len(self.worker.catalogue()["files"]), 1)

    def listing_changes(self, *items):
        """The provider's list changes; the clock does not move."""
        self.api.side_effect = lambda *_: (200, "", json.dumps(dict(success=True, data=list(items))).encode())

    def test_catalogue_digest_is_the_exact_basename(self):
        name = "North Wind (2012) [CANARY].mkv"
        self.listing(self.video(7, "Top/Sub Folder/" + name))
        row, = self.worker.catalogue()["files"]
        self.assertEqual(row["digest"], hashlib.sha256(name.encode()).hexdigest())
        self.assertNotEqual(row["digest"], hashlib.sha256(name.lower().encode()).hexdigest())

    def test_catalogue_limited_at_fifty_items(self):
        items = [self.video(100 + index, f"n{index}.mkv") for index in range(50)]
        self.listing(*items[:49])
        result = self.worker.catalogue()
        self.assertEqual((result["limited"], len(result["files"])), (False, 49))
        self.listing(*items)
        result = self.worker.catalogue()
        self.assertEqual((result["limited"], len(result["files"])), (True, 50))
        self.assertEqual([row["item"] for row in result["files"]], list(range(100, 150)))
        items[3] = dict(id=103, download_finished=False, files=None)  # still a full page
        self.listing(*items)
        result = self.worker.catalogue()
        self.assertEqual((result["limited"], len(result["files"])), (True, 49))
        self.listing()
        self.assertEqual(self.worker.catalogue(), {"files": [], "limited": False})

    def test_catalogue_rejects_duplicate_and_invalid_items(self):
        self.refused(self.video(7, "a-canary.mkv"), self.video(7, "b-canary.mkv"))
        self.refused(self.video(7), dict(id=7, download_finished=False, files=None))
        for item in ("7", True, -1, 2**63, None, 7.0):
            self.refused(self.video(item, "id-canary.mkv"))
        self.refused(self.video(7), "entry-canary")
        self.refused(data=self.video(7, "single-canary.mkv"))  # one object, not a page
        self.refused(data="text-canary")
        for finished in (None, "true", 1):
            self.refused({**self.video(7, "state-canary.mkv"), "download_finished": finished})
        for files in (None, "files-canary", {"0": {}}):
            self.refused(dict(id=7, download_finished=True, files=files))
        self.refused(dict(id=7, download_finished=True, files=["row-canary"]))
        self.send.assert_not_called()
        self.rpc.call.assert_not_called()

    def test_catalogue_rejects_unsafe_video_entries(self):
        for name in ("https://cdn.example.org/unsafe-canary.mkv", "what-canary?.mkv", "line\ncanary.mkv",
                     "bell\x07canary.mkv", KEY + "-canary.mkv", quote(KEY) + "-canary.mkv", 7, None):
            self.refused(self.video(7, name))
        for fields in ({"infected": True}, {"size": 0}, {"size": -1}, {"size": "20"}, {"size": True},
                       {"size": 2**63}, {"id": "0"}, {"id": True}, {"id": -1}, {"id": 2**63}):
            self.refused(self.video(7, "field-canary.mkv", **fields))
        twice = self.video(7, "first-canary.mkv")
        twice["files"].append({"id": 0, "name": "second-canary.mp4", "size": 21})
        self.refused(twice)

    def test_catalogue_gate_backoff_and_disabled(self):
        self.listing(self.item)
        configured = self.worker.settings
        self.worker.settings = Settings.from_env({**ENV, "TORBOX_AUTH": "disabled"})
        with self.assertRaises(Held):
            self.worker.catalogue()
        self.worker.settings = configured
        self.worker.api = None
        with self.assertRaises(Held):
            self.worker.catalogue()
        self.worker.api = self.api
        self.driver.gate = lambda *_: False
        with self.assertRaises(Held):
            self.worker.catalogue()
        self.api.assert_not_called()
        self.driver.gate = lambda *_: True
        self.api.side_effect = lambda *_: (429, "900", b"")
        with self.assertRaises(Retry):
            self.worker.catalogue()
        self.listing_changes(self.item)
        self.now += 899
        with self.assertRaises(Held):
            self.worker.catalogue()
        restarted = TorBox(self.inputs, self.driver, configured, relay=self.relay, secret=self.secret,
                           api=self.api)
        with self.assertRaises(Held):
            restarted.catalogue()
        self.api.assert_called_once()
        self.now += 1
        self.assertEqual(len(restarted.catalogue()["files"]), 1)
        self.assertEqual(self.api.call_count, 2)
        self.secret.write_text("[torbox]")
        with self.assertRaisesRegex(Rejected, "provider-unavailable"):
            self.worker.catalogue()
        self.assertEqual(self.api.call_count, 2)
        self.assertEqual(self.q.get(self.jid)["state"], "queued")

    # -- provider edge cases ---------------------------------------------------------------------

    def test_catalogue_skips_items_the_provider_no_longer_holds(self):
        gone = dict(id=8, download_finished=True, download_present=False, files=None)
        held = {**self.item, "download_present": True}
        for files in (None, [], "files-canary", [{"id": 0, "name": "what-canary?.mkv", "size": 0}]):
            self.listing(held, {**gone, "files": files}, self.video(9))
            self.assertEqual([row["item"] for row in self.worker.catalogue()["files"]], [7, 9])
        self.listing(held, {**gone, "download_finished": False})
        self.assertEqual([row["item"] for row in self.worker.catalogue()["files"]], [7])
        self.listing(*({**gone, "id": 100 + index} for index in range(50)))
        self.assertEqual(self.worker.catalogue(), {"files": [], "limited": True})  # still a full page
        self.refused(gone, gone)
        self.refused(self.video(8, "twice-canary.mkv"), gone)
        for item in ("8", True, -1, 2**63, None):
            self.refused({**gone, "id": item})
        for finished in (None, "true", 1):
            self.refused({**gone, "download_finished": finished})
        for present in (None, "false", "true", 0, 1, []):
            self.refused({**self.video(7, "present-canary.mkv"), "download_present": present})
        self.send.assert_not_called()
        self.rpc.call.assert_not_called()

    def test_missing_selected_item_is_rejected_before_any_link(self):
        empty = {"id": 0, "name": "Pack/empty-canary.txt", "size": 0}
        cases = (lambda item: {**item, "download_present": False},
                 lambda item: {**item, "download_present": False, "files": None},
                 lambda item: None,  # no such item at the provider
                 lambda item: {**item, "files": [empty]},
                 lambda item: {**item, "files": [empty, {"id": 1, "name": "Pack/other-canary.mkv", "size": 20}]},
                 lambda item: {**item, "files": [{**empty, "id": 5}, {**empty, "id": 6}]})
        for index, change in enumerate(cases):
            with self.subTest(case=index):
                jid = self.jid if not index else self.inputs.torbox(7 + index, 0, submitter="test")
                self.item = change(dict(id=7 + index, files=self.files, download_finished=True))
                calls = self.api.call_count
                self.worker.tick()
                job = self.q.get(jid)
                self.assertEqual((job["state"], job["last_error_code"]), ("failed", "object-missing"))
                self.assertEqual(self.api.call_count, calls + 1)  # the listing, never requestdl
        self.send.assert_not_called()
        self.rpc.call.assert_not_called()

    def test_pack_that_went_missing_offers_no_choice(self):
        choice = self.pack()
        self.worker.tick()
        self.item["download_present"] = False
        for call in (lambda: self.worker.choices(self.jid), lambda: self.worker.select(self.jid, choice)):
            with self.assertRaisesRegex(Rejected, "object-missing"):
                call()
        self.assertEqual(self.q.get(self.jid)["state"], "pending-selection")
        self.rpc.call.assert_not_called()

    def test_pack_of_empty_extras_only_is_rejected_instead_of_awaiting_a_choice(self):
        self.pack()
        self.files[:] = [{"id": 1, "name": "Pack/empty-canary.txt", "size": 0},
                         {"id": 2, "name": "Pack/.keep", "size": 0}]
        self.worker.tick()
        job = self.q.get(self.jid)
        self.assertEqual((job["state"], job["last_error_code"]), ("failed", "object-missing"))
        self.listing(self.item)
        self.assertEqual(self.worker.catalogue(), {"files": [], "limited": False})
        self.rpc.call.assert_not_called()

    def test_empty_extras_are_dropped_but_still_checked(self):
        choice = self.pack()
        good = list(self.files)  # files 20 and 31, both videos of 20 bytes
        empty = lambda **fields: {"id": 1, "name": "Pack/empty-canary.txt", "size": 0, **fields}
        extras = [empty(), empty(id=2, name="Pack/.keep"), empty(id=3, name="Pack/Sample")]

        def broken(files):
            self.files[:] = files
            self.api.side_effect = self.reply
            with self.assertRaisesRegex(Rejected, "invalid-response|provider-key-exposed"):
                self.worker.choices(self.jid)
            self.refused(self.item)

        self.files[:] = extras[:1] + good + extras[1:]
        self.worker.tick()
        self.assertEqual(self.q.get(self.jid)["state"], "pending-selection")
        self.assertEqual([(row["file"], row["size"]) for row in self.worker.choices(self.jid)["files"]],
                         [(20, 20), (31, 20)])
        for fid in (1, 2, 3):
            with self.assertRaises(ValueError):
                self.worker.select(self.jid, {**choice, "file": fid})
        self.listing(self.item)
        self.assertEqual([(row["file"], row["size"]) for row in self.worker.catalogue()["files"]],
                         [(20, 20), (31, 20)])
        broken(good + [empty(id=20)])  # an id is taken whether or not its file is listed
        broken([empty(id=20)] + good)
        broken(good + [empty(id=5), empty(id=5)])
        for name in ("https://cdn.example.org/empty-canary.txt", "what-canary?.txt", "line\ncanary.txt",
                     "bell\x07canary.txt", KEY + "-canary.txt", quote(KEY) + "-canary.txt", 7, None):
            broken(good + [empty(name=name)])
        for fields in ({"infected": True}, {"size": -1}, {"size": "0"}, {"size": False}, {"size": 0.0},
                       {"size": None}, {"id": "1"}, {"id": True}, {"id": -1}, {"id": 2**63}):
            broken(good + [empty(**fields)])
        for name in ("Pack/empty-canary.mkv", "EMPTY-CANARY.MP4", "Pack/empty-canary.m2ts"):
            broken(good + [empty(name=name)])  # an empty video is a broken item, not an extra
        self.rpc.call.assert_not_called()
        self.files[:] = extras + good
        self.api.side_effect = self.reply
        self.worker.select(self.jid, choice)
        self.worker.tick()
        self.rpc.call.assert_called_once()
        self.assertIn("file_id=31", self.api.call_args.args[0])
        self.assertEqual(self.rpc.call.call_args.args[2]["expected-size"], "20")

    def test_refused_probe_statuses_spend_one_retry_each(self):
        item = 7
        for status in (401, 403, 404, 410):
            with self.subTest(status=status):
                jid = self.jid if item == 7 else self.inputs.torbox(item, 0, submitter="test")
                self.item["id"], item = item, item + 1
                self.send.side_effect = lambda *_: Probe(status)
                self.worker.tick()
                job = self.q.get(jid)
                self.assertEqual((job["state"], job["attempts"], job["last_error_code"]), ("queued", 1, None))
                self.assertEqual(job["next_attempt_at"], self.now + 60)
        self.relay.issue.assert_not_called()
        self.rpc.call.assert_not_called()

    def test_deadline_passing_at_the_grant_retries_and_recovers(self):
        late = [self.now + self.worker.settings.torbox_lifetime]

        def clock():  # the first reading the relay takes is the deadline itself
            if late:
                self.now = late.pop()
            return self.now

        relay = self.worker.relay = Relay(clock)
        self.addCleanup(relay.server_close)
        self.worker.tick()
        self.assertEqual(late, [])
        job = self.q.get(self.jid)
        self.assertEqual((job["state"], job["attempts"], job["last_error_code"]), ("queued", 1, None))
        self.assertEqual(relay.grants, {})
        self.rpc.call.assert_not_called()
        self.now += 60
        self.worker.tick()
        self.rpc.call.assert_called_once()
        url, = self.rpc.call.call_args.args[1]
        self.assertTrue(url.startswith(f"http://127.0.0.1:{relay.server_port}/"))
        self.assertNotIn("cdn.example.org", url)
        self.assertEqual(list(relay.grants), [self.jid])
        self.assertEqual(self.q.get(self.jid)["state"], "downloading")

    def test_grant_refused_within_the_deadline_is_not_retried(self):
        relay = self.worker.relay = Mock()
        relay.issue.side_effect = ValueError("invalid grant")
        self.worker.tick()
        job = self.q.get(self.jid)
        self.assertEqual((job["state"], job["attempts"], job["last_error_code"]), ("failed", 0, "invalid-response"))
        relay.issue.assert_called_once()
        self.rpc.call.assert_not_called()

    def test_relay_caps_connections_over_all_engine_rows(self):
        cases = ((4, (), 4), (4, ("active",), None), (4, ("waiting",), None), (2, ("active",), 2),
                 (2, ("active", "waiting"), None), (3, ("waiting",), 1), (3, ("active", "active"), None),
                 (1, ("active", "waiting", "active"), 1), (1, ("active",) * 4, None),
                 (4, ("paused", "complete", "error", "removed"), 4))
        for splits, statuses, expected in cases:
            with self.subTest(splits=splits, rows=statuses):
                self.setUp()  # a fresh queue and engine for every case
                self.worker.settings = replace(self.worker.settings, torbox_splits=splits)
                with self.q._write() as db:  # leave the relay's limit as the only one in play
                    db.execute("INSERT OR REPLACE INTO settings VALUES('max_concurrent','10')")
                self.driver.poll()  # as above: the rows added next belong to no job of this fixture
                self.rpc.snapshot.return_value.update(
                    {f"row{n}": {"status": status, "dir": f"/downloads/other{n}"}
                     for n, status in enumerate(statuses)})
                self.worker.tick()
                if expected is None:
                    self.api.assert_not_called()
                    self.relay.issue.assert_not_called()
                    self.rpc.call.assert_not_called()
                    job = self.q.get(self.jid)
                    self.assertEqual((job["state"], job["attempts"]), ("resolving", 0))
                    continue
                wanted = str(expected)
                method, urls, opts = self.rpc.call.call_args.args
                self.assertEqual(urls, [LOCAL.destination.url])
                self.assertEqual((opts["split"], opts["max-connection-per-server"]), (wanted, wanted))


class Window(unittest.TestCase):
    """`window` reads one exact range of a vetted object, through `security.connection` alone."""

    SOURCE = security.Vetted(security.Destination("https", "cdn.example.org", 443, "/file?signature=temporary-canary"),
                             (ipaddress.ip_address("9.9.9.9"),))

    class Wire:
        def __init__(self, case):
            self.case = case

        def request(self, method, target, headers=None):
            self.case.sent.append((method, target, dict(headers or {})))
            if self.case.broken:
                raise OSError("cannot reach https://cdn.example.org/file?signature=temporary-canary")

        def getresponse(self):
            return self.case.answer

        def close(self):
            self.case.closed += 1

    class Answer:
        def __init__(self, status, body, pairs):
            self.status, self.body, self.headers = status, io.BytesIO(body), http.client.HTTPMessage()
            for name, value in pairs:
                self.headers[name] = value

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.body.close()

        def read(self, amount=-1):
            return self.body.read(amount)

    def setUp(self):
        self.sent, self.closed, self.broken = [], 0, False
        self.dialled = self.enterContext(patch("media_inbox.security.connection",
                                               side_effect=lambda source: self.Wire(self)))
        self.resolved = self.enterContext(patch("media_inbox.security.system_resolve",
                                                side_effect=AssertionError("resolved")))

    def answer_with(self, status=206, body=BYTES[100:164], **fields):
        pairs = {"Content-Range": f"bytes 100-163/{BIG}", "Content-Length": "64", "Last-Modified": DATE}
        pairs |= {name.replace("_", "-"): value for name, value in fields.items()}
        self.answer = self.Answer(status, body, [pair for pair in pairs.items() if pair[1] is not None])

    def read(self):
        return window(self.SOURCE, 100, 64, BIG, DATE)

    def test_the_exact_range_is_asked_of_the_vetted_source_and_returned(self):
        self.answer_with()
        self.assertEqual(self.read(), BYTES[100:164])
        self.dialled.assert_called_once_with(self.SOURCE)
        self.assertEqual(self.sent, [("GET", "/file?signature=temporary-canary", {"Range": "bytes=100-163"})])
        self.assertEqual(self.closed, 1)
        self.resolved.assert_not_called()

    def test_a_reply_that_names_the_identity_coding_is_read(self):
        for coding in ("identity", "Identity", " identity "):
            with self.subTest(coding=coding):
                self.answer_with(Content_Encoding=coding)
                self.assertEqual(self.read(), BYTES[100:164])

    def test_a_reply_with_two_codings_is_refused(self):
        for codings in (("identity", "identity"), ("identity", "gzip"), ("gzip", "identity")):
            with self.subTest(codings=codings):
                self.answer_with()
                for coding in codings:
                    self.answer.headers["Content-Encoding"] = coding
                with self.assertRaises(Rejected) as caught:
                    self.read()
                self.assertEqual(caught.exception.args, ("invalid-response",))

    def test_any_other_reply_is_refused(self):
        cases = {
            "whole object": dict(status=200), "no content": dict(status=204), "redirect": dict(status=302),
            "not satisfiable": dict(status=416),
            "other range": dict(Content_Range=f"bytes 0-63/{BIG}"), "other total": dict(Content_Range="bytes 100-163/9"),
            "unknown total": dict(Content_Range="bytes 100-163/*"), "no range": dict(Content_Range=None),
            "other length": dict(Content_Length="63"), "no length": dict(Content_Length=None),
            "other date": dict(Last_Modified="Tue, 03 Mar 2026 09:15:43 GMT"), "no date": dict(Last_Modified=None),
            "chunked": dict(Transfer_Encoding="chunked"), "encoded": dict(Content_Encoding="gzip"),
            "two codings in one field": dict(Content_Encoding="identity, gzip"),
            "an empty coding": dict(Content_Encoding=""),
            "identity and chunked": dict(Content_Encoding="identity", Transfer_Encoding="chunked"),
            "short body": dict(body=BYTES[100:163]), "long body": dict(body=BYTES[100:165]),
        }
        for name, change in cases.items():
            with self.subTest(case=name):
                self.answer_with(**change)
                with self.assertRaises(Rejected) as caught:
                    self.read()
                self.assertEqual(caught.exception.args, ("invalid-response",))
        self.assertEqual(self.closed, len(cases))

    def test_a_field_sent_twice_is_refused(self):
        for name, value in (("Last-Modified", DATE), ("Content-Range", f"bytes 100-163/{BIG}"), ("Content-Length", "64")):
            with self.subTest(field=name):
                self.answer_with()
                self.answer.headers[name] = value
                with self.assertRaises(Rejected):
                    self.read()

    def test_a_link_that_no_longer_answers_is_tried_again(self):
        for status in (401, 403, 404, 408, 410, 429, 500, 503):
            with self.subTest(status=status):
                self.answer_with(status=status)
                with self.assertRaises(Retry):
                    self.read()
        self.broken = True
        with self.assertRaises(Retry) as caught:
            self.read()
        self.assertNotIn("canary", repr(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        self.assertEqual(self.closed, 9)


INFOHASH = "0123456789abcdef0123456789abcdef01234567"
PASTED = "https://aio.example.org/playback/opaque-canary/second-canary?name=Show"
EPISODE3 = "Pack/Show.S01E03.1080p.WEB-canary.mkv"


class Locate(unittest.TestCase):
    """A pasted add-on link, or what a client read from one, to the provider item and file."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        secret = self.root / "providers"
        secret.write_text(f'[torbox]\napi_key="{KEY}"')
        secret.chmod(0o600)
        self.now = 1700000000
        self.q = Queue(self.root / "db", clock=lambda: self.now, jitter=lambda: 0)
        self.driver = Driver(self.q, Mock(), gate=lambda *_: True, incoming=self.root,
                             storage=Mock(maximum=100), clock=self.q.clock)
        self.pack = dict(id=7, hash=INFOHASH, download_finished=True, files=[
            {"id": 4, "name": "Pack/Show.S01E02.1080p.WEB-canary.mkv", "size": 30},
            {"id": 5, "name": EPISODE3, "size": 31},
            {"id": 6, "name": "Pack/notes-canary.txt", "size": 3}])
        self.rows, self.created, self.calls = [self.pack], None, []
        self.api = Mock(side_effect=self.reply)
        self.where = f"https://comet.example.org/settings-canary/playback/{INFOHASH}/0/8/1/3?name=Show"
        self.send = Mock(side_effect=lambda method, source, headers: Probe(302, {"location": self.where}))
        self.worker = TorBox(Inputs(self.q), self.driver, Settings.from_env(ENV), relay=Mock(), secret=secret,
                             api=self.api, resolve=lambda *_: ["9.9.9.9"], send=self.send)
        self.out = io.StringIO()
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(contextlib.redirect_stderr(self.out))
        stack.enter_context(contextlib.redirect_stdout(self.out))

    def tearDown(self):
        self.assertEqual(self.out.getvalue(), "")  # a lookup writes nothing, whatever its outcome
        self.assertEqual(self.q.pending(), [])     # and it queues nothing: the caller does

    def reply(self, target, headers, form=None):
        self.calls.append(target.split("?")[0].rsplit("/", 1)[1])
        self.assertEqual(headers, {"Authorization": "Bearer " + KEY})
        if form is not None:
            status, data = self.created
        elif "/mylist?" in target:
            status, data = 200, self.rows
        else:
            status, data = 200, self.item
        return status, "", json.dumps(dict(success=status == 200, data=data)).encode()

    def digest(self, name):
        return hashlib.sha256(name.rsplit("/", 1)[-1].encode()).hexdigest()

    def refused(self, code, kind=None, **arguments):
        from media_inbox.addon import Unresolved
        with self.assertRaises(kind or Unresolved) as caught:
            self.worker.locate(**arguments)
        self.assertEqual(caught.exception.args, (code,))
        for secret in ("canary", KEY, INFOHASH):
            self.assertNotIn(secret, repr(caught.exception))

    def test_a_link_that_holds_the_hash_is_matched_without_any_request_to_its_host(self):
        link = (f"https://comet.example.org/settings-canary/playback/{INFOHASH.upper()}/0/8/n/n"
                "?torrent_name=Show.S01E03.1080p.WEB-canary.mkv&name=Show")
        self.assertEqual(self.worker.locate(link), (7, 5))
        self.send.assert_not_called()
        self.assertEqual(self.calls, ["mylist"])
        self.api.assert_called_once_with("/v1/api/torrents/mylist?limit=50", {"Authorization": "Bearer " + KEY})

    def test_a_link_that_names_no_torrent_is_asked_once_and_its_redirect_is_not_followed(self):
        self.assertEqual(self.worker.locate(PASTED), (7, 5))  # season 1, episode 3 of the redirect
        (method, source, headers), = (call.args for call in self.send.call_args_list)
        self.assertEqual((method, source.destination.url, headers), ("GET", PASTED, {}))
        self.assertEqual(self.calls, ["mylist"])

    def test_the_hash_of_a_listed_item_is_compared_in_lower_case(self):
        self.pack["hash"] = INFOHASH.upper()
        self.assertEqual(self.worker.locate(hint=Hint(INFOHASH, None, (1, 2))), (7, 4))

    def test_the_file_is_the_named_one_then_the_episode_then_the_only_video(self):
        other = self.digest("Pack/Show.S01E02.1080p.WEB-canary.mkv")
        for hint, expected in (
                (Hint(INFOHASH, self.digest(EPISODE3), None), 5),
                (Hint(INFOHASH, other, (1, 3)), 4),               # the name decides before the episode
                (Hint(INFOHASH, "f" * 64, (1, 3)), 5),            # a name that matches nothing: the episode
                (Hint(INFOHASH, None, (1, 3)), 5),
                (Hint(INFOHASH, None, (1, 9)), None),             # no such episode: the owner picks
                (Hint(INFOHASH, None, (2, 3)), None),
                (Hint(INFOHASH, None, None), None)):              # two videos and nothing to tell them apart
            with self.subTest(hint=hint.episode, name=bool(hint.name)):
                self.assertEqual(self.worker.locate(hint=hint), (7, expected))
        self.pack["files"] = self.pack["files"][1:]
        self.now += CATALOGUE_FOR
        self.assertEqual(self.worker.locate(hint=Hint(INFOHASH)), (7, 5))  # the only video of the item
        self.send.assert_not_called()

    def test_a_choice_must_be_of_one_file(self):
        self.pack["files"].append({"id": 8, "name": "Other/Show.S01E03.1080p.WEB-canary.mkv", "size": 31})
        self.pack["files"].append({"id": 9, "name": "Pack/Show.S01E03E04.mkv", "size": 31})
        for hint in (Hint(INFOHASH, self.digest(EPISODE3), None), Hint(INFOHASH, None, (1, 3)),
                     Hint(INFOHASH, None, (1, 4))):
            self.assertEqual(self.worker.locate(hint=hint), (7, None))

    def test_an_item_that_is_not_ready_is_queued_without_a_file(self):
        self.rows[0] = dict(id=7, hash=INFOHASH, download_finished=False, files=None)
        self.assertEqual(self.worker.locate(hint=Hint(INFOHASH, None, (1, 3))), (7, None))
        self.assertEqual(self.calls, ["mylist"])

    def test_a_listed_item_without_a_well_formed_hash_is_not_found_by_one(self):
        self.created = 404, None
        for value in (None, 7, INFOHASH[:39], INFOHASH + "0", "z" * 40):
            self.pack["hash"] = value
            self.now += CATALOGUE_FOR
            self.refused("not-cached", hint=Hint(INFOHASH))

    def test_the_first_listed_item_keeps_a_hash_that_two_share(self):
        self.rows.append(dict(self.pack, id=8))
        self.assertEqual(self.worker.locate(hint=Hint(INFOHASH, None, (1, 3))), (7, 5))

    def test_a_torrent_that_is_not_listed_is_added_only_if_the_provider_holds_it(self):
        self.rows, self.created = [], (200, {"hash": INFOHASH, "torrent_id": 9, "auth_id": "auth-canary"})
        self.item = dict(self.pack, id=9)
        self.assertEqual(self.worker.locate(PASTED), (9, 5))
        self.assertEqual(self.calls, ["mylist", "createtorrent", "myitem"])
        create = self.api.call_args_list[1]
        self.assertEqual(create.args, ("/v1/api/torrents/createtorrent", {"Authorization": "Bearer " + KEY},
                                       {"magnet": "magnet:?xt=urn:btih:" + INFOHASH, "add_only_if_cached": "true"}))
        self.assertEqual(self.api.call_args_list[2].args[0], "/v1/api/torrents/myitem?id=9")
        # The kept listing is dropped, so the next comparison page shows the new item.
        self.rows = [self.item]
        self.assertEqual({row["item"] for row in self.worker.catalogue()["files"]}, {9})
        self.assertEqual(self.calls[3:], ["mylist"])

    def test_an_added_item_that_is_not_ready_is_queued_without_a_file(self):
        self.rows, self.created = [], (200, {"torrent_id": 9})
        self.item = dict(id=9, download_finished=False, files=None)
        self.assertEqual(self.worker.locate(hint=Hint(INFOHASH, None, (1, 3))), (9, None))

    def test_what_the_provider_does_not_hold_is_not_added(self):
        self.rows, self.created = [], (404, None)
        self.refused("not-cached", hint=Hint(INFOHASH))
        self.assertEqual(self.calls, ["mylist", "createtorrent"])

    def test_a_reply_to_the_add_that_names_no_item_is_refused(self):
        self.rows = []
        for data in (None, [], {}, {"torrent_id": "9"}, {"torrent_id": True}, {"torrent_id": 0},
                     {"torrent_id": -1}, {"torrent_id": 2**53}, {"queued_id": 3, "hash": INFOHASH}):
            self.created = 200, data
            self.refused("invalid-response", Rejected, hint=Hint(INFOHASH))
        self.created = 403, None
        self.refused("provider-denied", Rejected, hint=Hint(INFOHASH))
        self.assertNotIn("myitem", self.calls)

    def test_a_link_whose_host_does_not_answer_with_a_torrent_is_refused(self):
        for where in ("https://files.example.org/dld/abc?token=token-canary", "",
                      f"https://comet.example.org/x/{INFOHASH}/y/{'f' * 40}"):
            self.where = where
            self.refused("link-unreadable", link=PASTED)
        self.send.side_effect = lambda *_: Probe(200, {})
        self.refused("link-unreadable", link=PASTED)
        self.send.side_effect = Rejected("invalid-response")
        self.refused("link-unreadable", link=PASTED)
        for fault in (OSError("down canary"), TimeoutError(), http.client.BadStatusLine("canary"),
                      __import__("ssl").SSLCertVerificationError("canary")):
            self.send.side_effect = fault
            self.refused("link-unreachable", link=PASTED)
        self.assertEqual(self.calls, [])  # the provider is not asked about a link that names nothing

    def test_a_link_that_is_not_an_https_playback_link_is_never_requested(self):
        for link in ("https://aio.example.org/stream/opaque-canary", "http://aio.example.org/playback/opaque-canary",
                     "https://web.stremio.com/#/player/opaque-canary", "not a link canary"):
            self.refused("link-unreadable", link=link)
        self.send.assert_not_called()

    def test_a_private_host_is_refused_before_any_request(self):
        self.worker.dns = lambda *_: ["10.0.0.5"]
        self.refused("address", security.DestinationError, link=PASTED)
        self.send.assert_not_called()

    def test_a_closed_gate_holds_before_any_request(self):
        self.driver.gate = lambda *_: False
        for arguments in (dict(link=PASTED), dict(hint=Hint(INFOHASH))):
            with self.assertRaises(Held):
                self.worker.locate(**arguments)
        self.assertEqual((self.send.call_count, self.calls), (0, []))
        # The gate is asked again when the link's host is looked up: one that closed meanwhile holds.
        answers = iter([True, False])
        self.driver.gate = lambda *_: next(answers)
        with self.assertRaises(Held):
            self.worker.locate(PASTED)
        self.assertEqual((self.send.call_count, self.calls, list(answers)), (0, [], []))
        # A provider that asked the inbox to wait is not asked again before that time.
        self.driver.gate = lambda *_: True
        with self.q._write() as db:
            db.execute("INSERT OR REPLACE INTO settings VALUES('torbox.retry',?)", (self.now + 60,))
        with self.assertRaises(Held):
            self.worker.locate(PASTED)
        self.assertEqual((self.send.call_count, self.calls), (0, []))

    def test_requests_for_pasted_links_share_one_hourly_budget(self):
        self.worker.settings = replace(self.worker.settings, submissions_per_hour=3)
        self.rows, self.created = [], (404, None)
        self.refused("not-cached", link=PASTED)                    # two requests: the host and the add
        self.refused("not-cached", hint=Hint(INFOHASH))            # one: the add
        self.refused("rate-limit", Capacity, link=PASTED)          # none left, and nothing is sent
        self.refused("rate-limit", Capacity, hint=Hint(INFOHASH))
        self.assertEqual((self.send.call_count, self.calls.count("createtorrent")), (1, 2))
        self.rows = [self.pack]
        self.now += CATALOGUE_FOR
        self.assertEqual(self.worker.locate(hint=Hint(INFOHASH, None, (1, 3))), (7, 5))  # a listed item costs none
        self.now += 3600
        self.assertEqual(self.worker.locate(PASTED), (7, 5))

    def test_a_disabled_provider_holds(self):
        self.worker.settings = replace(self.worker.settings, torbox_auth="disabled")
        with self.assertRaises(Held):
            self.worker.locate(PASTED)
        self.assertEqual((self.send.call_count, self.calls), (0, []))
