"""Offline backup tests: synthetic queues in temporary directories and a fake clock."""

import contextlib
import io
import shutil
import sqlite3
import tempfile
import threading
import unittest
from datetime import UTC, date, datetime
from pathlib import Path
from unittest import mock

from media_inbox import backup
from media_inbox.backup import Backup, BackupError
from media_inbox.db import Queue


def at(day, hour=3, minute=30, second=0):
    return datetime(2026, 12, day, hour, minute, second, tzinfo=UTC).timestamp()


def jobs(path):
    db = sqlite3.connect(path)
    try:
        return db.execute("SELECT count(*) FROM jobs").fetchone()[0]
    finally:
        db.close()


class BackupTestCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.queue = Queue(str(self.state / "inbox.sqlite"))
        self.now = at(16)
        self.backup = Backup(self.queue, self.state, clock=lambda: self.now)
        self.submitted = 0

    def submit(self, count=3):
        for _ in range(count):
            self.queue.submit(f"synthetic-source-{self.submitted}", submitter="test-device")
            self.submitted += 1

    def files(self):
        return sorted(p.name for p in (self.state / "backup").iterdir())

    def marker(self):
        path = self.state / "markers" / backup.MARKER
        return path.read_text() if path.exists() else None


class SlotTests(unittest.TestCase):
    def test_latest_slot(self):
        self.assertEqual(backup.slot(at(17, 3, 29, 59)).date(), date(2026, 12, 16))
        self.assertEqual(backup.slot(at(17, 3, 30)).date(), date(2026, 12, 17))
        self.assertEqual(backup.slot(at(17, 23, 59)).date(), date(2026, 12, 17))
        self.assertEqual(backup.slot(at(1, 0, 0)).date(), date(2026, 11, 30))


class ConfiguredSlotTests(BackupTestCase):
    """BACKUP_SLOT_UTC and BACKUP_GRACE_SECONDS move the slot and the grace; names stay as they are."""

    def setUp(self):
        super().setUp()
        self.backup = Backup(self.queue, self.state, clock=lambda: self.now, at=(22, 15), grace=120)

    def test_latest_configured_slot(self):
        self.assertEqual(backup.slot(at(17, 22, 14, 59), (22, 15)).date(), date(2026, 12, 16))
        self.assertEqual(backup.slot(at(17, 22, 15), (22, 15)).date(), date(2026, 12, 17))

    def test_copies_follow_the_configured_slot_and_grace(self):
        self.submit()
        self.now = at(17, 12, 0)  # the latest slot is the 16th's 22:15, long past its grace
        self.assertEqual(self.backup.tick().state, "late")
        self.assertEqual(self.files(), ["inbox-2026-12-16.sqlite"])
        for day, (hour, minute, second), state in ((17, (22, 16, 0), "ok"), (18, (22, 17, 0), "ok"),
                                                   (19, (22, 17, 1), "late")):
            with self.subTest(day=day):
                self.now = at(day, hour, minute, second)
                self.assertEqual(self.backup.tick().state, state)
        self.assertEqual(self.files(), [f"inbox-2026-12-{n}.sqlite" for n in range(16, 20)])


class FormatTests(BackupTestCase):
    """Other programs read the copies and the marker: their names and the marker's line never change."""

    def test_names_and_marker_lines(self):
        self.assertEqual(self.backup.directory, self.state / "backup")
        self.assertEqual(self.backup.marker, self.state / "markers" / "inbox-backup")
        self.assertEqual(self.backup.path(date(2026, 12, 17)).name, "inbox-2026-12-17.sqlite")
        self.submit()
        self.now = at(16, 3, 30, 5)
        self.backup.tick()
        self.now = at(17, 3, 30, 5)
        with mock.patch.object(backup, "_copy", side_effect=lambda source, target: target.write_bytes(b"x" * 100)):
            self.backup.tick()
        self.assertEqual(self.marker(), "failed expected=2026-12-17 newest=2026-12-16 error=integrity\n")
        self.now = at(17, 3, 50)
        self.backup.tick()
        self.assertEqual(self.marker(), "late expected=2026-12-17 newest=2026-12-17 error=None\n")
        self.assertEqual(self.files(), ["inbox-2026-12-16.sqlite", "inbox-2026-12-17.sqlite"])


