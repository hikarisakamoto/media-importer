"""Offline library-gate tests. The library is a temporary folder with a generated id, the queue
a recording stand-in and free space a synthetic statvfs answer; sizes use sparse files."""

import os
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from media_inbox import library
from media_inbox.db import Conflict
from media_inbox.library import GIB, Library

JOB = "01JF" + "0" * 22
IDENTITY = uuid.uuid4()
FLOOR = 200 * GIB


class FakeQueue:
    def __init__(self):
        self.state, self.waited = "organising", []

    def get(self, job_id):
        return {"id": job_id, "state": self.state}

    def wait_library(self, job_id):
        self.waited.append(job_id)


class LibraryTestCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.root = self.base / "library"
        self.root.mkdir()
        self.state = self.base / "state"
        self.warning = self.state / "markers" / "library-soft"
        self.mark(f"library_id={IDENTITY}\ncreated=2026-12-17T00:00:00Z\nhost=synthetic\n")
        self.queue = FakeQueue()
        self.fs = SimpleNamespace(f_bavail=FLOOR, f_frsize=1, f_flag=0)
        patcher = mock.patch.object(os, "fstatvfs", side_effect=lambda fd: self.fs)
        self.statvfs = patcher.start()
        self.addCleanup(patcher.stop)

    def mark(self, text):
        marker = self.root / ".media-library"
        if marker.is_symlink() or marker.exists():
            marker.unlink()
        marker.write_bytes(text if isinstance(text, bytes) else text.encode())

    def gate(self, root=None, soft=350, floor=200):
        settings = SimpleNamespace(library_id=IDENTITY, min_free_gib=floor, library_soft_gib=soft)
        return Library(self.queue, settings, root or self.root, self.state)

    def sparse(self, relative, size):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as stream:
            stream.truncate(size)
        return path

    def assertReady(self, expected, gate=None, **amounts):
        before = len(self.queue.waited)
        self.assertIs((gate or self.gate()).ready(JOB, **amounts), expected)
        self.assertEqual(self.queue.waited[before:], [] if expected else [JOB])  # one wait per refusal


