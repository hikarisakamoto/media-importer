import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

from media_inbox.aria2 import Driver, Transfer
from media_inbox.db import Conflict, Queue
from media_inbox.security import Destination, Vetted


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
        with self.assertRaises(Conflict):
            self.driver.poll()
        self.rpc.call.assert_called_once_with("forcePause", "orphan")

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
