import hashlib
import ipaddress
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock
from urllib.parse import quote

from media_inbox import security
from media_inbox.aria2 import Driver
from media_inbox.db import Conflict, Duplicate, Queue
from media_inbox.direct import Held, Probe, Rejected, Retry
from media_inbox.inputs import Inputs
from media_inbox.relay import Relay
from media_inbox.settings import ConfigError, Settings
from media_inbox.torbox import TorBox


KEY = "synthetic-account+canary"
URL = "https://cdn.example.org/file?signature=temporary-canary"
ENV = dict(PUBLIC_ORIGIN="https://inbox.example.org", LIBRARY_ID="1" * 32,
           TORBOX_AUTH="query", TORBOX_LIFETIME_SECONDS="3600", TORBOX_SPLITS="4",
           RELAY_BIND="10.90.1.3", RELAY_PEER="10.90.1.2")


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
        self.tag = '"stable"'
        self.send = Mock(side_effect=self.probe)
        self.worker = TorBox(self.inputs, self.driver, Settings.from_env(ENV), secret=self.secret,
                             api=self.api, resolve=lambda *_: ["1.1.1.1"], send=self.send)

    def reply(self, target, headers):
        data = self.item if "/mylist?" in target else self.url
        return 200, "", json.dumps(dict(success=True, data=data)).encode()

    def probe(self, method, source, headers):
        self.assertNotIn(KEY, repr(headers))
        if method == "HEAD":
            return Probe(200, {"content-length": "20", "etag": self.tag})
        return Probe(206, {"content-length": "1", "content-range": "bytes 0-0/20", "etag": self.tag})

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

    def test_only_cdn_reaches_rpc(self):
        self.worker.tick()
        self.assertEqual(self.api.call_args_list[0].args[1], {"Authorization": "Bearer " + KEY})
        target, headers = self.api.call_args.args
        self.assertEqual(headers, {})
        self.assertEqual(target, "/v1/api/torrents/requestdl?torrent_id=7&file_id=0&token=" + quote(KEY))
        method, urls, opts = self.rpc.call.call_args.args
        self.assertEqual((method, urls, opts["out"]), ("addUri", [URL], "media.mp4"))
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
            self.url = URL + value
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
        TorBox(self.inputs, self.driver, self.worker.settings, secret=self.secret, api=self.api).tick()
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

    def test_only_latest_unexpired_lookup_can_start_work(self):
        remote = self.worker.remote = Mock(return_value=None)
        value = "a" * 40
        old = self.worker.prepare_remote(value)["confirm"]
        current = self.worker.prepare_remote(value)["confirm"]
        with self.assertRaises(ValueError):
            self.worker.prepare_remote(value, confirm=old)
        self.now += 300
        with self.assertRaises(ValueError):
            self.worker.prepare_remote(value, confirm=current)
        self.assertEqual([c.args[0] for c in remote.call_args_list], ["lookup", "lookup"])

    def test_concurrent_confirmation_claims_once(self):
        value = "b" * 40
        self.worker.remote = Mock(return_value=None)
        confirm = self.worker.prepare_remote(value)["confirm"]
        both = Barrier(2, timeout=5)

        def remote(action, *_):
            if action == "lookup":
                both.wait()
                return None
            return 7

        self.worker.remote.side_effect = remote
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: self.worker.prepare_remote(value, confirm=confirm), range(2)))
        self.assertCountEqual([row["result"] for row in results], ["found", "unknown"])
        self.assertEqual([c.args[0] for c in self.worker.remote.call_args_list].count("create"), 1)

    def test_lost_create_is_lookup_only_across_restart(self):
        digest = "a" * 40
        magnet = "magnet:?xt=urn:btih:" + digest.upper() + "&tr=private-canary"
        def remote(action, kind, value, headers):
            self.assertEqual((kind, value), ("torrent", digest))
            if action == "create":
                raise TimeoutError
        transport = self.worker.remote = Mock(side_effect=remote)
        lookup = self.worker.prepare_remote(magnet)
        self.assertEqual(lookup["result"], "consent-required")
        with self.assertRaises(ValueError):
            self.worker.prepare_remote("b" * 40, confirm=lookup["confirm"])
        self.assertEqual(self.worker.prepare_remote(digest, confirm=lookup["confirm"])["result"], "unknown")
        worker = TorBox(Inputs(Queue(self.root / "db")), self.driver, self.worker.settings,
                        api=self.api, remote=transport, secret=self.secret)
        self.assertEqual(worker.prepare_remote(magnet, confirm=lookup["confirm"])["result"], "unknown")
        transport.side_effect = lambda *_: 23
        self.assertEqual(worker.prepare_remote(digest, confirm=lookup["confirm"])["source"],
                         {"type": "torbox", "kind": "torrent", "item": 23})
        self.assertEqual([c.args[0] for c in transport.call_args_list].count("create"), 1)
        self.assertNotIn(b"private-canary", (self.root / "db").read_bytes())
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
        self.listing(self.item)
        self.now += 899
        with self.assertRaises(Held):
            self.worker.catalogue()
        restarted = TorBox(self.inputs, self.driver, configured, secret=self.secret, api=self.api)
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
        for relay in (None, Mock()):
            self.worker.relay = relay
            for status in (401, 403, 404, 410):
                with self.subTest(relay=relay is not None, status=status):
                    jid = self.jid if item == 7 else self.inputs.torbox(item, 0, submitter="test")
                    self.item["id"], item = item, item + 1
                    self.send.side_effect = lambda *_: Probe(status)
                    self.worker.tick()
                    job = self.q.get(jid)
                    self.assertEqual((job["state"], job["attempts"], job["last_error_code"]), ("queued", 1, None))
                    self.assertEqual(job["next_attempt_at"], self.now + 60)
        relay.issue.assert_not_called()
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

    def test_relay_mode_caps_connections_over_all_engine_rows(self):
        local = security.Vetted(security.Destination("http", "127.0.0.1", 6801, "/grant-fixture"),
                                (ipaddress.ip_address("127.0.0.1"),))
        cases = ((4, (), 4), (4, ("active",), None), (4, ("waiting",), None), (2, ("active",), 2),
                 (2, ("active", "waiting"), None), (3, ("waiting",), 1), (3, ("active", "active"), None),
                 (1, ("active", "waiting", "active"), 1), (1, ("active",) * 4, None),
                 (4, ("paused", "complete", "error", "removed"), 4))
        for relayed in (True, False):
            for splits, statuses, expected in cases:
                with self.subTest(relay=relayed, splits=splits, rows=statuses):
                    self.setUp()  # a fresh queue and engine for every case
                    self.worker.settings = replace(self.worker.settings, torbox_splits=splits)
                    relay = Mock()
                    relay.issue.return_value = local
                    self.worker.relay = relay if relayed else None
                    with self.q._write() as db:  # leave the relay's limit as the only one in play
                        db.execute("INSERT OR REPLACE INTO settings VALUES('max_concurrent','10')")
                    self.driver.poll()  # as above: the rows added next belong to no job of this fixture
                    self.rpc.snapshot.return_value.update(
                        {f"row{n}": {"status": status, "dir": f"/downloads/other{n}"}
                         for n, status in enumerate(statuses)})
                    self.worker.tick()
                    if relayed and expected is None:
                        self.api.assert_not_called()
                        relay.issue.assert_not_called()
                        self.rpc.call.assert_not_called()
                        job = self.q.get(self.jid)
                        self.assertEqual((job["state"], job["attempts"]), ("resolving", 0))
                        continue
                    wanted = str(expected if relayed else splits)  # without a relay the setting stands
                    method, urls, opts = self.rpc.call.call_args.args
                    self.assertEqual(urls, [local.destination.url if relayed else URL])
                    self.assertEqual((opts["split"], opts["max-connection-per-server"]), (wanted, wanted))