class GateTests(LibraryTestCase):
    def test_floor_boundaries(self):
        for free, expected in ((FLOOR - 1, False), (FLOOR, True), (FLOOR + 1, True)):
            with self.subTest(free=free - FLOOR):
                self.fs.f_bavail = free
                self.assertReady(expected)

    def test_floor_counts_the_copy_and_unallocated_reservations(self):
        copy, outstanding = 30 * GIB, 7 * GIB
        cases = (({"copy_bytes": copy}, copy), ({"outstanding": outstanding}, outstanding),
                 ({"copy_bytes": copy, "outstanding": outstanding}, copy + outstanding))
        for amounts, needed in cases:
            for delta, expected in ((-1, False), (0, True), (1, True)):
                with self.subTest(amounts=sorted(amounts), delta=delta):
                    self.fs.f_bavail = FLOOR + needed + delta
                    self.assertReady(expected, **amounts)

    def test_free_space_uses_fragment_size(self):
        self.fs = SimpleNamespace(f_bavail=FLOOR // 4096, f_frsize=4096, f_flag=0)
        self.assertReady(True)
        self.fs.f_bavail -= 1
        self.assertReady(False)

    def test_real_statvfs_answer_is_accepted(self):
        self.statvfs.side_effect = None
        self.statvfs.return_value = os.statvfs(self.root)
        fs = self.statvfs.return_value
        self.assertReady(fs.f_bavail * fs.f_frsize >= FLOOR, self.gate())

    def test_byte_counts_must_be_non_negative_integers(self):
        for amounts in ({"copy_bytes": -1}, {"outstanding": -1}, {"copy_bytes": True}, {"copy_bytes": 1.0},
                        {"outstanding": "1"}, {"outstanding": None}):
            with self.subTest(amounts=amounts):
                with self.assertRaises(ValueError):
                    self.gate().ready(JOB, **amounts)
        self.assertEqual(self.queue.waited, [])

    def test_only_an_organising_job_is_checked(self):
        for state in ("verifying", "waiting-library", "imported", "review"):
            with self.subTest(state=state):
                self.queue.state = state
                with self.assertRaises(Conflict):
                    self.gate().ready(JOB)
        self.assertEqual(self.queue.waited, [])

    def test_marker_forms_that_identify_the_library(self):
        for text in (f"library_id={IDENTITY}", f"library_id={IDENTITY}\n", f"library_id={str(IDENTITY).upper()}\n",
                     f"host=synthetic\n\nlibrary_id={IDENTITY}\nnote=library_id is above\n"):
            with self.subTest(text=text.replace(str(IDENTITY), "<id>")):
                self.mark(text)
                self.assertReady(True)

    def test_present_asks_for_the_identity_alone(self):
        self.fs.f_bavail = 0  # a full disk is when files are deleted
        self.assertIs(self.gate().present(), True)
        self.assertIs(self.gate(root=self.base / "absent").present(), False)
        for text in ("", f"library_id={uuid.uuid4()}\n", b"\xff"):
            with self.subTest(text=text):
                self.mark(text)
                self.assertIs(self.gate().present(), False)
        (self.root / ".media-library").unlink()
        self.assertIs(self.gate().present(), False)
        self.assertEqual(self.queue.waited, [])

    def test_wrong_or_malformed_marker_is_refused(self):
        other = uuid.uuid4()
        markers = {
            "other-id": f"library_id={other}\n",
            "empty": "",
            "no-id-line": "created=2026-12-17T00:00:00Z\nhost=synthetic\n",
            "two-ids": f"library_id={IDENTITY}\nlibrary_id={IDENTITY}\n",
            "two-different-ids": f"library_id={other}\nlibrary_id={IDENTITY}\n",
            "bare-id": f"{IDENTITY}\n",
            "no-hyphens": f"library_id={IDENTITY.hex}\n",
            "braces": f"library_id={{{IDENTITY}}}\n",
            "urn": f"library_id={IDENTITY.urn}\n",
            "indented": f" library_id={IDENTITY}\n",
            "trailing-space": f"library_id={IDENTITY} \n",
            "crlf": f"library_id={IDENTITY}\r\n",
            "other-key": f"media_root_id={IDENTITY}\n",
            "oversized": f"library_id={IDENTITY}\n" + "#" * 4096,
            "not-ascii": f"library_id={IDENTITY}\nhost=sörä\n".encode(),
            "nul": f"library_id={IDENTITY}\0\n",
        }
        for name, text in markers.items():
            with self.subTest(marker=name):
                self.mark(text)
                self.assertReady(False)

    def test_missing_or_unsafe_marker_is_refused(self):
        elsewhere = self.base / "elsewhere"
        elsewhere.write_text(f"library_id={IDENTITY}\n")
        marker = self.root / ".media-library"

        marker.unlink()
        self.assertReady(False)
        marker.symlink_to(elsewhere)
        self.assertReady(False)
        marker.unlink()
        marker.mkdir()
        self.assertReady(False)
        marker.rmdir()
        os.mkfifo(marker)
        self.assertReady(False)  # and it did not block on the pipe
        marker.unlink()
        self.mark(f"library_id={IDENTITY}\n")
        self.assertReady(True)  # the corrected gate opens again

    def test_missing_or_unsafe_root_is_refused(self):
        link = self.base / "link"
        link.symlink_to(self.root, target_is_directory=True)
        for name, root in (("absent", self.base / "absent"), ("symlink", link),
                           ("file", self.root / ".media-library")):
            with self.subTest(root=name):
                self.assertReady(False, self.gate(root))
        self.assertReady(True)

    def test_marker_on_another_mount_is_refused(self):
        # Tests cannot mount: the stand-in reports a different mount ID for the marker than for the library.
        with mock.patch.object(library, "_mount", side_effect=[41, 40]) as mount:
            self.assertReady(False)
        self.assertEqual(mount.call_count, 2)
        with mock.patch.object(library, "_mount", side_effect=Conflict("Unknown mount")):
            self.assertReady(False)
        self.assertReady(True)  # the real IDs from /proc agree

    def test_read_only_mount_is_refused(self):
        self.fs.f_flag = os.ST_RDONLY | os.ST_NOSUID
        self.assertReady(False)
        self.fs.f_flag = os.ST_NOSUID
        self.assertReady(True)

    @unittest.skipIf(os.geteuid() == 0, "root passes every mode check")
    def test_unwritable_mode_is_refused(self):
        self.addCleanup(self.root.chmod, 0o755)
        for mode in (0o555, 0o655, 0o355):  # no write, no search; no read cannot even be opened
            with self.subTest(mode=oct(mode)):
                self.root.chmod(mode)
                self.assertReady(False)
        self.root.chmod(0o755)
        self.assertReady(True)

    def test_faults_fail_closed(self):
        self.statvfs.side_effect = OSError(5, "synthetic")
        self.assertReady(False)
        self.statvfs.side_effect = lambda fd: self.fs
        with mock.patch.object(os, "read", side_effect=OSError(5, "synthetic")):
            self.assertReady(False)
        with mock.patch.object(os, "access", return_value=False):
            self.assertReady(False)
        self.assertReady(True)

    def test_nothing_is_written_to_the_library(self):
        before = sorted(path.name for path in self.root.rglob("*"))
        self.assertReady(True)
        self.fs.f_bavail = 0
        self.assertReady(False)
        self.assertEqual(sorted(path.name for path in self.root.rglob("*")), before)
        self.assertFalse(self.state.exists())  # no warning, so not even the marker folder


class SoftLimitTests(LibraryTestCase):
    def setUp(self):
        super().setUp()
        self.marker_size = (self.root / ".media-library").stat().st_size

    def test_warning_appears_at_the_limit_and_never_blocks(self):
        gate = self.gate(soft=1)
        big = self.sparse("temporary/Title (2026)/video.mkv", GIB - self.marker_size - 1)
        self.assertReady(True, gate)
        self.assertFalse(self.warning.exists())
        self.sparse("temporary/Other/episode.mkv", 1)  # exactly at the limit, counting nested folders
        self.assertReady(True, gate)
        self.assertEqual(self.warning.read_text(), f"over used_bytes={GIB} soft_bytes={GIB}\n")
        self.assertEqual([path.name for path in self.warning.parent.iterdir()], ["library-soft"])
        with big.open("r+b") as stream:
            stream.truncate(2 * GIB)
        self.assertReady(True, gate)
        used = 2 * GIB + 1 + self.marker_size
        self.assertEqual(self.warning.read_text(), f"over used_bytes={used} soft_bytes={GIB}\n")
        big.unlink()
        self.assertReady(True, gate)
        self.assertFalse(self.warning.exists())

    def test_warning_is_kept_current_while_the_floor_refuses(self):
        gate = self.gate(soft=1)
        self.sparse("temporary/video.mkv", GIB)
        self.fs.f_bavail = FLOOR - 1
        self.assertReady(False, gate)
        self.assertTrue(self.warning.exists())

    def test_links_and_outside_files_are_not_counted(self):
        gate = self.gate(soft=1)
        outside = self.base / "outside"
        outside.mkdir()
        with (outside / "huge.mkv").open("wb") as stream:
            stream.truncate(5 * GIB)
        (self.root / "file-link.mkv").symlink_to(outside / "huge.mkv")
        (self.root / "folder-link").symlink_to(outside, target_is_directory=True)
        self.assertReady(True, gate)
        self.assertFalse(self.warning.exists())

    def test_library_on_its_own_filesystem_has_no_soft_limit(self):
        gate = self.gate(soft=1)
        self.sparse("temporary/video.mkv", GIB)
        self.assertReady(True, gate)
        self.assertTrue(self.warning.exists())
        real = os.stat

        def parent_elsewhere(path, *, dir_fd=None, follow_symlinks=True):
            info = real(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
            if path != "..":
                return info
            return os.stat_result((info.st_mode, info.st_ino, info.st_dev + 1, info.st_nlink, info.st_uid,
                                   info.st_gid, info.st_size, 0, 0, 0))

        with mock.patch.object(os, "stat", parent_elsewhere):
            self.assertReady(True, gate)
        self.assertFalse(self.warning.exists())  # the move to another disk clears the soft-limit warning

    def test_unverified_library_is_not_measured(self):
        gate = self.gate(soft=1)
        self.sparse("temporary/video.mkv", GIB)
        self.assertReady(True, gate)
        self.mark(f"library_id={uuid.uuid4()}\n")
        (self.root / "temporary" / "video.mkv").unlink()
        self.assertReady(False, gate)
        self.assertTrue(self.warning.exists())  # left as it was: this is not the library we know

    def test_warning_that_cannot_be_written_does_not_block(self):
        gate = self.gate(soft=1)
        self.sparse("temporary/video.mkv", GIB)
        self.state.write_text("a file where the state folder should be")
        self.assertReady(True, gate)
        with mock.patch.object(os, "fwalk", side_effect=OSError(5, "synthetic")):
            self.assertReady(True, gate)


if __name__ == "__main__":
    unittest.main()
