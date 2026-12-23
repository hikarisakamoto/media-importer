import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from media_inbox.aria2 import Driver, Transfer
from media_inbox.db import Conflict, Queue
from media_inbox.library import Library
from media_inbox.security import Destination, Vetted
from media_inbox.settings import Settings
from media_inbox.storage import GIB, Storage

REQUIRED = {"LIBRARY_ID": "37d35b16-9752-4c72-8503-84d0e06b445a", "PUBLIC_ORIGIN": "https://media.example.test"}
GIVEN = REQUIRED | {"MEDIA_MIN_FREE_GIB": "5", "MEDIA_DOWNLOADS_MAX_GIB": "400", "MAX_JOB_GIB": "300"}


class ConfiguredLimits(unittest.TestCase):
    """The disk limits are used exactly as configured, below and above their defaults."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for area in ("incoming", "review", "quarantine", "library"):
            (self.root / area).mkdir()
        self.queue = Queue(self.root / "state")

    def build(self, env):
        settings = Settings.from_env(env)
        storage = Storage(self.queue, settings, self.root)
        return settings, storage, Library(self.queue, settings, self.root / "library", self.root)

    def test_settings_are_reported_exactly(self):
        _, storage, library = self.build(GIVEN)
        self.assertEqual((storage.floor, storage.cap, storage.maximum, library.floor),
                         (5 * GIB, 400 * GIB, 300 * GIB, 5 * GIB))

    def test_defaults(self):
        _, storage, library = self.build(REQUIRED)
        self.assertEqual((storage.floor, storage.cap, storage.maximum, library.floor),
                         (200 * GIB, 150 * GIB, 120 * GIB, 200 * GIB))

    def test_staging_admits_by_the_configured_limits(self):
        _, storage, _ = self.build(GIVEN)
        jid = self.queue.submit("large", submitter="fixture")
        self.queue.transition(jid, "resolving")
        fs = SimpleNamespace(f_bavail=305 * GIB, f_frsize=1, f_flag=0)
        with patch("media_inbox.storage.os.statvfs", return_value=fs), self.queue._connection() as db:
            self.assertTrue(storage.admit(db, jid, "film", 300 * GIB))
            self.assertFalse(storage.admit(db, jid, "film", 300 * GIB + 1))
            fs.f_bavail -= 1
            self.assertFalse(storage.admit(db, jid, "film", 300 * GIB))

    def test_library_gate_opens_at_the_configured_floor(self):
        settings, _, library = self.build(GIVEN)
        (self.root / "library" / ".media-library").write_text(f"library_id={settings.library_id}\n")
        fs = SimpleNamespace(f_bavail=5 * GIB, f_frsize=1, f_flag=0)
        with patch("media_inbox.library.os.fstatvfs", return_value=fs):
            self.assertTrue(library.refresh())
            fs.f_bavail -= 1
            self.assertFalse(library.refresh())


class Capacity(unittest.TestCase):
    """The space readout: the downloads filesystem's own figures in bytes, or None."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "downloads").mkdir()
        (self.root / "library").mkdir()
        self.storage = Storage(Queue(self.root / "state"), Settings.from_env(GIVEN), self.root / "downloads")

    def test_a_real_filesystem_gives_two_whole_byte_counts(self):
        reading = self.storage.capacity()
        self.assertEqual(set(reading), {"available_bytes", "total_bytes"})
        self.assertTrue(all(type(value) is int for value in reading.values()))
        self.assertTrue(0 <= reading["available_bytes"] <= reading["total_bytes"] > 0)

    def test_available_excludes_root_reserve_and_ignores_cap_and_floor(self):
        # 100 blocks of 4 KiB, 30 free of which 10 are kept for root. The configured cap (400 GiB), floor
        # (5 GiB) and reservations play no part: the readout is the disk's, not the budget's.
        fs = SimpleNamespace(f_blocks=100, f_bfree=30, f_bavail=20, f_frsize=4096, f_bsize=8192, f_flag=0)
        with patch("media_inbox.storage.os.fstatvfs", return_value=fs):
            self.assertEqual(self.storage.capacity(), {"available_bytes": 20 * 4096, "total_bytes": 100 * 4096})

    def test_unreadable_or_nonsensical_figures_give_none(self):
        for blocks, avail in ((0, 0), (10, 11), (10, -1)):
            with self.subTest(blocks=blocks, avail=avail), patch(
                    "media_inbox.storage.os.fstatvfs",
                    return_value=SimpleNamespace(f_blocks=blocks, f_bavail=avail, f_frsize=4096)):
                self.assertIsNone(self.storage.capacity())
        with patch("media_inbox.storage.os.fstatvfs", side_effect=OSError(5, "I/O", str(self.root))):
            self.assertIsNone(self.storage.capacity())

    def test_a_missing_or_linked_root_gives_none(self):
        (self.root / "downloads").rmdir()
        self.assertIsNone(self.storage.capacity())
        (self.root / "downloads").symlink_to(self.root / "library")
        self.assertIsNone(self.storage.capacity())

    def test_only_the_downloads_root_is_opened(self):
        opened = []
        real = os.open

        def spy(path, *args, **kwargs):
            opened.append(os.fspath(path))
            return real(path, *args, **kwargs)

        with patch("media_inbox.storage.os.open", side_effect=spy), \
                patch("media_inbox.storage.os.statvfs", side_effect=AssertionError("path lookup")):
            self.assertIsNotNone(self.storage.capacity())
        self.assertEqual(opened, [str(self.root / "downloads")])


