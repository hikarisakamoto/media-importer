"""Offline placement tests: a file is never replaced. Every path lives in a temporary folder.

A crash is simulated by `Machine`, which stands in for the module's `os`: the nth mutating call
kills the "process" (before or after it lands) and every later one fails too, so no `finally`
cleanup runs. The same object answers EXDEV for links out of staging, which is how one
filesystem plays two.
"""

import errno
import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from media_inbox import placement
from media_inbox.db import Conflict
from media_inbox.placement import place

JOB = "01JF" + "0" * 22
SOURCE = f"{JOB}/pack/video.mkv"
TARGET = "Some Show/Season 01/video.mkv"
TOKEN = "ab" * 32
DATA = b"synthetic video " * 200_000  # 3.2 MB: more than one copy chunk
OTHER = b"another edition"


class Crash(BaseException):
    pass


class Blocked(Exception):
    pass


class Machine:
    MUTATING = frozenset({"open", "link", "unlink", "fsync", "mkdir", "write", "fchmod"})

    def __init__(self, staging=None, *, fatal=0, after=False):
        self.staging, self.fatal, self.after = staging, fatal, after
        self.count, self.dead = 0, False

    def __getattr__(self, name):
        real = getattr(os, name)
        if name not in self.MUTATING:
            return real

        def call(*args, **kwargs):
            if name == "open" and not args[1] & os.O_CREAT:
                return real(*args, **kwargs)
            if name == "link" and self.staging and os.readlink(args[0]).startswith(str(self.staging)):
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            return self.step(real, *args, **kwargs)
        return call

    def step(self, real, *args, **kwargs):
        if self.dead:
            raise Crash
        self.count += 1
        if self.count != self.fatal:
            return real(*args, **kwargs)
        self.dead = True
        if self.after:
            result = real(*args, **kwargs)
            if real is os.open:
                os.close(result)
        raise Crash


