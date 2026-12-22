import io
import json
import secrets
import socketserver
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing, redirect_stderr
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

from media_inbox.aria2 import HELD_REPEAT, ORPHANS, Driver, NotReady, Transfer
from media_inbox.db import Conflict, Queue
from media_inbox.health import Health
from media_inbox.rpc import Rpc, RpcError
from media_inbox.security import Destination, Vetted

SECRET = secrets.token_hex(32)


class Recovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.queue = Queue(self.root / "state")
        self.jid = self.queue.submit("synthetic", submitter="test")
        self.queue.transition(self.jid, "resolving")
        self.rpc = Mock()
        self.rows = self.rpc.snapshot.return_value = {}
        self.now = 0
        self.storage = Mock(maximum=120 << 30)
        self.driver = Driver(self.queue, self.rpc, gate=lambda *_: True, storage=self.storage,
                             incoming=self.root, clock=lambda: self.now)
        self.transfer = Transfer(Vetted(Destination("https", "example.org", 443, "/secret"), ()),
                                 "movie.mkv", 10, '"v1"', True)
        self.path = self.root / self.jid / self.transfer.name
        self.path.parent.mkdir()
        self.control = self.path.with_suffix(".mkv.aria2")
        self.rpc.call.side_effect = self.add

    def add(self, method, urls, options):
        self.assertEqual(method, "addUri")
        self.assertEqual(options["expected-size"], "10")
        self.assertNotIn("header", options)
        gid = options["gid"]
        self.assertEqual(self.queue.get(self.jid)["dispatch_key"], gid)
        self.rows[gid] = dict(dir=options["dir"], status="active", completedLength="2", totalLength="10")
        return gid

    def test_lease_loss_stops_writer_and_blocks_resume(self):
        gid = self.driver.dispatch(self.jid, self.transfer)
        self.rpc.call.side_effect = None
        self.driver.gate = lambda *_: False
        self.driver.poll()
        self.rpc.call.assert_called_with("forcePause", gid)
        self.rows[gid]["status"] = "paused"
        self.now += 5
        self.driver.poll()
        self.rpc.call.reset_mock()
        self.driver.control(self.jid, "resume")
        self.assertEqual(self.queue.get(self.jid)["control"], "resume")
        self.rpc.call.assert_not_called()
        self.driver.gate = lambda *_: True
        self.now += 5
        self.driver.poll()
        self.rpc.call.assert_called_once_with("forceRemove", gid)

    def test_lost_reply_and_cadence(self):
        def drop(*args):
            self.add(*args)
            raise TimeoutError
        self.rpc.call.side_effect = drop
        with self.assertRaises(TimeoutError):
            self.driver.dispatch(self.jid, self.transfer)
        self.driver.poll()
        self.assertEqual(self.queue.get(self.jid)["state"], "downloading")
        self.driver.poll()
        self.assertEqual(self.rpc.snapshot.call_count, 2)
        self.now += 5
        self.path.write_bytes(b"x" * 10)
        next(iter(self.rows.values())).update(status="complete", completedLength="10")
        self.driver.poll()
        self.assertEqual(self.queue.get(self.jid)["state"], "verifying")
        self.rpc.call.assert_called_once()

    def partial(self):
        self.driver.dispatch(self.jid, self.transfer)
        self.path.write_bytes(b"x" * 10)
        self.rows.clear()
        self.driver.poll()
        self.assertEqual(self.queue.get(self.jid)["state"], "link-expired")
        self.queue.transition(self.jid, "resolving")

    def test_preallocation_alone_is_not_success(self):
        self.partial()
        self.driver.dispatch(self.jid, self.transfer)
        self.assertEqual(self.queue.get(self.jid)["state"], "review")
        self.rpc.call.assert_called_once()

    def test_changed_object(self):
        self.partial()
        self.control.write_bytes(b"partial")
        self.driver.dispatch(self.jid, replace(self.transfer, validator='"v2"'))
        self.assertEqual(self.queue.get(self.jid)["state"], "review")
        self.rpc.call.assert_called_once()

    def test_ignored_range(self):
        self.partial()
        self.control.write_bytes(b"partial")
        self.driver.dispatch(self.jid, replace(self.transfer, range_verified=False))
        self.assertEqual(self.queue.get(self.jid)["state"], "review")
        self.rpc.call.assert_called_once()

    def test_gates_and_orphans(self):
        self.driver.gate = lambda *_: False
        with self.assertRaises(Conflict):
            self.driver.dispatch(self.jid, self.transfer)
        self.rpc.call.assert_not_called()
        self.rpc.call.side_effect = None
        self.rows["orphan"] = dict(dir="/downloads/other", status="active")
        with redirect_stderr(io.StringIO()):
            self.driver.poll()  # recorded, not raised: dispatch reads the record
        self.rpc.call.assert_called_once_with("forcePause", "orphan")
        self.driver.gate = lambda *_: True
        self.assertIs(self.driver.gate(self.jid, 0), False)  # held like a closed gate,
        with self.assertRaises(NotReady):                     # not refused as a conflict of this job
            self.driver.dispatch(self.jid, self.transfer)
        self.rpc.call.assert_called_once_with("forcePause", "orphan")

    def test_every_option_sent_is_a_string_and_the_size_is_the_byte_count(self):
        # A JSON number for expected-size is accepted by the engine and leaves its guard off.
        for size, tag in ((10, '"v1"'), (1, None), (2**63 - 1, None)):
            with self.subTest(size=size):
                self.setUp()
                self.storage.maximum = 2**63
                transfer = replace(self.transfer, size=size, etag=tag)
                sent = []
                self.rpc.call.side_effect = lambda method, urls, options: sent.append(options) or options["gid"]
                self.driver.dispatch(self.jid, transfer)
                (options,) = sent
                self.assertEqual({key: type(value) for key, value in options.items()},
                                 dict.fromkeys(options, str))
                self.assertEqual(options["expected-size"], str(size))
                self.assertRegex(options["expected-size"], r"\A[1-9][0-9]*\Z")
                self.assertEqual(options.get("expected-etag"), tag)
                self.assertEqual(options["pause"], "true")  # started only after the engine shows the guard
                self.rpc.start_guarded.assert_called_once_with(options["gid"], options)

    def test_a_stored_control_is_answered_even_when_the_poll_fails(self):
        gid = self.driver.dispatch(self.jid, self.transfer)
        self.rpc.call.side_effect = None
        for fault in (RpcError(), Conflict("Transfer directory mismatch"), OSError(5, "synthetic"),
                      sqlite3.OperationalError("synthetic")):
            with self.subTest(fault=type(fault).__name__):
                with closing(sqlite3.connect(self.queue.path, autocommit=True)) as db:
                    db.execute("UPDATE jobs SET control=NULL WHERE id=?", (self.jid,))
                self.driver.next_poll = 99
                self.rpc.snapshot.side_effect = fault
                self.assertIsNone(self.driver.control(self.jid, "pause"))
                self.assertEqual(self.queue.get(self.jid)["control"], "pause")
                self.assertEqual(self.driver.next_poll, 0)  # the next poll applies it
        self.rpc.snapshot.side_effect = None
        self.driver.poll()
        self.rpc.call.assert_called_with("forcePause", gid)
        self.rows[gid]["status"] = "paused"
        self.now += 5
        self.driver.poll()
        self.assertEqual(self.queue.get(self.jid)["state"], "paused")

    def test_paused_engine_after_restart(self):
        gid = self.driver.dispatch(self.jid, self.transfer)
        self.rows[gid].update(status="paused")
        self.driver.poll()
        self.assertEqual(self.queue.get(self.jid)["state"], "paused")
        self.rpc.call.side_effect = None
        self.queue.request_control(self.jid, "resume")
        self.now += 5
        self.driver.poll()
        self.rpc.call.assert_called_with("forceRemove", gid)
        self.assertEqual(self.queue.get(self.jid)["state"], "paused")
        self.rows[gid].update(status="removed")
        self.now += 5
        self.driver.poll()
        self.assertEqual(self.queue.get(self.jid)["state"], "link-expired")
        self.assertEqual(self.rpc.call.call_count, 2)

    def test_controls_bypass_cadence_and_wait_for_writer(self):
        gid = self.driver.dispatch(self.jid, self.transfer)
        self.path.write_bytes(b"partial")
        self.control.write_bytes(b"control")
        self.rpc.call.side_effect = None
        self.driver.poll()
        self.driver.control(self.jid, "pause")
        self.rpc.call.assert_called_with("forcePause", gid)
        self.rows[gid]["status"] = "paused"
        self.now += 5
        self.driver.poll()
        self.driver.control(self.jid, "keep")
        self.rpc.call.assert_called_with("forceRemove", gid)
        self.assertEqual(self.queue.get(self.jid)["control"], "keep")
        self.rows.clear()
        Driver(self.queue, self.rpc, gate=lambda *_: True, storage=self.storage, incoming=self.root).poll()
        self.assertEqual(self.queue.get(self.jid)["state"], "review")
        self.assertEqual(self.path.read_bytes(), b"partial")
        self.assertEqual(self.control.read_bytes(), b"control")
        self.driver.control(self.jid, "cancel")
        self.assertFalse(self.path.exists())
        self.assertFalse(self.control.exists())
        self.assertEqual(self.queue.get(self.jid)["state"], "cancelled")

    def test_cancel_stops_before_removal(self):
        gid = self.driver.dispatch(self.jid, self.transfer)
        self.path.write_bytes(b"partial")
        self.rpc.call.side_effect = None
        self.driver.control(self.jid, "cancel")
        self.rpc.call.assert_called_with("forceRemove", gid)
        self.assertTrue(self.path.exists())
        self.rows[gid]["status"] = "removed"
        self.driver.poll()
        self.assertFalse(self.path.exists())