class RotationTests(BackupTestCase):
    def test_eight_nights_under_writes(self):
        stop = threading.Event()
        written = []

        def writer():
            n = 0
            while not stop.is_set():
                self.queue.submit(f"concurrent-source-{n}", submitter="writer")
                n += 1
            written.append(n)
        thread = threading.Thread(target=writer)
        thread.start()
        bounds = {}
        try:
            for night in range(10, 18):
                self.submit()
                self.now = at(night, 3, 30, 5)
                before = jobs(self.queue.path)
                status = self.backup.tick()
                bounds[date(2026, 12, night)] = (before, jobs(self.queue.path))
                self.assertEqual(status.state, "ok")
                self.assertIsNone(self.marker())
        finally:
            stop.set()
            thread.join()
        self.assertGreater(written[0], 0)

        found = backup.generations(self.state / "backup")
        self.assertEqual([d for d, _ in found], [date(2026, 12, n) for n in range(17, 10, -1)])
        self.assertEqual(self.files(), [f"inbox-2026-12-{n}.sqlite" for n in range(11, 18)])  # no -wal, -shm or temp
        restored_counts = []
        for day, path in reversed(found):
            with self.subTest(day=day):
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                version = backup.verify(path)
                target = self.root / "restore" / day.isoformat() / "inbox.sqlite"
                target.parent.mkdir(parents=True)
                shutil.copyfile(path, target)
                Queue(str(target))  # the current code accepts the restored schema
                self.assertEqual(backup.verify(target), version)
                count = jobs(target)
                low, high = bounds[day]
                self.assertTrue(low <= count <= high)
                restored_counts.append(count)
        self.assertEqual(restored_counts, sorted(restored_counts))

    def test_failed_copy_keeps_the_last_good_one(self):
        self.submit()
        self.now = at(16, 3, 30, 5)
        good = self.backup.run()
        good_bytes = good.read_bytes()

        def garbage(source, target):
            target.write_bytes(b"not a database" * 100)
        self.now = at(17, 3, 30, 5)
        with mock.patch.object(backup, "_copy", side_effect=garbage) as copy:
            status = self.backup.tick()
            self.assertEqual((status.state, status.error, status.newest), ("failed", "integrity", date(2026, 12, 16)))
            self.assertTrue(self.marker().startswith("failed expected=2026-12-17 newest=2026-12-16 error=integrity"))
            self.now += 300
            self.assertEqual(self.backup.tick().state, "failed")
            self.assertEqual(copy.call_count, 1)  # no retry before RETRY_AFTER
        self.assertEqual(self.files(), ["inbox-2026-12-16.sqlite"])
        self.assertEqual(good.read_bytes(), good_bytes)
        backup.verify(good)

        self.now = at(17, 3, 50)  # retry window over; the copy is now past the grace, so late
        status = self.backup.tick()
        self.assertEqual((status.state, status.error), ("late", None))
        self.assertTrue(self.marker().startswith("late expected=2026-12-17"))

    def test_failed_rerun_keeps_same_day_copy(self):
        self.submit()
        self.now = at(16, 3, 30, 5)
        good = self.backup.run()
        good_bytes = good.read_bytes()
        self.now += 60
        for failure, code in [(sqlite3.OperationalError("synthetic"), "copy"), (OSError("synthetic"), "copy")]:
            with self.subTest(code=code), mock.patch.object(backup, "_copy", side_effect=failure):
                with self.assertRaisesRegex(BackupError, f"^{code}$"):
                    self.backup.run()
        with mock.patch.object(backup.os, "replace", side_effect=OSError("synthetic")):
            with self.assertRaisesRegex(BackupError, "^publish$"):
                self.backup.run()
        self.assertEqual(good.read_bytes(), good_bytes)
        self.assertEqual(self.files(), ["inbox-2026-12-16.sqlite"])

    def test_schema_change_during_copy(self):
        # The copy must carry the version read from the source, whatever that is.
        self.submit()
        original = backup._copy

        def migrated(source, target):
            original(source, target)
            _set_version(target, 999)
        with mock.patch.object(backup, "_copy", side_effect=migrated):
            with self.assertRaisesRegex(BackupError, "^version$"):
                self.backup.run()
        self.assertEqual(self.files(), [])


def _set_version(path, version):
    db = sqlite3.connect(path)
    try:
        db.execute(f"PRAGMA user_version={int(version)}")
        db.commit()
    finally:
        db.close()