class PlacementTests(unittest.TestCase):
    def setUp(self):
        self.directories = []
        self.addCleanup(self.clear)
        self.build()

    def clear(self):
        while self.directories:
            self.directories.pop().cleanup()

    def build(self, staging_parent=None):
        """One fixture at a time: the previous one is removed first, so a sweep never piles up."""
        self.clear()
        directory = tempfile.TemporaryDirectory()
        self.directories.append(directory)
        self.base = Path(directory.name)
        if staging_parent:
            directory = tempfile.TemporaryDirectory(dir=staging_parent)
            self.directories.append(directory)
        self.incoming = Path(directory.name) / "incoming"
        self.library = self.base / "library"
        self.source = self.incoming / SOURCE
        self.target = self.library / "temporary" / TARGET
        self.scratch = self.library / ".importing"
        self.source.parent.mkdir(parents=True)
        self.library.mkdir()
        self.source.write_bytes(DATA)
        self.info = self.source.stat()
        self.recorded, self.gated = [], []

    def run_place(self, *, published=None, record=None, gate=None, **changes):
        plan = {"source": SOURCE, "target": TARGET, "size": len(DATA), "sha256": hashlib.sha256(DATA).hexdigest(),
                "device": self.info.st_dev, "inode": self.info.st_ino, "token": TOKEN} | changes
        return place(self.incoming, plan.pop("source"), self.library, plan.pop("target"), published=published,
                     record=record or (lambda *identity: self.recorded.append(identity)),
                     gate=gate or self.gated.append, **plan)

    def crossing(self, **options):
        return mock.patch.object(placement, "os", Machine(self.incoming, **options))

    def identity(self, path):
        info = path.stat()
        return info.st_dev, info.st_ino

    def tree(self):
        return sorted(str(path.relative_to(self.base)) for path in self.base.rglob("*"))

    def assertPlaced(self, message=None):
        self.assertEqual(self.target.read_bytes(), DATA, message)
        self.assertEqual(self.target.stat().st_nlink, 1, message)
        self.assertFalse(self.source.exists(), message)
        self.assertEqual(list(self.scratch.glob("*")) if self.scratch.exists() else [], [], message)
        self.assertEqual([path for path in (self.library / "temporary").rglob("*") if path.is_file()],
                         [self.target], message)

    def assertRefused(self, error=Conflict, **arguments):
        before = self.tree()
        with self.assertRaises(error):
            self.run_place(**arguments)
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.source.read_bytes(), DATA)
        self.assertEqual(self.recorded, [])

    def test_same_filesystem_links_the_recorded_source_inode(self):
        seen = []

        def record(*identity):
            seen.append((identity, self.target.exists()))

        self.assertIsNone(self.run_place(record=record))
        self.assertEqual(seen, [((self.info.st_dev, self.info.st_ino), False)])
        self.assertEqual(self.gated, [0])
        self.assertEqual(self.identity(self.target), (self.info.st_dev, self.info.st_ino))
        self.assertPlaced()

    def test_exdev_copies_through_scratch_and_records_the_copy(self):
        self.source.chmod(0o640)
        with self.crossing():
            self.run_place()
        self.assertEqual(self.gated, [0, len(DATA), 0])
        self.assertEqual(self.recorded, [(self.info.st_dev, self.info.st_ino), self.identity(self.target)])
        self.assertNotEqual(self.target.stat().st_ino, self.info.st_ino)
        self.assertEqual(self.target.stat().st_mode & 0o777, 0o640)
        self.assertEqual(self.scratch.stat().st_mode & 0o777, 0o700)
        self.assertPlaced()

    def test_other_device_copies_without_trying_a_link(self):
        try:
            self.build(staging_parent="/dev/shm")
        except OSError:
            self.skipTest("no second filesystem")
        if self.info.st_dev == self.library.stat().st_dev:
            self.skipTest("no second filesystem")
        self.run_place()
        self.assertEqual(self.gated, [len(DATA), 0])
        self.assertEqual(self.recorded, [self.identity(self.target)])
        self.assertPlaced()

    def test_existing_destination_is_never_replaced(self):
        self.target.parent.mkdir(parents=True)
        for published in (None, (self.info.st_dev, self.info.st_ino)):
            for other in ("file", "link", "folder"):
                with self.subTest(published=published, other=other):
                    if other == "file":
                        self.target.write_bytes(OTHER)
                    elif other == "link":
                        self.target.symlink_to(self.source)
                    else:
                        self.target.mkdir()
                    self.assertRefused(FileExistsError, published=published)
                    self.target.rmdir() if other == "folder" else self.target.unlink()
        self.assertEqual(self.gated, [])

    def test_target_race_keeps_the_winner_and_the_source(self):
        for cross in (False, True):
            with self.subTest(cross=cross):
                self.build()

                def record(*identity):
                    self.recorded.append(identity)
                    if not cross or len(self.recorded) == 2:
                        self.target.write_bytes(OTHER)  # the competitor lands right before the link

                with self.crossing() if cross else mock.patch.object(placement, "os", os):
                    with self.assertRaises(FileExistsError):
                        self.run_place(record=record)
                    with self.assertRaises(FileExistsError):
                        self.run_place(published=self.recorded[-1])
                self.assertEqual(self.target.read_bytes(), OTHER)
                self.assertEqual(self.source.read_bytes(), DATA)
                self.assertEqual(list(self.scratch.glob("*")), [])

    def test_full_disk_leaves_no_copy_and_can_be_retried(self):
        with self.crossing(), mock.patch.object(os, "write", side_effect=OSError(errno.ENOSPC, "No space")):
            with self.assertRaises(OSError) as raised:
                self.run_place()
        self.assertEqual(raised.exception.errno, errno.ENOSPC)
        self.assertEqual(self.source.read_bytes(), DATA)
        self.assertFalse(self.target.exists())
        self.assertEqual(list(self.scratch.iterdir()), [])
        self.assertEqual(len(self.recorded), 1)  # the source inode only: no copy was ever offered
        with self.crossing():
            self.run_place(published=self.recorded[-1])
        self.assertPlaced()

    def test_crash_at_every_boundary_then_retry_leaves_one_verified_destination(self):
        for cross in (False, True):
            for after in (False, True):
                for fatal in range(1, 80):
                    message = f"{cross=} {after=} {fatal=}"
                    self.build()
                    machine = Machine(self.incoming if cross else None, fatal=fatal, after=after)

                    def record(*identity):
                        machine.step(self.recorded.append, identity)

                    try:
                        with mock.patch.object(placement, "os", machine):
                            self.run_place(record=record)
                    except Crash:
                        pass
                    else:
                        self.assertPlaced(message)
                        break  # no boundary left
                    if self.target.exists():
                        self.assertEqual(self.target.read_bytes(), DATA, message)
                        self.assertEqual(self.identity(self.target), self.recorded[-1], message)
                    else:
                        self.assertEqual(self.source.read_bytes(), DATA, message)
                    with self.crossing() if cross else mock.patch.object(placement, "os", os):
                        self.run_place(published=self.recorded[-1] if self.recorded else None)
                        self.assertPlaced(message)
                        self.run_place(published=self.recorded[-1])  # and once more after the commit
                    self.assertPlaced(message)
                else:
                    self.fail("the sweep never completed")
                self.assertGreater(fatal, 8 if cross else 4)

    def test_finished_placement_repeats_without_gate_or_record(self):
        self.run_place()
        published = self.recorded.pop()
        self.gated.clear()
        self.run_place(published=published)
        self.assertEqual((self.recorded, self.gated), ([], []))
        self.assertPlaced()

    def test_recorded_destination_with_other_content_keeps_the_source(self):
        self.target.parent.mkdir(parents=True)
        self.target.write_bytes(DATA[:-1] + b"!")
        self.assertRefused(published=self.identity(self.target))

    def test_nothing_left_to_place(self):
        self.source.unlink()
        before = self.tree()
        for published in (None, (self.info.st_dev, self.info.st_ino)):
            with self.assertRaises(FileNotFoundError):
                self.run_place(published=published)
        self.assertEqual(self.tree(), before)

    def test_changed_source_is_rejected_before_the_library_is_touched(self):
        for change in ({"size": len(DATA) - 1}, {"inode": self.info.st_ino + 1}, {"device": self.info.st_dev + 1},
                       {"sha256": hashlib.sha256(OTHER).hexdigest()}):
            with self.subTest(change=change):
                self.assertRefused(**change)
        os.link(self.source, self.source.with_name("alias.mkv"))
        self.assertRefused()
        self.assertEqual(self.gated, [])

    def test_copy_with_another_digest_is_never_published(self):
        with self.crossing(), mock.patch.object(placement, "_digest", side_effect=[
                hashlib.sha256(DATA).hexdigest(), hashlib.sha256(OTHER).hexdigest()]):
            with self.assertRaises(Conflict):
                self.run_place()
        self.assertFalse(self.target.exists())
        self.assertEqual(list(self.scratch.iterdir()), [])
        self.assertEqual(self.source.read_bytes(), DATA)
        self.assertEqual(len(self.recorded), 1)

    def test_source_rewritten_while_hashed_is_rejected(self):
        def rewrite(fd):
            os.utime(self.source, ns=(0, self.info.st_mtime_ns + 1))
            return hashlib.sha256(DATA).hexdigest()

        with mock.patch.object(placement, "_digest", side_effect=rewrite):
            self.assertRefused()

    def test_unsafe_arguments_and_paths(self):
        for change in ({"source": f"{JOB}/../{JOB}/pack/video.mkv"}, {"source": str(self.source)}, {"source": ""},
                       {"target": "../video.mkv"}, {"target": "/video.mkv"}, {"target": "Show//video.mkv"},
                       {"target": "Show/./video.mkv"}, {"target": "Show/video.mkv\0"}, {"target": None},
                       {"token": TOKEN.upper()}, {"token": TOKEN[:-1]}, {"sha256": "0" * 63}, {"size": -1},
                       {"size": True}):
            with self.subTest(change=change):
                self.assertRefused(**change)

    def test_symlinks_are_never_followed(self):
        outside = self.base / "outside"
        outside.mkdir()
        (self.library / "temporary").mkdir()
        (self.library / "temporary" / "Some Show").symlink_to(outside)
        self.assertRefused()
        (self.library / "temporary" / "Some Show").unlink()
        (self.library / ".importing").symlink_to(outside)
        with self.crossing(), self.assertRaises(Conflict):
            self.run_place()
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse(self.target.exists())
        (self.library / ".importing").unlink()
        self.recorded.clear()

        real = self.source.with_name("real.mkv")
        self.source.rename(real)
        self.source.symlink_to(real)
        with self.assertRaises(Conflict):
            self.run_place()
        self.source.unlink()
        real.rename(self.source)
        pack = self.source.parent
        pack.rename(outside / "pack")
        pack.symlink_to(outside / "pack")
        with self.assertRaises(Conflict):
            self.run_place()
        self.assertEqual((outside / "pack" / "video.mkv").read_bytes(), DATA)
        self.assertFalse(self.target.exists())

    def test_blocked_gate_changes_nothing(self):
        def gate(copy_bytes):
            raise Blocked

        self.assertRefused(Blocked, gate=gate)

    def test_gate_blocking_the_copy_leaves_no_scratch(self):
        def gate(copy_bytes):
            self.gated.append(copy_bytes)
            if copy_bytes:
                raise Blocked

        with self.crossing(), self.assertRaises(Blocked):
            self.run_place(gate=gate)
        self.assertEqual(self.gated, [0, len(DATA)])
        self.assertEqual(self.source.read_bytes(), DATA)
        self.assertFalse(self.target.exists())
        self.assertFalse(self.scratch.exists())


if __name__ == "__main__":
    unittest.main()
