"""Offline inventory tests on staged directories in a temporary folder.
All names and contents are synthetic; nothing outside the temporary folder is touched."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from media_inbox import inventory
from media_inbox.inventory import InventoryError, inventory as scan

MKV = b"\x1aE\xdf\xa3" + b"\x00" * 600   # EBML header, no real media
SRT = b"1\n00:00:01,000 --> 00:00:02,000\nsynthetic\n"
JOB = "01JTESTJOB0000000000000000"


class InventoryTestCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name)
        self.parent = self.tmp / "incoming"
        self.job = self.parent / JOB
        self.job.mkdir(parents=True)
        self.outside = self.tmp / "outside"
        self.outside.mkdir()
        self.secret = self.outside / "secret.mkv"
        self.secret.write_bytes(MKV)

    def stage(self, files):
        for name, data in files.items():
            path = self.job / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)

    def scan(self, **kwargs):
        return scan(self.parent, JOB, **kwargs)

    def roles(self, result):
        return {e.path: e.role for e in result.entries}

    def snapshot(self):
        found = {}
        for root, dirs, files in os.walk(self.tmp, followlinks=False):
            for name in dirs + files:
                path = Path(root, name)
                info = path.lstat()
                found[path] = (info.st_mode, info.st_ino, info.st_mtime_ns,
                               path.read_bytes() if path.is_file() and not path.is_symlink() else None)
        return found

    def assertNotOutside(self, result):
        outside = {p.stat().st_ino for p in self.outside.rglob("*")} | {self.outside.stat().st_ino}
        self.assertFalse({e.inode for e in result.entries if e.role != "rejected"} & outside)


class CleanJobTests(InventoryTestCase):
    def test_single_film_with_sidecars(self):
        self.stage({"Film.2012.mkv": MKV, "Film.2012.en.srt": SRT, "Film.2012.en.forced.srt": SRT,
                    "Film.2012.nfo": b"tt0000000"})
        result = self.scan()
        self.assertEqual((result.decision, result.reasons), ("proceed", ()))
        subs = {e.path: e.sidecar_of for e in result.entries if e.role == "subtitle"}
        self.assertEqual(subs, {"Film.2012.en.srt": "Film.2012.mkv", "Film.2012.en.forced.srt": "Film.2012.mkv"})
        self.assertEqual(self.roles(result)["Film.2012.nfo"], "info")
        video = next(e for e in result.entries if e.role == "video")
        self.assertEqual((video.parts, video.size), (("Film.2012.mkv",), len(MKV)))

    def test_season_pack(self):
        files = {f"Show.S01/Show.S01E0{n}.mkv": MKV for n in (1, 2, 3)}
        files |= {f"Show.S01/Show.S01E0{n}.en.srt": SRT for n in (1, 2)}
        files |= {"Show.S01/Sample/show.s01e01.mkv": MKV, "Show.S01/show-sample.mkv": MKV,
                  "Show.S01/poster.jpg": b"\xff\xd8\xff", "Show.S01/Show.nfo": b"x"}
        self.stage(files)
        result = self.scan()
        self.assertEqual(result.decision, "proceed")
        roles = self.roles(result)
        self.assertEqual(roles["Show.S01/Sample/show.s01e01.mkv"], "sample")
        self.assertEqual(roles["Show.S01/show-sample.mkv"], "sample")
        self.assertEqual(roles["Show.S01/poster.jpg"], "image")
        self.assertEqual(sorted(e.sidecar_of for e in result.entries if e.role == "subtitle"),
                         ["Show.S01/Show.S01E01.mkv", "Show.S01/Show.S01E02.mkv"])
        self.assertEqual(result.event["roles"], {"image": 1, "info": 1, "sample": 2, "subtitle": 2, "video": 3})

    def test_inventory_changes_nothing(self):
        self.stage({"Film.mkv": MKV, "Film.exe": b"MZ", "a.zip": b"PK\x03\x04"})
        os.symlink(self.secret, self.job / "link.mkv")
        before = self.snapshot()
        self.scan()
        self.assertEqual(self.snapshot(), before)


class GateTests(InventoryTestCase):
    def test_archives_go_to_review_intact(self):
        for name, data in [("pack.zip", b"PK\x03\x04"), ("pack.rar", b"x"), ("pack.r00", b"x"),
                           ("pack.part01.rar", b"x"), ("pack.7z.001", b"x"), ("pack.tar.gz", b"x"),
                           ("disc.iso", b"x"), ("Film.mkv", b"PK\x03\x04rest"), ("Film.mkv", b"Rar!\x1a\x07\x00"),
                           ("Film.mkv", b"7z\xbc\xaf\x27\x1c"), ("Film.mkv", b"\x00" * 257 + b"ustar\x0000")]:
            with self.subTest(name=name, head=data[:8]):
                for child in self.job.iterdir():
                    child.unlink()
                self.stage({"Real.mkv": MKV, name: data})
                result = self.scan()
                self.assertEqual((result.decision, result.reasons), ("review", ("archive",)))
                self.assertEqual((self.job / name).read_bytes(), data)

    def test_executables_and_lookalikes_quarantine(self):
        cases = {
            "setup.exe": b"x", "movie.mkv.exe": b"x", "movie.exe.": b"x", "movie.EXE": b"x",
            "ｍｏｖｉｅ．ｅｘｅ": b"x",                 # full-width look-alike
            "Film.mkv": b"MZ\x90\x00",               # Windows executable named as video
            "Film.mp4": b"\x7fELF\x02",              # ELF named as video
            "Film.en.srt": b"#!/bin/sh\n",           # script named as subtitle
            "watch.lnk": b"x", "Click here.url": b"[InternetShortcut]", "run.desktop": b"x",
            "install.sh": b"x", "codec.ps1": b"x", "app.apk": b"x",
        }
        for name, data in cases.items():
            with self.subTest(name=name):
                for child in self.job.iterdir():
                    child.unlink()
                self.stage({"Real.mkv": MKV, name: data})
                result = self.scan()
                self.assertEqual(result.decision, "quarantine")
                self.assertTrue(set(result.reasons) & {"executable", "shortcut"})

    def test_spoofed_names_quarantine(self):
        for name in ["movie‮kvm.exe", "movie‮mkv", "Film​.mkv", "﻿Film.mkv"]:
            with self.subTest(name=repr(name)):
                for child in self.job.iterdir():
                    child.unlink()
                self.stage({"Real.mkv": MKV, name: MKV})
                result = self.scan()
                self.assertEqual(result.decision, "quarantine")
                self.assertIn("spoof", result.reasons)
                self.assertTrue(all("‮" not in e.path and "​" not in e.path for e in result.entries))

    def test_mixed_pack_holds_every_file(self):
        files = {f"Show.S01E0{n}.mkv": MKV for n in (1, 2)} | {"Show.S01E01.en.srt": SRT, "codec/setup.exe": b"MZ",
                                                              "extras.zip": b"PK\x03\x04"}
        self.stage(files)
        result = self.scan()
        self.assertEqual((result.decision, result.reasons), ("quarantine", ("archive", "executable")))
        self.assertEqual(len(result.entries), 5)  # every file is retained in the record
        self.assertEqual(result.event, {
            "decision": "quarantine", "reasons": ["archive", "executable"],
            "roles": {"archive": 1, "executable": 1, "subtitle": 1, "video": 2},
            "files": 5, "bytes": 2 * len(MKV) + len(SRT) + 2 + 4,
        })
        self.assertNotIn("setup", repr(result.event))
        for name, data in files.items():
            self.assertEqual((self.job / name).read_bytes(), data)

    def test_review_reasons(self):
        cases = [
            ({"Film.mkа": MKV}, "unknown"),                       # Cyrillic letter in the extension
            ({"Film.mkv": MKV, "notes.pdf": b"%PDF"}, "unknown"),
            ({"Film.mkv": MKV, "Other.en.srt": SRT}, "unmatched"),
            ({"Film.mkv": MKV, "sub/Film.en.srt": SRT}, "unmatched"),  # sidecars match in the same folder
            ({"Film.nfo": b"x"}, "no-video"),
            ({}, "empty"),
            ({"Film\x07.mkv": MKV}, "name"),
            ({"Film\n.mkv": MKV}, "name"),
            ({os.fsdecode(b"Film\xff.mkv"): MKV}, "name"),
        ]
        for files, reason in cases:
            with self.subTest(files=list(files)):
                for child in sorted(self.job.rglob("*"), reverse=True):
                    child.rmdir() if child.is_dir() else child.unlink()
                self.stage(files)
                result = self.scan()
                self.assertEqual(result.decision, "review")
                self.assertIn(reason, result.reasons)


class NameTests(InventoryTestCase):
    def test_sanitise(self):
        for raw, expected in [
            ("../../etc/x.mkv", "etcx.mkv"),
            ("..\\..\\x.mkv", "x.mkv"),
            ("  .hidden   name\t.mkv  ", "hidden name.mkv"),
            ("Film\x00\x1b[31m.mkv", "Film[31m.mkv"),
            ("movie‮kvm.exe", "moviekvm.exe"),
            ("Café.mkv", "Café.mkv"),
            ("...", "file"),
            (os.fsdecode(b"bad\xff.mkv"), "bad.mkv"),
        ]:
            with self.subTest(raw=repr(raw)):
                self.assertEqual(inventory.sanitise(raw), expected)

    def test_byte_bound(self):
        long = "é" * 120 + ".mkv"                       # 244 bytes on disk
        self.stage({long: MKV})
        result = self.scan()
        path = result.entries[0].path
        self.assertLessEqual(len(path.encode()), inventory.NAME_BYTES)
        self.assertTrue(path.endswith("é.mkv"))
        self.assertEqual(result.entries[0].parts, (long,))
        self.assertLessEqual(len(inventory.sanitise("x" * 300 + ".mkv").encode()), 180)
        self.assertLessEqual(len(inventory.sanitise("あ" * 300).encode()), 180)

    def test_unsafe_job_names(self):
        for job in ["", ".", "..", "../outside", "a/b", "a\\b", "job\x00", "job‮"]:
            with self.subTest(job=repr(job)), self.assertRaisesRegex(InventoryError, "^job$"):
                scan(self.parent, job)

    def test_job_must_be_a_real_directory(self):
        os.symlink(self.outside, self.parent / "linked")
        with self.assertRaisesRegex(InventoryError, "^job$"):
            scan(self.parent, "linked")
        with self.assertRaisesRegex(InventoryError, "^job$"):
            scan(self.parent, "missing")
        with self.assertRaisesRegex(InventoryError, "^parent$"):
            scan(self.tmp / "absent", JOB)


class ContainmentTests(InventoryTestCase):
    def test_symlinks_are_not_followed(self):
        self.stage({"Film.mkv": MKV})
        (self.outside / "tool.exe").write_bytes(b"MZ")
        os.symlink(self.secret, self.job / "link.mkv")
        os.symlink(self.outside, self.job / "dir")
        os.symlink("../../outside/secret.mkv", self.job / "relative.mkv")
        os.symlink("/nonexistent/x", self.job / "dangling.mkv")
        result = self.scan()
        self.assertEqual((result.decision, result.reasons), ("quarantine", ("symlink",)))
        rejected = {e.path for e in result.entries if e.role == "rejected"}
        self.assertEqual(rejected, {"link.mkv", "dir", "relative.mkv", "dangling.mkv"})
        self.assertNotOutside(result)
        self.assertNotIn("executable", result.reasons)  # nothing behind the link was read

    def test_hard_link_alias(self):
        self.stage({"Film.mkv": MKV})
        os.link(self.secret, self.job / "alias.mkv")
        result = self.scan()
        self.assertEqual((result.decision, result.reasons), ("quarantine", ("hardlink",)))
        self.assertEqual(self.roles(result)["alias.mkv"], "rejected")
        self.assertNotOutside(result)

    def test_special_files(self):
        self.stage({"Film.mkv": MKV})
        os.mkfifo(self.job / "pipe.mkv")
        result = self.scan()  # O_NONBLOCK: never blocks on the FIFO
        self.assertEqual((result.decision, result.reasons), ("quarantine", ("special",)))

    def test_limits(self):
        self.stage({f"Show.S01E{n:02}.mkv": MKV for n in range(1, 6)})
        self.assertIn("limit", self.scan(max_entries=3).reasons)
        self.stage({"a/b/c/Deep.mkv": MKV})
        self.assertIn("limit", self.scan(max_depth=2).reasons)
        self.assertEqual(self.scan().decision, "proceed")


class RaceTests(InventoryTestCase):
    """Swap an entry between listing and opening; the walk must not read the new object."""

    def swap_before_open(self, target, action):
        real = inventory._open
        opened = []

        def racing(name, flags, dir_fd):
            if name == target and not opened:
                opened.append(name)
                action()
            return real(name, flags, dir_fd)
        return mock.patch.object(inventory, "_open", side_effect=racing)

    def test_directory_swapped_for_symlink(self):
        self.stage({"Film.mkv": MKV, "extras/Making.mkv": MKV})
        (self.outside / "tool.exe").write_bytes(b"MZ")

        def swap():
            os.rename(self.job / "extras", self.tmp / "moved")
            os.symlink(self.outside, self.job / "extras")
        with self.swap_before_open("extras", swap):
            result = self.scan()
        self.assertEqual(result.decision, "quarantine")
        self.assertIn("race", result.reasons)
        self.assertNotIn("executable", result.reasons)
        self.assertNotOutside(result)

    def test_directory_swapped_for_outside_directory(self):
        self.stage({"Film.mkv": MKV, "extras/Making.mkv": MKV})
        (self.outside / "tool.exe").write_bytes(b"MZ")

        def swap():
            os.rename(self.job / "extras", self.tmp / "moved")
            os.rename(self.outside, self.job / "extras")
        with self.swap_before_open("extras", swap):
            result = self.scan()
        self.assertIn("race", result.reasons)
        self.assertNotIn("executable", result.reasons)  # opened, inode differs, never listed
        self.assertFalse(any(e.parts[:1] == ("extras",) and e.role != "rejected" for e in result.entries))

    def test_file_swapped_for_symlink_or_alias(self):
        for label, replace in [
            ("symlink", lambda p: os.symlink(self.secret, p)),
            ("hardlink", lambda p: os.link(self.secret, p)),
            ("fifo", lambda p: os.mkfifo(p)),
        ]:
            with self.subTest(label=label):
                for child in self.job.iterdir():
                    child.unlink()
                self.stage({"Film.mkv": MKV, "Other.mkv": MKV})
                path = self.job / "Other.mkv"
                # Move the listed file away instead of unlinking it: its inode stays allocated, so the
                # replacement cannot be given the same number and pass for the listed entry.
                aside = self.tmp / f"listed-{label}"
                with self.swap_before_open("Other.mkv", lambda: (os.rename(path, aside), replace(path))):
                    result = self.scan()
                self.assertEqual(result.decision, "quarantine")
                self.assertIn("race", result.reasons)
                self.assertNotOutside(result)


if __name__ == "__main__":
    unittest.main()