class CatchUpTests(BackupTestCase):
    def test_sleep_across_the_slot(self):
        self.submit()
        self.now = at(16, 3, 30, 1)
        self.assertEqual(self.backup.tick().state, "ok")
        self.now = at(17, 3, 0)
        self.assertEqual(self.backup.tick().state, "ok")  # 16th still the latest slot

        self.now = at(17, 9, 0)  # host slept from 03:00 to 09:00
        status = self.backup.status()
        self.assertEqual((status.state, status.expected, status.newest), ("stale", date(2026, 12, 17), date(2026, 12, 16)))
        status = self.backup.tick()
        self.assertEqual((status.state, status.newest), ("late", date(2026, 12, 17)))
        self.assertTrue(self.marker().startswith("late expected=2026-12-17"))
        self.assertEqual(self.files(), ["inbox-2026-12-16.sqlite", "inbox-2026-12-17.sqlite"])

        self.now = at(18, 3, 30, 5)
        self.assertEqual(self.backup.tick().state, "ok")
        self.assertIsNone(self.marker())

    def test_service_stopped_for_days(self):
        self.submit()
        self.now = at(13, 3, 30, 1)
        self.backup.tick()
        self.now = at(16, 23, 0)
        status = self.backup.status()  # stopped: nothing written, the status is computed from files
        self.assertEqual((status.state, status.expected, status.newest), ("stale", date(2026, 12, 16), date(2026, 12, 13)))
        self.now = at(17, 10, 0)
        self.assertEqual(self.backup.tick().state, "late")
        self.assertEqual(self.files(), ["inbox-2026-12-13.sqlite", "inbox-2026-12-17.sqlite"])

    def test_previous_generation_is_not_today(self):
        self.submit()
        self.now = at(16, 3, 31)
        self.backup.tick()
        fresh = Backup(self.queue, self.state, clock=lambda: self.now)  # e.g. a restarted process
        for moment, state in [(at(17, 3, 29), "ok"), (at(17, 3, 30), "stale"), (at(17, 3, 39), "stale")]:
            with self.subTest(moment=moment):
                self.now = moment
                self.assertEqual(fresh.status().state, state)

    def test_on_time_copy_is_ok_within_the_grace(self):
        self.submit()
        self.now = at(17, 3, 30, 0)
        self.backup.tick()
        for moment in (at(17, 3, 35), at(17, 3, 40), at(17, 23, 59)):
            self.now = moment
            self.assertEqual(self.backup.status().state, "ok")

    def test_tick_does_nothing_when_current(self):
        self.submit()
        self.now = at(17, 3, 30, 5)
        self.backup.tick()
        with mock.patch.object(backup, "_copy") as copy:
            self.now = at(17, 12, 0)
            self.backup.tick()
        copy.assert_not_called()

    def test_leftover_temporary_files_are_removed(self):
        (self.state / "backup").mkdir(mode=0o700)
        leftover = self.state / "backup" / ".inbox-dead.tmp"
        leftover.write_bytes(b"partial")
        self.now = at(17, 3, 30, 5)
        self.backup.tick()
        self.assertEqual(self.files(), ["inbox-2026-12-17.sqlite"])

    def test_unrelated_files_are_ignored(self):
        directory = self.state / "backup"
        directory.mkdir(mode=0o700)
        for name in ("inbox-2026-13-01.sqlite", "inbox-latest.sqlite", "notes.txt"):
            (directory / name).write_text("x")
        self.now = at(17, 3, 30, 5)
        self.assertEqual(self.backup.tick().state, "ok")
        self.assertEqual([d for d, _ in backup.generations(directory)], [date(2026, 12, 17)])


class VerifyCliTests(BackupTestCase):
    def run_cli(self, path):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = backup.main(["--verify", str(path)])
        return code, out.getvalue(), err.getvalue()

    def test_verify(self):
        self.submit()
        self.now = at(17, 3, 30, 5)
        good = self.backup.run()
        code, out, err = self.run_cli(good)
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(out.startswith("backup: ok"))

        bad = self.root / "private-name.sqlite"
        bad.write_bytes(good.read_bytes()[:4096])
        for path in (bad, self.root / "missing.sqlite"):
            with self.subTest(path=path.name):
                code, out, err = self.run_cli(path)
                self.assertEqual((code, out, err), (1, "", "backup: integrity\n"))
        self.assertFalse((self.root / "missing.sqlite").exists())


if __name__ == "__main__":
    unittest.main()