class FakeAria2(socketserver.ThreadingTCPServer):
    """A small JSON-RPC aria2 on 127.0.0.1 for the real `Rpc` client.

    It keeps downloads in memory and answers the methods the inbox uses. `patched` says whether it
    has the reservation options: without them it accepts `expected-size` and `expected-etag` in
    `addUri` and drops them, as a stock aria2 does. `add` sets how it answers `addUri`: "ok",
    "refuse" (an error object) or "silent" (the connection closes, nothing is added). `honest`
    False keeps the global option but drops it from each download. `lose_unpause` closes the
    connection on `unpause` without unpausing.
    """

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.patched, self.add, self.honest, self.lose_unpause = True, "ok", True, False
        self.downloads, self.calls, self.lock = {}, [], threading.Lock()
        threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def close(self):
        self.shutdown()
        self.server_close()

    def methods(self):
        return [call for call in self.calls if call != "system.multicall"]

    def row(self, gid, item):
        return {"gid": gid, "status": item["status"], "completedLength": "0",
                "totalLength": item["options"].get("expected-size", "0"), "dir": item["options"]["dir"]}

    def answer(self, method, params):
        """The result, or None for no answer at all; raises LookupError for an error object."""
        self.calls.append(method.removeprefix("aria2."))
        if method == "system.multicall":
            lists = {"aria2.tellActive": {"active"}, "aria2.tellWaiting": {"waiting", "paused"},
                     "aria2.tellStopped": {"complete", "error", "removed"}}
            return [[[self.row(gid, item) for gid, item in self.downloads.items()
                      if item["status"] in lists[call["methodName"]]]] for call in params[0]]
        token, *args = params
        if token != f"token:{SECRET}":
            raise LookupError
        name = method.removeprefix("aria2.")
        if name == "getVersion":
            return {"version": "1.37.0", "enabledFeatures": []}
        if name == "getGlobalOption":
            return {"split": "4", **({"expected-size": "0"} if self.patched else {})}
        if name == "addUri":
            if self.add == "refuse":
                raise LookupError
            if self.add == "silent":
                return None
            _, options = args
            kept = {key: value for key, value in options.items() if type(value) is str}
            if not (self.patched and self.honest):
                kept = {key: value for key, value in kept.items() if key not in ("expected-size", "expected-etag")}
            self.downloads[options["gid"]] = {"options": kept,
                                              "status": "paused" if options.get("pause") == "true" else "active"}
            return options["gid"]
        gid = args[0]
        item = self.downloads.get(gid)
        if item is None:
            raise LookupError
        if name == "getOption":
            return dict(item["options"])
        if name == "unpause" and item["status"] == "paused":
            if self.lose_unpause:
                return None
            item["status"] = "active"
            return gid
        if name == "forcePause" and item["status"] in {"active", "waiting"}:
            item["status"] = "paused"
            return gid
        if name == "forceRemove" and item["status"] in {"active", "waiting", "paused"}:
            if item["status"] == "active":
                item["status"] = "removed"
            else:
                del self.downloads[gid]  # aria2 drops a waiting download and keeps no result
            return gid
        if name == "removeDownloadResult" and item["status"] in {"complete", "error", "removed"}:
            del self.downloads[gid]
            return "OK"
        raise LookupError


