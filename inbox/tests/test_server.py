import contextlib
import hashlib
import io
import json
import os
import secrets
import socket
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from media_inbox.auth import Auth, COOKIE, Request
from media_inbox.db import Conflict, Queue
from media_inbox.limits import Limits
from media_inbox.inputs import Inputs
from media_inbox.providers import Providers, Secret, TorBox
from media_inbox.server import JobHandler, Jobs


ORIGIN = "https://inbox.invalid"
URL = "https://files.example.org/video?token=CANARY"


class JobTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        key = Path(tmp.name) / "key"
        key.write_text(secrets.token_hex(32))
        self.now = 100
        self.queue = Queue(Path(tmp.name) / "db", clock=lambda: self.now)
        self.auth = Auth(self.queue, ORIGIN, secrets.token_bytes(32))
        password = secrets.token_urlsafe()
        self.auth.setup(Request(ORIGIN, restricted_setup=True), password)
        cookie = self.auth.login(Request(ORIGIN), password=password).split(";")[0].split("=")[1]
        self.owner = Request(ORIGIN, cookie=cookie)
        self.device = Request(bearer=self.auth.issue(self.owner, "phone"))
        self.api = Jobs(self.auth, Inputs(self.queue, key), Providers(TorBox(Secret("CANARY"))),
                        SimpleNamespace(max_queue=100, submissions_per_hour=60),
                        resolve=lambda *_: ["1.1.1.1"])

    def post(self, data, request=None):
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        return self.api.handle(request or self.device, "POST", "/api/v1/jobs", io.BytesIO(raw), len(raw))

    def get(self, route):
        status, body = self.api.handle(self.device, "GET", "/api/v1/" + route)
        self.assertEqual(status, 200)
        self.assertNotIn("CANARY", json.dumps(body))
        return body

    def test_readiness_does_not_disable_history_or_liveness(self):
        self.api.health = Mock()
        for reason in ("database", "aria2", "library", "space", "egress", "backup"):
            self.api.health.check.return_value = {reason: False}
            for url in ("/healthz", "/api/v1/healthz"):
                self.assertEqual(self.api.handle(Request(), "GET", url),
                                 (503, {"ready": False, "reasons": [reason], "checks": {reason: False}}))
            self.assertEqual(self.api.handle(Request(), "GET", "/livez"), (200, {"live": True}))
            self.get("jobs")
        self.api.health.check.return_value = {"egress": True}
        self.assertEqual(self.api.handle(Request(), "GET", "/healthz"),
                         (200, {"ready": True, "reasons": [], "checks": {"egress": True}}))

    def test_t27_outages_gates_and_idle_library(self):
        from datetime import UTC, datetime
        from unittest import mock
        from uuid import uuid4
        from media_inbox.aria2 import Driver, Transfer
        from media_inbox.health import Health
        from media_inbox.library import Library, MARKER
        from media_inbox.rpc import RpcError
        from media_inbox.security import Destination, Vetted
        from media_inbox.storage import GIB, Storage

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        state = root / "state"
        (state / "backup").mkdir(parents=True)
        (state / "backup" / "inbox-2026-12-17.sqlite").write_bytes(b"copy")
        downloads = root / "downloads"
        for area in ("incoming", "review", "quarantine"):
            (downloads / area).mkdir(parents=True)
        lib_dir = root / "library"
        lib_dir.mkdir()
        lib_id = uuid4()
        (lib_dir / MARKER).write_text(f"library_id={lib_id}\n")

        now = datetime(2026, 12, 17, 12, 0, tzinfo=UTC).timestamp()
        q = Queue(state / "inbox.sqlite", clock=lambda: now)
        settings = SimpleNamespace(max_job_gib=120, downloads_max_gib=150, min_free_gib=200,
                                   library_id=lib_id, library_soft_gib=350)
        storage = Storage(q, settings, root=downloads)
        library = Library(q, settings, root=lib_dir, state=state)
        egress_ok = True
        rpc = Mock()
        rpc.snapshot.return_value = {}
        rpc.call.side_effect = lambda m, *a: {"version": "1.37.0"} if m == "getVersion" else a[-1]["gid"]
        driver = Driver(q, rpc, storage=storage, gate=lambda *_: egress_ok,
                        incoming=downloads / "incoming")
        health = Health(q, rpc, storage, egress=lambda: egress_ok,
                        library=lambda: library.available, state=state, clock=lambda: now)
        api = Jobs(self.auth, Inputs(q, Path(tmp.name) / "k"), self.api.providers,
                   self.api.settings, resolve=lambda *_: ["1.1.1.1"], health=health)

        fs = SimpleNamespace(f_flag=0, f_frsize=1, f_bavail=400 * GIB)
        with mock.patch("os.statvfs", return_value=fs), mock.patch("os.fstatvfs", return_value=fs):
            self.assertTrue(library.refresh())
            self.assertEqual(api.handle(Request(), "GET", "/healthz")[0], 200)

            # 1. Idle health loop touches zero library descriptors; marker loss pauses only imports.
            real_open = os.open
            lib_opens = []
            def spy_open(path, *args, **kw):
                if str(path) == str(lib_dir):
                    lib_opens.append(path)
                return real_open(path, *args, **kw)
            with mock.patch("os.open", side_effect=spy_open):
                for _ in range(3):
                    self.assertEqual(api.handle(Request(), "GET", "/healthz")[0], 200)
            self.assertEqual(lib_opens, [])

            org = q.submit("org", submitter="test")
            q.transition(org, "resolving")
            gid = q.prepare_dispatch(org, 10)
            q.reconcile(org, gid, found=True)
            q.transition(org, "verifying")
            q.transition(org, "organising")
            (lib_dir / MARKER).unlink()
            self.assertFalse(library.ready(org))
            self.assertEqual(q.get(org)["state"], "waiting-library")
            status, body = api.handle(Request(), "GET", "/api/v1/healthz")
            self.assertEqual((status, body["reasons"]), (503, ["library"]))
            self.assertTrue((state / "markers" / "inbox-library").exists())
            self.assertEqual(api.handle(Request(), "GET", "/livez"), (200, {"live": True}))
            self.assertEqual(api.handle(self.device, "GET", "/api/v1/jobs")[0], 200)
            dl = q.submit("dl1", submitter="test")
            q.transition(dl, "resolving")
            src = Vetted(Destination("https", "example.org", 443, "/a"), ())
            self.assertIsNotNone(driver.dispatch(dl, Transfer(src, "a.mkv", 10, None, False)))
            (lib_dir / MARKER).write_text(f"library_id={lib_id}\n")
            self.assertTrue(library.refresh())
            self.assertEqual(api.handle(Request(), "GET", "/healthz")[0], 200)

            # 2. Exhausted space -> 503 + waiting-space; recovery drains the queue.
            fs.f_bavail = 199 * GIB
            status, body = api.handle(Request(), "GET", "/healthz")
            self.assertEqual((status, body["reasons"]), (503, ["storage"]))
            self.assertTrue((state / "markers" / "inbox-storage").exists())
            self.assertEqual(api.handle(Request(), "GET", "/livez"), (200, {"live": True}))
            rpc.call.reset_mock()
            waiting = q.submit("dl2", submitter="test")
            q.transition(waiting, "resolving")
            self.assertIsNone(driver.dispatch(waiting, Transfer(src, "b.mkv", 10, None, False)))
            self.assertEqual(q.get(waiting)["state"], "waiting-space")
            rpc.call.assert_not_called()
            fs.f_bavail = 400 * GIB
            self.assertEqual(api.handle(Request(), "GET", "/healthz")[0], 200)
            self.assertIn(waiting, [row["id"] for row in q.pending()])
            q.transition(waiting, "resolving")
            self.assertIsNotNone(driver.dispatch(waiting, Transfer(src, "b.mkv", 10, None, False)))

            # 3. RPC outage -> 503 aria2; UI and liveness stay up.
            rpc.call.side_effect = RpcError()
            status, body = api.handle(Request(), "GET", "/healthz")
            self.assertEqual((status, body["reasons"]), (503, ["aria2"]))
            self.assertTrue((state / "markers" / "inbox-aria2").exists())
            self.assertEqual(api.handle(Request(), "GET", "/livez"), (200, {"live": True}))
            self.assertEqual(api.handle(self.device, "GET", "/api/v1/jobs")[0], 200)
            rpc.call.side_effect = lambda m, *a: {"version": "1.37.0"} if m == "getVersion" else a[-1]["gid"]

            # 4. Failed egress -> 503 egress and zero RPC starts.
            egress_ok = False
            status, body = api.handle(Request(), "GET", "/healthz")
            self.assertEqual((status, body["reasons"]), (503, ["egress"]))
            rpc.call.reset_mock()
            blocked = q.submit("dl3", submitter="test")
            q.transition(blocked, "resolving")
            with self.assertRaises(Conflict):
                driver.dispatch(blocked, Transfer(src, "c.mkv", 10, None, False))
            rpc.call.assert_not_called()

    def test_provider_aliases_bypass_direct_resolution(self):
        self.api.resolve = Mock(side_effect=AssertionError)
        status, result = self.post({"url": "torbox:42/0"})
        self.assertEqual(status, 201)
        for alias in ({"url": "torbox:torrent/042/0"},
                      {"url": "https://torbox.app/dashboard/torrents/42/0"},
                      {"source": {"type": "torbox", "item": 42, "file": 0}}):
            self.assertEqual(self.post(alias), (409, {"duplicate_of": result["id"]}))

    def test_only_torrent_items_are_accepted_and_stored_web_downloads_stay_readable(self):
        refused = (422, {"error": "unsupported", "reason": "invalid-input"})
        for kind in ("webdl", "", "Torrent", None, 1):
            with self.subTest(kind=kind):
                self.assertEqual(self.post({"source": {"type": "torbox", "kind": kind, "item": 7, "file": 0}}),
                                 refused)
        self.assertEqual(self.post({"source": {"type": "torbox", "kind": "torrent", "item": 7, "file": 0}})[0],
                         201)
        # An older database may hold web downloads, all failed: they still list, show and cancel.
        legacy = "01JABCDEFGHJKMNPQRSTVWXYZ0"
        with self.queue._write() as db:
            db.execute("""INSERT INTO jobs(id, created_at, updated_at, submitter, state, provider,
                                           input_sha256, input_redacted, resource_ref, last_error_code)
                          VALUES(?, 1, 2, 'phone', 'failed', 'torbox', ?, 'torbox', ?, 'unsafe-source')""",
                       (legacy, hashlib.sha256(b"torbox:webdl:9:0").hexdigest(),
                        json.dumps({"item": 9, "file": 0, "webdl": 1})))
            db.execute("""INSERT INTO events(job_id, at, from_state, to_state)
                          VALUES(?, 2, 'resolving', 'failed')""", (legacy,))
        listed = self.get("jobs?state=failed")["jobs"]
        self.assertEqual([(row["id"], row["provider"], row["last_error_code"]) for row in listed],
                         [(legacy, "torbox", "unsafe-source")])
        shown = self.get("jobs/" + legacy)
        self.assertEqual((shown["state"], shown["events"][-1]["to_state"]), ("failed", "failed"))
        self.assertEqual(self.api.handle(self.device, "POST", f"/api/v1/jobs/{legacy}/cancel"),
                         (202, {"id": legacy, "control": "cancel"}))
        self.queue.finish_control(legacy, "cancel")
        self.assertEqual(self.get("jobs/" + legacy)["state"], "cancelled")

    def test_a_stored_profile_name_stays_readable(self):
        ident = self.queue.submit("fixture-source", submitter="phone")
        with self.queue._write() as db:
            db.execute("UPDATE jobs SET auth_profile='legacy-name' WHERE id=?", (ident,))
        self.assertEqual([row["id"] for row in self.get("jobs")["jobs"]], [ident])
        self.assertEqual(self.get("jobs/" + ident)["state"], "queued")
        self.assertNotIn("auth_profile", self.get("jobs/" + ident))

    def test_provider_routes_owner_only(self):
        adapter = self.api.torbox = Mock()
        def send(path, data, actor):
            body = json.dumps(data).encode()
            return self.api.handle(actor, "POST", "/api/v1/torbox/" + path, io.BytesIO(body), len(body))
        value = {"value": "a" * 40}
        for path in ("files", "select", "catalogue"):
            self.assertEqual(send(path, value, self.device)[0], 403)
        self.assertFalse(adapter.mock_calls)
        self.assertEqual(send("catalogue", value, self.owner)[0], 400)
        adapter.catalogue.assert_not_called()
        adapter.catalogue.return_value = {"files": [], "limited": False}
        self.assertEqual(self.api.handle(self.owner, "POST", "/api/v1/torbox/catalogue",
                                         io.BytesIO(), 0), (200, adapter.catalogue.return_value))
        adapter.catalogue.assert_called_once_with()
        adapter.choices.return_value = {"files": []}
        self.assertEqual(send("files", {"job_id": "job"}, self.owner)[0], 200)
        self.assertEqual(send("select", {"job_id": "job", "source": {}}, self.owner)[0], 202)
        # No route of its own creates or looks up a provider item: a submitted link alone does.
        for path, data in (("lookup", value), ("create", {**value, "confirm": "fixture"})):
            self.assertEqual(send(path, data, self.owner), (400, {"error": "bad-request"}))
        self.assertEqual([call[0] for call in adapter.mock_calls], ["catalogue", "choices", "select"])

    def test_an_addon_link_is_queued_as_the_provider_item_it_plays(self):
        adapter = self.api.torbox = Mock()
        adapter.locate.return_value = (42, 5)
        self.api.resolve = Mock(side_effect=AssertionError)  # never vetted as a file link
        link = "https://aio.example.org/playback/opaque-canary/second?name=Show-canary"
        status, result = self.post(dict(url=link, category="series"))
        self.assertEqual(status, 201)
        adapter.locate.assert_called_once_with(link)
        job = self.queue.get(result["id"])
        self.assertEqual((job["provider"], json.loads(job["resource_ref"]), job["secret_ref"]),
                         ("torbox", {"item": 42, "file": 5}, None))
        self.assertEqual(job["input_sha256"], hashlib.sha256(b"torbox:42:5").hexdigest())
        self.assertEqual(self.post({"url": "torbox:42/5"}), (409, {"duplicate_of": result["id"]}))
        self.assertEqual(self.post(dict(url=link)), (409, {"duplicate_of": result["id"]}))
        # An item whose file is not certain is queued alone; the owner picks the file.
        for item, other in ((43, "https://comet.elfhosted.com/settings-canary/playback/" + "a" * 40 + "/0/1/n/n?name=x"),
                            (44, "https://addon.example.net/key-canary/resolve/torbox/" + "b" * 40 + "/null/0/file.mkv")):
            adapter.locate.return_value = (item, None)
            status, result = self.post(dict(url=other))
            self.assertEqual(status, 201)
            self.assertEqual(json.loads(self.queue.get(result["id"])["resource_ref"]), {"item": item})
        # Nothing of a link is kept: the database holds numbers only.
        with self.queue._connection() as db:
            stored = "\n".join(db.iterdump()).lower()
        for part in ("canary", "aio.example.org", "elfhosted", "playback", "resolve", "a" * 40, "b" * 40):
            self.assertNotIn(part, stored)

    def test_an_addon_link_that_cannot_be_queued_names_its_reason(self):
        from media_inbox.addon import Unresolved
        from media_inbox.db import Capacity
        from media_inbox.direct import Held, Rejected, Retry
        from media_inbox.security import DestinationError
        adapter = self.api.torbox = Mock()
        link = "https://aio.example.org/playback/opaque-canary"
        refusal = lambda reason: (422, {"error": "unsupported", "reason": reason})
        for fault, expected in ((Unresolved("link-unreadable"), refusal("link-unreadable")),
                                (Unresolved("link-unreachable"), refusal("link-unreachable")),
                                (Unresolved("not-cached"), refusal("not-cached")),
                                (Unresolved("opaque-canary"), refusal("invalid-input")),
                                (DestinationError("address"), refusal("address")),
                                (DestinationError("dns"), refusal("dns")),
                                (Rejected("provider-denied"), (422, {"error": "provider-denied"})),
                                (Rejected("invalid-response"), (422, {"error": "invalid-response"})),
                                (Retry(30), (429, {"error": "provider-backoff", "retry_after": 30})),
                                (Capacity("rate-limit"), (429, {"error": "rate-limit"})),
                                (Held(), (503, {"error": "unavailable"})),
                                (OSError("opaque-canary"), (503, {"error": "unavailable"}))):
            with self.subTest(fault=repr(fault)):
                adapter.locate.side_effect = fault
                self.assertEqual(self.post(dict(url=link)), expected)
        self.assertEqual(self.queue.pending(), [])
        # Only an add-on link is read this way: any other refused link keeps its own reason.
        adapter.reset_mock()
        for url, reason in (("http://aio.example.org/playback/opaque-canary", "scheme"),
                            ("https://user:pw@aio.example.org/playback/opaque-canary", "credentials"),
                            ("https://aio.localhost/playback/opaque-canary", "host"),
                            ("https://aio.example.org:8080/playback/opaque-canary", "port"),
                            ("https://files.example.org/stream/opaque-canary.mkv", "unsupported-source")):
            with self.subTest(reason=reason):
                self.assertEqual(self.post(dict(url=url)), refusal(reason))
        adapter.locate.assert_not_called()
        # Without the provider the link stays what it was: refused as an add-on link, and never read.
        self.api.providers = Providers(None)
        self.assertEqual(self.post(dict(url=link)), refusal("provider-disabled"))
        self.api.torbox = None
        self.assertEqual(self.post(dict(url=link)), refusal("addon"))
        adapter.locate.assert_not_called()

    def test_a_torrent_a_client_read_from_a_link_is_queued_by_its_hash(self):
        from media_inbox.addon import Hint
        adapter = self.api.torbox = Mock()
        adapter.locate.return_value = (42, 5)
        infohash, name = "0123456789abcdef0123456789abcdef01234567", "c" * 64
        source = dict(type="torbox", kind="torrent", hash=infohash.upper(), name=name, season=1, episode=3)
        status, result = self.post(dict(source=source))
        self.assertEqual(status, 201)
        adapter.locate.assert_called_once_with(hint=Hint(infohash, name, (1, 3)))
        self.assertEqual(json.loads(self.queue.get(result["id"])["resource_ref"]), {"item": 42, "file": 5})
        for fields, hint in ((dict(hash=infohash), Hint(infohash)),
                             (dict(hash=infohash, name=name), Hint(infohash, name)),
                             (dict(hash=infohash, season=0, episode=999), Hint(infohash, None, (0, 999)))):
            adapter.locate.reset_mock()
            self.assertEqual(self.post(dict(source=dict(type="torbox", **fields))),
                             (409, {"duplicate_of": result["id"]}))
            adapter.locate.assert_called_once_with(hint=hint)
        with self.queue._connection() as db:
            stored = "\n".join(db.iterdump()).lower()
        self.assertFalse(infohash in stored or name in stored)
        adapter.locate.reset_mock()
        good = dict(type="torbox", hash=infohash)
        for bad in (dict(good, hash=infohash[:39]), dict(good, hash=infohash + "0"), dict(good, hash="g" * 40),
                    dict(good, hash=None), dict(good, hash=[infohash]), dict(good, hash=int(infohash, 16)),
                    dict(good, name="C" * 64), dict(good, name="c" * 63), dict(good, name=None),
                    dict(good, season=1), dict(good, episode=3), dict(good, season=True, episode=3),
                    dict(good, season="1", episode="3"), dict(good, season=1.0, episode=3),
                    dict(good, season=-1, episode=3), dict(good, season=100, episode=3),
                    dict(good, season=1, episode=0), dict(good, season=1, episode=1000),
                    dict(good, item=42), dict(good, file=5), dict(good, item=42, file=5), dict(good, link="x"),
                    dict(good, kind="webdl"), dict(good, type="other"), dict(hash=infohash)):
            with self.subTest(source=str(bad)[:70]):
                self.assertEqual(self.post(dict(source=bad)), (422, {"error": "unsupported", "reason": "invalid-input"}))
        adapter.locate.assert_not_called()
        self.api.torbox = None
        self.assertEqual(self.post(dict(source=good)), (422, {"error": "unsupported", "reason": "provider-disabled"}))
        self.api.providers = Providers(None)
        self.assertEqual(self.post(dict(source=good)), (422, {"error": "unsupported", "reason": "provider-disabled"}))

    def test_submit_race_history_and_controls(self):
        data = dict(url=URL, title="CANARY", category="movie")
        with ThreadPoolExecutor(4) as pool:
            results = sorted(pool.map(self.post, [data] * 4), key=lambda r: r[0])
        self.assertEqual([201, 409, 409, 409], [r[0] for r in results])
        ident = results[0][1]["id"]
        self.assertEqual(results[1:], [(409, {"duplicate_of": ident})] * 3)
        self.assertIsNone(self.queue.get(ident)["auth_profile"])
        self.assertEqual(self.post(dict(url=URL.replace("files", "FILES")))[0], 409)
        self.assertEqual(self.get("jobs?state=review")["jobs"], [])
        self.assertEqual(self.get("jobs?state=queued&limit=1")["jobs"][0]["id"], ident)
        self.assertEqual(self.get("jobs/" + ident)["events"][0]["to_state"], "queued")
        self.assertEqual(self.get("status")["counts"], {"queued": 1})
        self.assertEqual(self.api.handle(self.device, "POST", f"/api/v1/jobs/{ident}/cancel")[0], 202)
        self.assertEqual(self.queue.get(ident)["control"], "cancel")

    def test_invalid_inputs_and_denials(self):
        for raw in (b"[]", b'{"url":"a","url":"b"}', b"\xff", b"[" * 1500):
            self.assertEqual(self.post(raw)[0], 400)
        self.assertEqual(self.api.handle(self.device, "POST", "/api/v1/jobs", None, 65537)[0], 413)
        for data in (dict(url=URL, category=[]), dict(url=URL, title=URL),
                     dict(url=URL, extra=True), dict(url=URL, extra=""),
                     # auth_profile is no longer a field: any value, even empty, is an unexpected field.
                     dict(url=URL, auth_profile="CANARY"), dict(url=URL, auth_profile=""),
                     dict(url="torbox:42/0", auth_profile=""),
                     dict(source=dict(type="torbox", item=42, file=0), auth_profile=""),
                     dict(source=dict(type="torbox", item=True)), dict(source=dict(type="other")),
                     dict(url="https://127.0.0.1/"), dict(url="https://[::ffff:10.0.0.1]/")):
            status, body = self.post(data)
            self.assertEqual(status, 422)
            self.assertNotIn("CANARY", str(body))
        self.api.resolve = lambda *_: ["1.1.1.1", "192.168.10.1"]
        self.assertEqual(self.post(dict(url=URL))[0], 422)
        self.assertEqual(self.post({}, Request(ORIGIN))[0], 401)
        self.assertEqual(self.post({}, Request("https://other.invalid", cookie=self.owner.cookie))[0], 403)
        self.auth.revoke(self.owner, "phone")
        self.assertEqual(self.post({}, self.device)[0], 401)
        self.assertEqual(self.queue.pending(), [])

    def test_a_refused_submission_names_its_fixed_reason(self):
        self.api.providers = Providers(None)
        for data, reason in (
                (dict(url=URL, category="poem"), "invalid-input"),
                (dict(url="https://files.example.org/a b.mkv"), "characters"),
                (dict(url="http://files.example.org/a.mkv"), "scheme"),
                (dict(url="https://user:pw@files.example.org/a.mkv"), "credentials"),
                (dict(url="https://files.localhost/a.mkv"), "host"),
                (dict(url="https://files.example.org:8080/a.mkv"), "port"),
                (dict(url="https://addon.strem.fun/a.mkv"), "addon"),
                (dict(url="https://files.example.org/resolve/a.mkv"), "addon"),
                (dict(url="https://127.0.0.1/a.mkv"), "address"),
                (dict(url="https://files.example.org/stream/a.mkv"), "unsupported-source"),
                (dict(url="https://files.example.org/list.m3u8"), "unsupported-source"),
                (dict(source=dict(type="torbox", item=42, file=0)), "provider-disabled"),
                (dict(url="torbox:42/0"), "provider-disabled")):
            with self.subTest(reason=reason, data=data):
                self.assertEqual(self.post(data), (422, {"error": "unsupported", "reason": reason}))
        self.api.providers = Providers(TorBox(Secret("CANARY")))
        self.assertEqual(self.post(dict(source=dict(type="torbox", item=2**63, file=0))),
                         (422, {"error": "unsupported", "reason": "invalid-selection"}))
        self.api.resolve = Mock(side_effect=OSError)
        self.assertEqual(self.post(dict(url=URL)), (422, {"error": "unsupported", "reason": "dns"}))
        self.assertEqual(self.queue.pending(), [])

    def test_a_refusal_reply_carries_nothing_from_the_link(self):
        for url in ("https://CANARY.example.org:9/CANARY",
                    "https://CANARY@files.example.org/CANARY",
                    "https://files.example.org/stream/CANARY.mkv?CANARY=1",
                    "javascript:CANARY",
                    "https://files.example.org/\u001b[31mCANARY",
                    "https://xn--CANARY.example.org/a",
                    "https://CANARY.strem.fun/play"):
            with self.subTest(url=url):
                self.api.resolve = lambda *_: ["10.0.0.1"]
                status, body = self.post(dict(url=url, title="CANARY"))
                self.assertEqual((status, body["error"]), (422, "unsupported"))
                self.assertNotIn("canary", json.dumps(body).lower())
                self.assertIn(body["reason"], {"invalid-input", "characters", "scheme", "credentials", "host",
                                               "port", "addon", "dns", "address", "unsupported-source"})

    def test_an_unknown_or_uncoded_error_is_still_invalid_input(self):
        from media_inbox.server import Refused
        for code in ("CANARY", None, ["host"], "Invalid provider reference"):
            self.assertEqual(Refused(code).args, ("invalid-input",))
        self.api.inputs.direct = Mock(side_effect=ValueError("Invalid source CANARY"))
        self.assertEqual(self.post(dict(url=URL)), (422, {"error": "unsupported", "reason": "invalid-input"}))

    def test_a_denial_with_an_unlisted_status_still_gets_a_reply(self):
        from media_inbox.auth import Denied
        for status, error in ((429, "denied"), (409, "denied"), (404, "denied"), (403, "forbidden")):
            with self.subTest(status=status):
                self.api.auth = Mock(authorize=Mock(side_effect=Denied(status)))
                self.assertEqual(self.api.handle(self.device, "GET", "/api/v1/jobs"), (status, {"error": error}))

    def test_a_pending_control_sent_again_is_accepted_once(self):
        ident = self.post(dict(url=URL))[1]["id"]
        self.queue.transition(ident, "resolving")
        self.queue.reject_source(ident, "object-missing")   # failed: retry, keep and cancel all apply
        route = f"/api/v1/jobs/{ident}/"
        self.assertEqual(self.api.handle(self.device, "POST", route + "cancel"),
                         (202, {"id": ident, "control": "cancel"}))
        stored = dict(self.queue.get(ident))
        self.assertEqual(self.api.handle(self.device, "POST", route + "cancel"),
                         (202, {"id": ident, "control": "cancel"}))
        self.assertEqual(dict(self.queue.get(ident)), stored)
        for other in ("cancel?keep=1", "retry"):
            self.assertEqual(self.api.handle(self.device, "POST", route + other),
                             (409, {"error": "invalid-state"}))
        self.assertEqual(self.queue.get(ident)["control"], "cancel")

    def test_owner_limits(self):
        rpc = Mock()
        rpc.call.return_value = "OK"
        self.api.limits = Limits(self.queue, rpc)
        settings = {"max_concurrent": 3, "max_download_mbps": 40}
        raw = json.dumps(settings).encode()
        for actor, status in ((self.device, 403), (self.owner, 200)):
            self.assertEqual(self.api.handle(actor, "PUT", "/api/v1/settings/limits",
                                             io.BytesIO(raw), len(raw))[0], status)
        self.assertEqual(self.get("status")["limits"], settings)
        rpc.call.assert_called_once_with("changeGlobalOption", {
            "max-concurrent-downloads": "3", "max-overall-download-limit": "5000000"})

    def test_status_reports_download_space_to_owner_and_devices(self):
        from media_inbox.storage import Storage
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "downloads-CANARY"
            root.mkdir()
            settings = SimpleNamespace(max_job_gib=1, downloads_max_gib=1, min_free_gib=1)
            self.api.storage = Storage(self.queue, settings, root)
            fs = SimpleNamespace(f_blocks=1000, f_bavail=250, f_frsize=4096)
            with patch("media_inbox.storage.os.fstatvfs", return_value=fs):
                for actor in (self.device, Request(cookie=self.owner.cookie)):
                    with self.subTest(actor=actor):
                        status, body = self.api.handle(actor, "GET", "/api/v1/status")
                        self.assertEqual(status, 200)
                        self.assertEqual(body["storage"], {"available_bytes": 250 * 4096,
                                                           "total_bytes": 1000 * 4096})
                        self.assertNotIn(tmp, json.dumps(body))
                self.assertEqual(self.api.handle(Request(), "GET", "/api/v1/status")[0], 401)
            # A root that cannot be read is null, and the rest of the status still comes.
            root.rmdir()
            body = self.get("status")
            self.assertIsNone(body["storage"])
            self.assertEqual(body["counts"], {})
            self.assertNotIn(tmp, json.dumps(body))
        self.api.storage = None
        self.assertIsNone(self.get("status")["storage"])

    def test_migration_drain_and_single_canary(self):
        def post(action, data=None, actor=self.owner):
            raw = b"" if data is None else json.dumps(data).encode()
            return self.api.handle(actor, "POST", "/api/v1/imports/" + action, io.BytesIO(raw), len(raw))

        def verify(jid):
            q = self.queue
            q.transition(jid, "resolving")
            q.reconcile(jid, q.prepare_dispatch(jid, 10), found=True)
            q.transition(jid, "verifying")

        q = self.queue
        first, second = [q.submit(s, submitter="owner") for s in ("first", "second")]
        verify(first)
        verify(second)
        q.transition(first, "organising")
        self.assertEqual(post("pause", actor=self.device)[0], 403)
        self.assertEqual(post("pause", {"migration": True})[0], 202)
        self.assertEqual(self.get("status")["imports"]["active"], first)
        self.assertEqual(post("canary", dict(url=URL))[0], 409)
        q.transition(first, "imported")
        self.assertEqual(post("pause")[0], 200)
        self.assertEqual(self.post(dict(url=URL), self.owner)[0], 409)
        self.assertEqual(post("canary", dict(url=URL), self.device)[0], 403)
        with ThreadPoolExecutor(2) as pool:
            results = sorted(pool.map(lambda i: post("canary", dict(url=URL + str(i))), range(2)))
        self.assertEqual([r[0] for r in results], [201, 409])
        canary = results[0][1]["id"]
        verify(canary)
        restarted = Queue(q.path)
        self.assertEqual(restarted.maintenance("migration")["canary"], canary)
        with self.assertRaises(Conflict):
            restarted.transition(second, "organising")
        restarted.transition(canary, "organising")
        restarted.transition(canary, "imported")
        self.assertEqual(post("canary", dict(url=URL))[0], 409)
        self.assertEqual(post("resume")[0], 200)
        restarted.transition(second, "organising")

    def test_rolling_limit_and_queue_capacity(self):
        def send(i, actor):
            return self.post(dict(source=dict(type="torbox", item=i, file=0)), actor)

        for i in range(60):
            self.assertEqual(send(i, self.device)[0], 201)
        self.assertEqual(send(60, self.device), (429, {"error": "rate-limit"}))
        for i in range(60, 99):
            self.assertEqual(send(i, self.owner)[0], 201)
        self.now += 3600
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda i: send(i, self.device), [99, 100]))
        self.assertIn((429, {"error": "queue-full"}), results)
        self.assertEqual(len(self.queue.pending()), 100)

    def test_t10_t21_wire_denials_and_persisted_state(self):
        from contextlib import redirect_stderr, redirect_stdout

        server = SimpleNamespace(jobs=self.api, trusted_peers=set())
        logs = io.StringIO()
        token = self.device.bearer
        bearer = f"Authorization: Bearer {token}\r\n"
        wrapper = "https://aiostreams.elfhosted.com/playback/" + "CANARY/" * 24 + "?name=Fixture"
        self.api.resolve = Mock(return_value=["1.1.1.1"])

        def send(headers, url, expected, route="jobs"):
            raw = json.dumps({"url": url}).encode()
            client, peer = socket.socketpair()
            with client, peer, redirect_stderr(logs), redirect_stdout(logs):
                client.sendall((f"POST /api/v1/{route} HTTP/1.1\r\nHost: inbox.invalid\r\n{headers}"
                                f"Content-Length: {len(raw)}\r\nContent-Type: application/json\r\n\r\n"
                                ).encode() + raw)
                client.shutdown(socket.SHUT_WR)
                JobHandler(peer, ("127.0.0.1", 1), server)
                response = client.recv(4096)
                self.assertEqual(int(response.split()[1]), expected)
                for needle in (b"CANARY", token.encode(), self.owner.cookie.encode()):
                    self.assertFalse(needle in response, "unexpected plaintext in response")

        with self.queue._connection() as db:
            send("", URL, 403)
            send(f"Origin: {ORIGIN}\r\n", URL, 401)
            send(f"Cookie: {COOKIE}={self.owner.cookie}\r\nOrigin: https://foreign.invalid\r\n", URL, 403)
            send(bearer, URL, 403, "imports/pause")
            send(bearer, wrapper, 422)
            self.api.resolve.assert_not_called()
            for forbidden in ("192.168.1.1", "100.64.0.1", "169.254.169.254", "::ffff:127.0.0.1"):
                self.api.resolve.return_value = ["1.1.1.1", forbidden]
                send(bearer, URL, 422)
            self.api.resolve.return_value = ["1.1.1.1"]
            self.assertFalse(self.queue.maintenance()["paused"])
            self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)
            # Explicit bearer credentials are portable; Origin protects ambient cookies.
            send(bearer + "Origin: https://foreign.invalid\r\n", URL, 201)
            self.auth.revoke(self.owner, "phone")
            send(bearer, URL + "2", 401)
            self.assertEqual(db.execute("SELECT count(*) FROM events").fetchone()[0], 1)
            path = Path(db.execute("PRAGMA database_list").fetchone()[2])
            for content in [logs.getvalue().encode(), *(p.read_bytes() for p in path.parent.glob(path.name + "*"))]:
                for needle in (b"CANARY", token.encode(), self.owner.cookie.encode()):
                    self.assertFalse(needle in content, "unexpected plaintext in state or logs")

    def test_forget_is_for_the_owner_and_frees_the_source_of_an_imported_job(self):
        ident = self.post(dict(url=URL))[1]["id"]
        route = f"/api/v1/jobs/{ident}/forget"
        device_session = Request(ORIGIN, cookie=self.auth.login(Request(ORIGIN), token=self.device.bearer)
                                 .split(";")[0].split("=", 1)[1])

        def forget(actor=self.owner, target=route, body=b""):
            return self.api.handle(actor, "POST", target, io.BytesIO(body), len(body))

        self.assertEqual(forget(), (409, {"error": "invalid-state"}))       # queued, not imported
        with self.queue._write() as db:
            db.execute("UPDATE jobs SET state='imported' WHERE id=?", (ident,))
        self.assertEqual(self.post(dict(url=URL)), (409, {"duplicate_of": ident}))
        # Refused as the other owner routes refuse: devices, a device's session, no Origin, nobody.
        for actor, status in ((self.device, 403), (device_session, 403), (Request(cookie=self.owner.cookie), 403),
                              (Request(ORIGIN), 401)):
            with self.subTest(status=status, actor=actor):
                self.assertEqual(forget(actor)[0], status)
        self.assertEqual(forget(body=b"{}")[0], 400)
        self.assertEqual(forget(target=route + "?now=1")[0], 400)
        self.assertEqual(forget(target="/api/v1/jobs/01JABCDEFGHJKMNPQRSTVWXYZ0/forget"),
                         (404, {"error": "not-found"}))
        self.assertEqual(self.queue.get(ident)["cleared"], 0)
        self.assertEqual([job["forgotten"] for job in self.get("jobs")["jobs"]], [False])
        before = dict(self.queue.get(ident))
        reply = (200, {"id": ident, "state": "imported", "forgotten": True})
        self.assertEqual(forget(), reply)
        self.assertEqual(forget(), reply)
        self.assertEqual(dict(self.queue.get(ident)), {**before, "cleared": 1})
        self.assertEqual(self.get("jobs/" + ident)["forgotten"], True)
        self.assertEqual(self.post(dict(url=URL))[0], 201)
        self.assertEqual([(job["state"], job["forgotten"]) for job in self.get("jobs")["jobs"]],
                         [("queued", False), ("imported", True)])

    def owned(self, route):
        status, body = self.api.handle(self.owner, "GET", "/api/v1/" + route)
        self.assertEqual(status, 200)
        return body

    def placed(self, job, *paths):
        """Library plan rows, as Imports.confirm writes them."""
        with self.queue._write() as db:
            for n, path in enumerate(paths):
                db.execute("INSERT INTO files(job_id,path_in_job,final_path,role,size,state) "
                           "VALUES(?,?,?,?,1,'planned')",
                           (job, f"part-{n}", path, "subtitle" if path.endswith(".srt") else "video"))

    def hint(self, job, value):
        """A stored title_hint, as a submission, the provider adapter or an older database leaves it."""
        with self.queue._write() as db:
            db.execute("UPDATE jobs SET title_hint=? WHERE id=?", (value, job))

    def test_titles_go_to_the_owner_session_alone(self):
        ident = self.post(dict(url=URL, title="Example Film"))[1]["id"]
        self.assertEqual(self.owned("jobs")["jobs"][0]["title"], "Example Film")
        self.assertEqual(self.owned("jobs/" + ident)["title"], "Example Film")
        device_session = Request(ORIGIN, cookie=self.auth.login(Request(ORIGIN), token=self.device.bearer)
                                 .split(";")[0].split("=", 1)[1])
        for actor in (self.device, device_session):
            for route in ("jobs", "jobs?state=queued", "jobs/" + ident):
                with self.subTest(actor=actor, route=route):
                    status, body = self.api.handle(actor, "GET", "/api/v1/" + route)
                    self.assertEqual(status, 200)
                    self.assertNotIn("title", body["jobs"][0] if "jobs" in body else body)
                    self.assertNotIn("Example", json.dumps(body))

    def test_a_title_comes_from_the_library_name_then_the_stored_hint(self):
        jobs = [self.queue.submit(f"fixture-{n}", submitter="phone") for n in range(6)]
        self.placed(jobs[0], "Example Film (2001)/Example Film (2001).mkv",
                    "Example Film (2001)/Example Film (2001).en.srt")
        self.hint(jobs[0], "Typed Title")
        self.placed(jobs[1], "Example Show/Season 01/Example Show S01E02.mkv")
        self.placed(jobs[2], "Example Show/Season 01/Example Show S01E03.mkv",
                    "Example Show/Season 01/Example Show S01E04.mkv")
        self.hint(jobs[3], "Typed Title")
        self.hint(jobs[4], "Example.Show.S01E05.1080p.WEB-DL[group]")  # a provider's file label
        expected = ["Example Film (2001)", "Example Show S01E02", "Example Show", "Typed Title",
                    "Example.Show.S01E05.1080p.WEB-DL(group)", None]
        listed = {job["id"]: job["title"] for job in self.owned("jobs")["jobs"]}
        self.assertEqual([listed[job] for job in jobs], expected)
        self.assertEqual([self.owned("jobs/" + job)["title"] for job in jobs], expected)

    def test_hostile_stored_titles_come_out_normalised_and_capped(self):
        values = {
            "Film\x1b[31m\x00\x7fred": "Film (31m red",
            "‮elif‬ ⁦Show⁩": "elif Show",
            "../../etc/passwd": "etc passwd",
            "a\\b/c": "a b c",
            "https://example.org/a.mkv?token=x": "https - example.org a.mkv token x",
            "<b>bold</b>": "(b)bold( b)",
            "word " * 60: ("word " * 24).strip(),
            "​﻿": None,
            "::// ..": None,
        }
        jobs = {}
        for n, value in enumerate(values):
            jobs[value] = self.queue.submit(f"fixture-{n}", submitter="phone")
            self.hint(jobs[value], value)
        listed = {job["id"]: job["title"] for job in self.owned("jobs?limit=100")["jobs"]}
        for value, expected in values.items():
            with self.subTest(value=value):
                title = listed[jobs[value]]
                self.assertEqual(title, expected)
                self.assertEqual(self.owned("jobs/" + jobs[value])["title"], expected)
                if title is not None:
                    self.assertLessEqual(len(title), 120)
                    self.assertTrue(title.isprintable())
                    for forbidden in ("/", "\\", ":", "<", ">", "‮", "⁦"):
                        self.assertNotIn(forbidden, title)
        self.assertEqual(len("word " * 60), 300)

    def test_a_job_without_a_title_shows_nothing_of_its_link(self):
        direct = self.post(dict(url=URL))[1]["id"]
        provider = self.post(dict(url="torbox:42/7"))[1]["id"]
        for job in (direct, provider):
            with self.subTest(job=job):
                shown = self.owned("jobs/" + job)
                self.assertIsNone(shown["title"])
                self.assertNotIn("CANARY", json.dumps(shown))
                self.assertNotIn("example.org", json.dumps(shown))
                self.assertNotIn("42", json.dumps({**shown, "id": "", "created_at": 0, "updated_at": 0}))
        self.assertEqual([job["title"] for job in self.owned("jobs")["jobs"]], [None, None])

    def test_the_job_list_reads_titles_with_one_query_for_the_page(self):
        statements = []
        real = self.queue._connection

        @contextlib.contextmanager
        def traced():
            with real() as db:
                db.set_trace_callback(lambda sql: statements.append(sql) if "SELECT" in sql else None)
                yield db

        def count(limit):
            statements.clear()
            with patch.object(self.queue, "_connection", traced):
                jobs = self.owned(f"jobs?limit={limit}")["jobs"]
            self.assertEqual(len(jobs), limit)
            return len(statements)

        for n in range(30):
            job = self.queue.submit(f"fixture-{n}", submitter="phone")
            self.placed(job, f"Example {n}/Example {n}.mkv")
        self.assertEqual(count(1), count(30))
        self.assertEqual(count(30), 3)    # the session, the page of jobs and their library names

    def test_browser_account_lifecycle_and_restricted_setup(self):
        server = SimpleNamespace(jobs=self.api, trusted_peers=set())

        def send(method, path, status, data=None, cookie=None, origin=ORIGIN, bearer=None):
            mime = "application/json"
            if isinstance(data, bytes):
                mime, body = "application/x-www-form-urlencoded", data
            else:
                body = json.dumps(data).encode() if data else b""
            headers = f"Origin: {origin}\r\n" if origin and method != "GET" else ""
            if cookie:
                headers += f"Cookie: {cookie}\r\n"
            if bearer:
                headers += f"Authorization: Bearer {bearer}\r\n"
            client, peer = socket.socketpair()
            with client, peer:
                client.sendall((f"{method} {path} HTTP/1.1\r\nHost: inbox.invalid\r\n{headers}"
                                f"Content-Length: {len(body)}\r\nContent-Type: {mime}\r\n\r\n"
                                ).encode() + body)
                client.shutdown(socket.SHUT_WR)
                JobHandler(peer, ("127.0.0.1", 1), server)
                peer.shutdown(socket.SHUT_WR)
                response = client.makefile("rb").read()
            head, raw = response.split(b"\r\n\r\n", 1)
            self.assertEqual(int(head.split()[1]), status)
            self.assertIn(b"Cache-Control: no-store", head)
            self.assertIn(b"frame-ancestors 'none'", head)
            if status == 204:
                self.assertEqual(raw, b"")
            return head, raw

        for path in ("/", "/inbox.js", "/stream.js", "/inbox.css", "/manifest.webmanifest", "/icon.svg"):
            self.assertTrue(send("GET", path, 200)[1])
        form = b"url=https%3A%2F%2Ffiles.example.org%2Fmovie.mp4%3Fx%3DCANARY%26y%3D2"
        head, page = send("POST", "/share", 200, form, origin=None)
        self.assertIn(b"CANARY&amp;y=2", page)
        self.assertNotIn(b"Set-Cookie", head)
        self.assertFalse(self.queue.pending())
        send("POST", "/share", 400, b"url=https://files.example.org/playback/CANARY")
        payload = {"url": "https://files.example.org/movie.mp4?x=CANARY&y=2"}
        session = COOKIE + "=" + self.owner.cookie
        send("POST", "/api/v1/jobs", 403, payload, session, "https://external.invalid")
        send("POST", "/api/v1/jobs", 201, payload, session)
        send("POST", "/api/v1/jobs", 409, payload, session)
        self.assertEqual(len(list(self.queue.pending())), 1)
        send("GET", "/auth.py", 404)
        password = {"password": secrets.token_urlsafe()}
        send("POST", "/api/v1/setup", 403, password)
        server.setup_peers = {"127.0.0.1"}
        send("POST", "/api/v1/setup", 409, password)
        owner = COOKIE + "=" + self.owner.cookie
        _, raw = send("POST", "/api/v1/devices", 201, {"name":"tablet"}, owner)
        device = json.loads(raw)
        shortcut = {"url":"https://files.example.org/second.mp4", "category":"auto"}
        for expected in (201, 409):
            send("POST", "/api/v1/jobs", expected, shortcut, origin=None, bearer=device["token"])
        self.assertEqual(len(list(self.queue.pending())), 2)
        head, raw = send("POST", "/api/v1/login", 200, device)
        self.assertIn(b"Secure; HttpOnly; SameSite=Strict", head)
        self.assertNotIn(device["token"].encode(), raw)
        cookie = head.split(b"Set-Cookie: ")[1].split(b";")[0].decode()
        self.assertIn(b"tablet", send("GET", "/api/v1/session", 200, cookie=cookie)[1])
        self.assertNotIn(b"catalogue", send("GET", "/api/v1/session", 200, cookie=owner)[1])
        self.api.torbox = Mock()
        self.api.torbox.catalogue.return_value = {"files": [], "limited": False}
        self.assertNotIn(b"catalogue", send("GET", "/api/v1/session", 200, cookie=cookie)[1])
        self.assertTrue(json.loads(send("GET", "/api/v1/session", 200, cookie=owner)[1])["catalogue"])
        send("POST", "/api/v1/torbox/catalogue", 403, cookie=cookie)
        send("POST", "/api/v1/torbox/catalogue", 403, cookie=owner, origin="https://other.invalid")
        send("POST", "/api/v1/torbox/catalogue", 200, cookie=owner)
        self.api.torbox.catalogue.assert_called_once_with()
        self.assertTrue(json.loads(send("GET", "/api/v1/session", 200, cookie=cookie)[1])["match"])
        send("POST", "/api/v1/torbox/matches", 403, cookie=cookie, origin="https://other.invalid")
        send("POST", "/api/v1/torbox/matches", 200, cookie=cookie)
        send("GET", "/api/v1/devices", 403, cookie=cookie)
        self.assertNotIn(device["token"].encode(), send("GET", "/api/v1/devices", 200, cookie=owner)[1])
        send("POST", "/api/v1/devices/tablet/rotate", 200, cookie=owner)
        self.assertIn(b"Max-Age=0", send("GET", "/api/v1/session", 401, cookie=cookie)[0])
        send("DELETE", "/api/v1/devices/tablet", 403, cookie=owner, origin="https://other.invalid")
        send("DELETE", "/api/v1/devices/tablet", 204, cookie=owner)
        send("POST", "/api/v1/logout", 204, cookie=owner)
        send("GET", "/api/v1/session", 401, cookie=owner)

    def test_http_framing_and_proxy_trust(self):
        server = SimpleNamespace(jobs=self.api, trusted_peers=set())
        raw = json.dumps({"url": URL}).encode()
        for extra, expected in (("Content-Length: 1\r\n", 400),
                                ("Transfer-Encoding: chunked\r\n", 400),
                                ("X-Forwarded-For: 127.0.0.1\r\n", 403),
                                ("", 201)):
            client, peer = socket.socketpair()
            with client, peer:
                client.sendall(("POST /api/v1/jobs HTTP/1.1\r\nHost: inbox.invalid\r\n"
                                f"Authorization: Bearer {self.device.bearer}\r\n"
                                f"Content-Length: {len(raw)}\r\nContent-Type: application/json\r\n"
                                f"{extra}\r\n").encode() + raw)
                client.shutdown(socket.SHUT_WR)
                JobHandler(peer, ("127.0.0.1", 1), server)
                reply = client.recv(4096)
                self.assertEqual(int(reply.split()[1]), expected)
                self.assertIn(b"Cache-Control: no-store", reply)
                self.assertNotIn(b"CANARY", reply)
