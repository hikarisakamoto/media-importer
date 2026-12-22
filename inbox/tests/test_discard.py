"""Offline staging-removal tests. Every path lives in a temporary folder; the "outside" folder
stands for anything a hostile entry could point at."""

import errno
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from media_inbox import discard as staging
from media_inbox.db import Conflict, Queue
from media_inbox.discard import discard

JOB = "01JF" + "0" * 22
OTHER = "01JG" + "0" * 22
NAME = "video.mkv"
CONTROL = NAME + ".aria2"


def row(job_id, name):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    try:
        return db.execute("SELECT ? AS id, ? AS transfer_name", (job_id, name)).fetchone()
    finally:
        db.close()


def other_device(info):
    return os.stat_result((info.st_mode, info.st_ino, info.st_dev + 1, info.st_nlink, info.st_uid,
                           info.st_gid, info.st_size, 0, 0, 0))


class DiscardTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.incoming = self.base / "incoming"
        self.outside = self.base / "outside"
        self.incoming.mkdir()
        self.outside.mkdir()

    def stage(self, job_id=JOB, names=(NAME, CONTROL)) -> Path:
        folder = self.incoming / job_id
        folder.mkdir()
        for name in names:
            (folder / name).write_bytes(b"partial")
        return folder

    def tree(self):
        return sorted(str(path.relative_to(self.base)) for path in self.base.rglob("*"))

    def assertRefused(self, job, error=Conflict):
        before = self.tree()
        with self.assertRaises(error):
            discard(self.incoming, job)
        self.assertEqual(self.tree(), before)

    def test_removes_only_the_transfer_and_its_control_file(self):
        folder = self.stage(names=(NAME, CONTROL, "video.srt", CONTROL + ".tmp", "Video.mkv"))
        (folder / "extras").mkdir()
        (folder / "extras" / NAME).write_bytes(b"keep")
        self.stage(OTHER)
        (self.incoming / NAME).write_bytes(b"keep")
        (self.outside / NAME).write_bytes(b"keep")
        expected = [path for path in self.tree() if path not in (f"incoming/{JOB}/{NAME}", f"incoming/{JOB}/{CONTROL}")]
        self.assertEqual(len(expected), len(self.tree()) - 2)
        for _ in range(2):  # the second call finds nothing left to do
            self.assertIsNone(discard(self.incoming, row(JOB, NAME)))
            self.assertEqual(self.tree(), expected)
        self.assertTrue(folder.is_dir())

    def test_no_name_means_no_removal(self):
        self.stage()
        before = self.tree()
        discard(self.incoming, row(JOB, None))
        self.assertEqual(self.tree(), before)

    def test_missing_folder_or_file_is_already_done(self):
        discard(self.incoming, row(JOB, NAME))
        self.assertEqual(self.tree(), ["incoming", "outside"])
        for number, present in enumerate((NAME, CONTROL)):
            with self.subTest(present=present):
                job_id = f"01JH{number:022d}"
                folder = self.stage(job_id, names=(present, "keep.txt"))
                discard(self.incoming, row(job_id, NAME))
                self.assertEqual(sorted(path.name for path in folder.iterdir()), ["keep.txt"])

    def test_missing_incoming_is_a_fault_not_a_success(self):
        with self.assertRaises(FileNotFoundError):
            discard(self.base / "absent", row(JOB, NAME))

    def test_restart_finishes_an_interrupted_removal(self):
        path = self.base / "db"
        queue = Queue(path)
        job_id = queue.submit("synthetic source", submitter="fixture")
        queue.transition(job_id, "resolving")
        queue.prepare_dispatch(job_id, 7, name=NAME)
        folder = self.stage(job_id)
        real, calls = os.unlink, []

        def crash(entry, *, dir_fd=None):
            calls.append(entry)
            if len(calls) == 2:
                raise OSError(errno.EIO, "simulated crash")
            real(entry, dir_fd=dir_fd)

        with mock.patch.object(os, "unlink", crash):
            with self.assertRaises(OSError):
                discard(self.incoming, queue.get(job_id))
        self.assertEqual(calls, [NAME, CONTROL])  # data first
        self.assertEqual([path.name for path in folder.iterdir()], [CONTROL])

        restarted = Queue(path).get(job_id)
        with mock.patch.object(os, "rmdir", side_effect=OSError(errno.EIO, "simulated crash")):
            with self.assertRaises(OSError):
                discard(self.incoming, restarted)
        self.assertEqual(list(folder.iterdir()), [])  # both files gone, the empty folder left behind

        for _ in range(2):
            discard(self.incoming, Queue(path).get(job_id))
            self.assertEqual(self.tree(), ["db", "incoming", "outside"])

    def test_emptied_folder_is_removed_and_both_levels_synced(self):
        for number, names in enumerate(((NAME, CONTROL), (NAME,), ())):
            with self.subTest(names=names):
                job_id = f"01JM{number:022d}"
                folder = self.stage(job_id, names=names)
                with mock.patch.object(os, "fsync", wraps=os.fsync) as sync:
                    discard(self.incoming, row(job_id, NAME))
                self.assertFalse(folder.exists())
                self.assertEqual(sync.call_count, 2 if names else 1)  # the folder if it changed, then incoming
        self.assertEqual(self.tree(), ["incoming", "outside"])

    def test_folder_with_other_files_stays_without_syncing_incoming(self):
        folder = self.stage(names=(NAME, CONTROL, "keep.txt"))
        with mock.patch.object(os, "fsync", wraps=os.fsync) as sync:
            discard(self.incoming, row(JOB, NAME))
            self.assertEqual(sync.call_count, 1)
            discard(self.incoming, row(JOB, NAME))
            self.assertEqual(sync.call_count, 1)
        self.assertEqual([path.name for path in folder.iterdir()], ["keep.txt"])

    def test_unsafe_names_are_refused(self):
        self.stage()
        (self.incoming / NAME).write_bytes(b"keep")  # where "../video.mkv" would land
        names = ["../" + NAME, f"../{OTHER}/{NAME}", str(self.outside / NAME), "sub/" + NAME, "", ".", "..",
                 ".hidden", "-" + NAME, CONTROL, NAME + ".", NAME + " ", "x" * 201, "new\nline", NAME + "\n",
                 "tab\tname", "vidéo.mkv", "back\\slash", 5, 5.0, NAME.encode()]
        self.stage(OTHER)
        (self.outside / NAME).write_bytes(b"keep")
        for name in names:
            with self.subTest(name=name):
                self.assertRefused(row(JOB, name))
        self.assertRefused({"id": JOB, "transfer_name": "nul\0" + NAME})

    def test_unsafe_job_ids_are_refused(self):
        self.stage()
        (self.incoming / NAME).write_bytes(b"keep")  # id "."
        (self.base / NAME).write_bytes(b"keep")      # id ".."
        (self.outside / NAME).write_bytes(b"keep")
        for job_id in (".", "..", "", "../outside", str(self.outside), JOB + "/", JOB.lower(), JOB[:-1], JOB + "0",
                       "I" + JOB[1:], "L" + JOB[1:], "O" + JOB[1:], "U" + JOB[1:], JOB + "\n", None, 7, JOB.encode()):
            with self.subTest(job_id=job_id):
                self.assertRefused(row(job_id, NAME))
                self.assertRefused(row(job_id, None))  # a bad id is refused before the name is looked at

    def test_job_folder_must_be_a_real_directory(self):
        for name in (NAME, CONTROL):
            (self.outside / name).write_bytes(b"keep")
        (self.incoming / JOB).symlink_to(self.outside, target_is_directory=True)
        self.assertRefused(row(JOB, NAME))
        (self.incoming / OTHER).write_bytes(b"a file where the folder should be")
        self.assertRefused(row(OTHER, NAME))

    def test_symlinked_incoming_is_refused(self):
        self.stage()
        for name, target in (("link", self.incoming), ("dangling", self.base / "absent")):
            with self.subTest(root=name):
                link = self.base / name
                link.symlink_to(target, target_is_directory=True)
                before = self.tree()
                with self.assertRaises(Conflict):
                    discard(link, row(JOB, NAME))
                self.assertEqual(self.tree(), before)
        with self.assertRaises(Conflict):
            discard(self.incoming / JOB / NAME, row(JOB, NAME))  # a file is not a staging root
        discard(self.incoming, row(JOB, NAME))  # the real directory still works
        self.assertFalse((self.incoming / JOB).exists())

    def test_job_folder_on_another_mount_is_refused(self):
        # Tests cannot mount. A bind mount of the same filesystem keeps st_dev and changes only the
        # mount ID, so that is what the stand-in reports: incoming first, then the job folder.
        self.stage()
        before = self.tree()
        for ids in ((40, 41), (41, 40)):
            with self.subTest(mounts=ids):
                with mock.patch.object(staging, "_mount", side_effect=ids) as mount:
                    with self.assertRaises(Conflict):
                        discard(self.incoming, row(JOB, NAME))
                self.assertEqual(mount.call_count, 2)
                self.assertEqual(self.tree(), before)
        fds = []
        real = staging._mount
        with mock.patch.object(staging, "_mount", side_effect=lambda fd: fds.append(fd) or real(fd)):
            discard(self.incoming, row(JOB, NAME))  # the real IDs from /proc agree
        self.assertEqual(len(set(fds)), 2)  # two different descriptors: the folder and incoming
        self.assertFalse((self.incoming / JOB).exists())

    def test_one_unsafe_entry_blocks_both_removals(self):
        target = self.outside / "target"
        target.write_bytes(b"keep")

        def symlink(path):
            path.symlink_to(target)

        def dangling(path):
            path.symlink_to(self.outside / "absent")

        def hardlink(path):
            os.link(target, path)

        kinds = {"symlink": symlink, "dangling": dangling, "hardlink": hardlink,
                 "directory": Path.mkdir, "fifo": os.mkfifo}
        number = 0
        for kind, make in kinds.items():
            for hostile, honest in ((NAME, CONTROL), (CONTROL, NAME)):
                with self.subTest(kind=kind, hostile=hostile):
                    number += 1
                    job_id = f"01JK{number:022d}"
                    folder = self.stage(job_id, names=(honest,))
                    make(folder / hostile)
                    self.assertRefused(row(job_id, NAME))
                    self.assertEqual(target.read_bytes(), b"keep")
                    self.assertEqual((folder / honest).read_bytes(), b"partial")

    def test_another_device_is_refused(self):
        # Tests cannot mount, so a different device is reported through the stat calls instead.
        self.stage()
        fstat, lstat, seen = os.fstat, os.stat, []

        def folder_elsewhere(fd):
            seen.append(fd)
            return other_device(fstat(fd)) if len(seen) == 2 else fstat(fd)  # incoming first, then the job folder

        with mock.patch.object(os, "fstat", folder_elsewhere):
            with self.assertRaises(Conflict):
                discard(self.incoming, row(JOB, NAME))
        self.assertEqual(len(seen), 2)

        for hostile in (NAME, CONTROL):
            with self.subTest(entry=hostile):
                def entry_elsewhere(path, *, dir_fd=None, follow_symlinks=True, hostile=hostile):
                    info = lstat(path, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
                    return other_device(info) if path == hostile else info

                with mock.patch.object(os, "stat", entry_elsewhere):
                    with self.assertRaises(Conflict):
                        discard(self.incoming, row(JOB, NAME))
        self.assertEqual(sorted(path.name for path in (self.incoming / JOB).iterdir()), [NAME, CONTROL])


if __name__ == "__main__":
    unittest.main()