class _Handler(socketserver.StreamRequestHandler):
    def handle(self):
        head = b""
        while not head.endswith(b"\r\n\r\n"):
            line = self.rfile.readline()
            if not line:
                return
            head += line
        length = int(next(line.split(b":")[1] for line in head.split(b"\r\n")
                          if line.lower().startswith(b"content-length:")))
        request = json.loads(self.rfile.read(length))
        with self.server.lock:
            try:
                result = self.server.answer(request["method"], request["params"])
            except LookupError:
                reply, status = {"error": {"code": 1, "message": "synthetic refusal"}}, "400 Bad Request"
            else:
                if result is None:
                    return  # no answer: the connection closes
                reply, status = {"result": result}, "200 OK"
        body = json.dumps({"jsonrpc": "2.0", "id": request["id"], **reply}).encode()
        self.wfile.write(f"HTTP/1.1 {status}\r\nContent-Type: application/json-rpc\r\n"
                         f"Content-Length: {len(body)}\r\n\r\n".encode() + body)


class EngineTests(unittest.TestCase):
    """The driver, the health check and the real RPC client against `FakeAria2`."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.engine = FakeAria2()
        self.addCleanup(self.engine.close)
        self.now = 1000.0
        self.queue = Queue(self.root / "inbox.sqlite", clock=lambda: self.now, jitter=lambda: 0)
        self.rpc = Rpc(SECRET, "127.0.0.1", self.engine.server_address[1], clock=lambda: self.now)
        self.storage = Mock(maximum=120 << 30)
        self.storage.healthy.return_value = True
        self.driver = Driver(self.queue, self.rpc, gate=lambda *_: True, storage=self.storage,
                             incoming=self.root / "incoming", clock=lambda: self.now)
        self.health = Health(self.queue, self.rpc, self.storage, egress=lambda: True, library=lambda: True,
                             state=self.root / "state", clock=lambda: self.now)
        self.transfer = Transfer(Vetted(Destination("https", "files.example.org", 443, "/a.mkv"), ()),
                                 "media.mkv", 1048576, '"v1"', True, etag='"v1"')
        self.log = io.StringIO()
        stderr = redirect_stderr(self.log)
        stderr.__enter__()
        self.addCleanup(stderr.__exit__, None, None, None)

    def job(self):
        jid = self.queue.submit(secrets.token_hex(8), submitter="test")
        self.queue.transition(jid, "resolving")
        return jid

    def lines(self):
        return self.log.getvalue().splitlines()

    def test_unguarded_engine_gets_no_download_and_says_why(self):
        self.engine.patched = False
        jid = self.job()
        for _ in range(3):  # three passes of the worker: the fetchers ask the gate first
            self.assertIs(self.driver.gate(jid, 0), False)
            with self.assertRaises(NotReady):  # an RpcError: the pass ends, the job is not refused
                self.driver.dispatch(jid, self.transfer)
            self.now += 5
        self.assertNotIn("addUri", self.engine.calls)
        self.assertEqual(self.engine.methods(), ["getGlobalOption"] * 6)  # a negative answer is not reused
        job = self.queue.get(jid)
        self.assertEqual((job["state"], job["dispatch_key"], job["attempts"]), ("resolving", None, 0))
        self.assertIn(jid, [row["id"] for row in self.queue.pending()])
        self.assertIs(self.health.check()["aria2"], False)
        self.assertEqual(self.lines(), ["media-inbox: dispatch held (engine-unguarded)"])
        self.now += HELD_REPEAT
        with self.assertRaises(NotReady):
            self.driver.dispatch(jid, self.transfer)
        self.assertEqual(self.lines(), ["media-inbox: dispatch held (engine-unguarded)"] * 2)
        self.assertNotIn("files.example.org", self.log.getvalue())

        self.engine.patched = True  # the right image: nothing else changes
        self.assertIs(self.driver.gate(jid, 0), True)
        self.assertIsNotNone(self.driver.dispatch(jid, self.transfer))
        self.assertEqual(self.queue.get(jid)["state"], "downloading")
        self.assertIs(self.health.check()["aria2"], True)
        self.assertEqual(len(self.lines()), 2)

    def test_guarded_engine_dispatches_as_before(self):
        first, second = self.job(), self.job()
        gid = self.driver.dispatch(first, self.transfer)
        self.assertEqual(self.engine.methods(), ["getGlobalOption", "addUri", "getOption", "unpause"])
        self.assertEqual(self.engine.downloads[gid]["status"], "active")
        self.assertEqual(self.engine.downloads[gid]["options"]["expected-size"], "1048576")
        self.assertEqual(self.engine.downloads[gid]["options"]["expected-etag"], '"v1"')
        self.assertEqual(self.queue.get(first)["state"], "downloading")
        self.now += 30
        self.driver.dispatch(second, self.transfer)
        self.assertEqual(self.engine.methods().count("getGlobalOption"), 1)  # a recent proof is reused
        self.assertIs(self.health.check()["aria2"], True)
        self.assertEqual(self.lines(), [])

    def test_download_without_its_reservation_never_runs(self):
        self.engine.honest = False  # lists the option globally, drops it from the download
        jid = self.job()
        self.assertIsNone(self.driver.dispatch(jid, self.transfer))
        self.assertEqual(self.engine.methods(), ["getGlobalOption", "addUri", "getOption", "forceRemove",
                                                 "removeDownloadResult"])
        self.assertEqual(self.engine.downloads, {})
        job = self.queue.get(jid)
        self.assertEqual((job["state"], job["attempts"], job["dispatch_status"], job["reserved_bytes"]),
                         ("queued", 1, "absent", 0))
        self.assertEqual(self.lines(), ["media-inbox: dispatch failed (download-unguarded)"])
        self.engine.calls.clear()
        self.now = job["next_attempt_at"]
        self.queue.transition(jid, "resolving")
        self.assertIsNone(self.driver.dispatch(jid, self.transfer))
        self.assertEqual(self.engine.methods()[0], "getGlobalOption")  # the failed proof was not reused

    def test_refused_dispatch_fails_after_the_usual_attempts(self):
        self.engine.add = "refuse"
        jid = self.job()
        passes = 0
        while self.queue.get(jid)["state"] != "failed" and passes < 20:
            job = self.queue.get(jid)
            if job["state"] == "queued":
                self.now = job["next_attempt_at"]
                self.queue.transition(jid, "resolving")
            self.assertIsNone(self.driver.dispatch(jid, self.transfer))
            passes += 1
        job = self.queue.get(jid)
        self.assertEqual((job["state"], job["last_error_code"], job["attempts"], passes),
                         ("failed", "retry-exhausted", 8, 8))
        self.assertEqual(self.lines(), ["media-inbox: dispatch failed (engine-refused)"] * 8)
        self.assertEqual(self.engine.downloads, {})

    def test_silent_engine_keeps_retrying_without_counting(self):
        self.engine.add = "silent"
        jid = self.job()
        for _ in range(3):
            with self.assertRaises(RpcError):
                self.driver.dispatch(jid, self.transfer)
            self.assertEqual(self.queue.get(jid)["dispatch_status"], "unknown")
            self.driver.poll()  # the intent is looked up before anything else is sent
            job = self.queue.get(jid)
            self.assertEqual((job["state"], job["dispatch_status"], job["attempts"]), ("resolving", "absent", 0))
            self.now += 5
        self.assertEqual(self.lines(), [])

    def test_a_lost_start_is_proven_and_started_by_the_poll(self):
        self.engine.lose_unpause = True
        jid = self.job()
        with self.assertRaises(RpcError):
            self.driver.dispatch(jid, self.transfer)
        (gid,) = self.engine.downloads
        self.assertEqual(self.engine.downloads[gid]["status"], "paused")
        self.engine.lose_unpause = False
        self.driver.poll()
        self.assertEqual(self.engine.downloads[gid]["status"], "active")
        self.assertEqual(self.queue.get(jid)["state"], "downloading")

    def test_a_lost_start_without_its_reservation_is_removed_by_the_poll(self):
        self.engine.lose_unpause = True
        jid = self.job()
        with self.assertRaises(RpcError):
            self.driver.dispatch(jid, self.transfer)
        (gid,) = self.engine.downloads
        del self.engine.downloads[gid]["options"]["expected-size"]  # what a poll must not start
        self.engine.lose_unpause = False
        self.driver.poll()
        self.assertEqual(self.engine.downloads, {})
        self.assertEqual(self.engine.methods().count("unpause"), 1)  # the lost one only
        job = self.queue.get(jid)
        self.assertEqual((job["state"], job["attempts"]), ("queued", 1))
        self.assertEqual(self.lines(), ["media-inbox: dispatch failed (download-unguarded)"])

    def test_unowned_transfer_is_recorded_shown_and_blocks_dispatch(self):
        self.engine.downloads["00000000000000aa"] = {"status": "active",
                                                     "options": {"dir": "/downloads/other", "expected-size": "5"}}
        jid = self.job()
        self.driver.poll()
        self.assertEqual(self.engine.downloads["00000000000000aa"]["status"], "paused")
        self.assertEqual(self.driver.orphans, 1)
        self.assertIs(self.health.check()["aria2"], False)
        self.assertIs(self.driver.gate(jid, 0), False)
        with self.assertRaises(NotReady):
            self.driver.dispatch(jid, self.transfer)
        self.assertNotIn("addUri", self.engine.calls)
        self.now += 5
        self.driver.poll()
        self.assertEqual(self.lines(), ["media-inbox: unowned transfers=1 (engine-orphans)"])

        del self.engine.downloads["00000000000000aa"]  # the owner removed it
        self.now += 5
        self.driver.poll()
        self.assertEqual(self.driver.orphans, 0)
        self.assertIs(self.health.check()["aria2"], True)
        self.assertIs(self.driver.gate(jid, 0), True)
        self.assertIsNotNone(self.driver.dispatch(jid, self.transfer))
        self.assertEqual(self.lines(), ["media-inbox: unowned transfers=1 (engine-orphans)",
                                        "media-inbox: unowned transfers=0 (engine-orphans)"])

    def test_a_new_process_replaces_the_recorded_count(self):
        with self.queue._write() as db:
            db.execute("INSERT INTO settings(key, value) VALUES(?, '3')", (ORPHANS,))
        self.assertIs(self.health.check()["aria2"], False)
        self.driver.poll()
        self.assertIs(self.health.check()["aria2"], True)
        self.assertEqual(self.lines(), [])