class Reservations(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for area in ("incoming", "review", "quarantine"):
            (self.root / area).mkdir()
        self.queue = Queue(self.root / "state")
        self.storage = Storage(self.queue, SimpleNamespace(
            max_job_gib=120, downloads_max_gib=150, min_free_gib=200), self.root)
        self.fs = SimpleNamespace(f_bavail=400 * GIB, f_frsize=1, f_flag=0)
        mock = patch("media_inbox.storage.os.statvfs", return_value=self.fs)
        mock.start()
        self.addCleanup(mock.stop)

    def job(self, label):
        jid = self.queue.submit(label, submitter="fixture")
        self.queue.transition(jid, "resolving")
        return jid

    def reserve(self, jid, size):
        return self.queue.prepare_dispatch(jid, size, name="film", storage=self.storage)

    def test_competing_reservations_then_retry(self):
        jobs = [self.job(label) for label in ("one", "two")]
        with ThreadPoolExecutor(2) as pool:
            keys = list(pool.map(lambda jid: self.reserve(jid, 80 * GIB), jobs))
        denied = keys.index(None)
        winner = 1 - denied
        self.assertTrue(keys[winner])
        self.assertEqual(self.queue.get(jobs[denied])["state"], "waiting-space")
        self.queue.reconcile(jobs[winner], keys[winner], found=False)
        self.queue.transition(jobs[denied], "resolving")
        self.assertTrue(self.reserve(jobs[denied], 80 * GIB))

    def test_sparse_and_allocated_partial(self):
        jid = self.job("partial")
        path = self.root / "incoming" / jid / "film"
        path.parent.mkdir()
        size = 1024 * 1024
        with path.open("wb") as stream:
            stream.truncate(size)
            self.assertTrue(self.reserve(jid, size))
            with self.queue._connection() as db:
                before = self.storage.measure(db)
                os.posix_fallocate(stream.fileno(), 0, size)
                after = self.storage.measure(db)
        self.assertEqual((before.charged, after.charged), (size, size))
        self.assertEqual((before.outstanding, after.outstanding), (size, 0))

    def test_library_retry_is_due_once_and_does_not_block_staging(self):
        self.queue.clock = Mock(return_value=100)
        jid = self.job("library")
        key = self.reserve(jid, 1)
        self.queue.reconcile(jid, key, found=True)
        self.queue.transition(jid, "verifying")
        self.queue.transition(jid, "organising")
        target = self.root / "library"
        target.mkdir()
        settings = SimpleNamespace(library_id=uuid4(), min_free_gib=200, library_soft_gib=350)
        library = Library(self.queue, settings, target, self.root)
        self.assertFalse(library.ready(jid))
        self.assertEqual(self.queue.get(jid)["next_attempt_at"], 700)
        self.assertTrue(self.reserve(self.job("independent"), 1))
        (target / ".media-library").write_text(f"library_id={settings.library_id}\n")
        self.queue.clock.return_value = 699
        with self.assertRaises(Conflict):
            self.queue.transition(jid, "organising")
        self.queue.clock.return_value = 700
        self.queue.transition(jid, "organising")
        with patch("media_inbox.library.os.fstatvfs", return_value=self.fs):
            self.assertTrue(library.ready(jid))
        with self.assertRaises(Conflict):
            self.queue.transition(jid, "organising")

    def test_foreign_files_and_boundaries(self):
        jid = self.job("boundary")
        for area in ("review", "quarantine"):
            with (self.root / area / "other").open("wb") as stream:
                stream.truncate(15 * GIB)
        with self.queue._connection() as db:
            admit = lambda size: self.storage.admit(db, jid, "film", size)
            for delta in (-1, 0, 1):
                self.fs.f_bavail = 320 * GIB + delta
                self.assertEqual(admit(120 * GIB), delta >= 0)
            self.assertFalse(admit(120 * GIB + 1))
            extra = self.root / "incoming" / "orphan"
            extra.write_bytes(b"x")
            self.assertFalse(admit(120 * GIB))
            self.assertTrue(admit(120 * GIB - 1))
            extra.unlink()
            extra.symlink_to(self.root)
            self.assertFalse(admit(1))

    def test_driver_holds_before_rpc_and_pauses_active_writer(self):
        rpc = Mock()
        rpc.snapshot.return_value = {}
        rpc.call.side_effect = lambda method, *args: args[-1]["gid"] if method == "addUri" else None
        driver = Driver(self.queue, rpc, gate=lambda *_: True, storage=self.storage,
                        incoming=self.root / "incoming")
        source = Vetted(Destination("https", "example.org", 443, "/film"), ())
        for size in (None, 0, 120 * GIB + 1, 10):
            self.fs.f_flag = os.ST_RDONLY
            jid = self.job(str(size))
            driver.dispatch(jid, Transfer(source, "film", size, None, False))
            self.assertEqual(self.queue.get(jid)["state"], "waiting-space")
            rpc.call.assert_not_called()
        self.fs.f_flag = 0
        self.queue.transition(jid, "resolving")
        gid = driver.dispatch(jid, Transfer(source, "film", 10, None, False))
        rpc.snapshot.return_value = {gid: dict(status="active", dir="/downloads/" + jid,
                                               totalLength="10", completedLength="2")}
        self.fs.f_bavail = 200 * GIB
        driver.poll()
        rpc.call.assert_called_with("forcePause", gid)
