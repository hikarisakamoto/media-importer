"""Offline egress-proof tests. The proof folder is a temporary directory, the owner the test's own
user, the read-only mount a synthetic statvfs answer, the clock a fixed value and PID 1's stat line
a file. Nothing touches /run/media-egress or a network."""

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from media_inbox import egress

NOW = 1_800_000_000
TICKS = 123456
# Field 2 holds spaces and parentheses; field 22 is the start time.
STAT = "1 (in) box (x) S 0 1 1 0 -1 4194560 91 0 0 0 5 3 0 0 20 0 1 0 {ticks} 1000 200 18446744073709551615 0 0\n"


class EgressTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.folder = self.base / "media-egress"
        self.folder.mkdir(mode=0o755)
        self.folder.chmod(0o755)
        self.namespace = self.base / "net"  # stands for /proc/self/ns/net: any inode will do
        self.namespace.write_bytes(b"")
        self.inode = self.namespace.stat().st_ino
        self.stat = self.base / "stat"  # stands for /proc/1/stat
        self.stat.write_text(STAT.format(ticks=TICKS))
        self.flag = os.ST_RDONLY | os.ST_NOSUID
        self.now = NOW
        for patcher in (
            mock.patch.object(egress, "DIRECTORY", str(self.folder)),
            mock.patch.object(egress, "NAMESPACE", str(self.namespace)),
            mock.patch.object(egress, "STAT", str(self.stat)),
            mock.patch.object(egress, "OWNER", os.geteuid()),
            mock.patch.object(os, "fstatvfs", side_effect=lambda fd: SimpleNamespace(f_flag=self.flag)),
            mock.patch.object(egress.time, "time", side_effect=lambda: self.now + 0.9),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def proof(self, text=None, name="inbox", mode=0o644):
        path = self.folder / name
        if path.is_symlink() or path.exists():
            path.unlink()
        data = f"{NOW} {self.inode} {TICKS}\n" if text is None else text
        path.write_bytes(data if isinstance(data, bytes) else data.encode())
        path.chmod(mode)
        return path

    def test_fresh_proof_for_this_namespace(self):
        self.proof()
        self.assertIs(egress.verified(), True)

    def test_drop_requires_both_leases_and_positive_controls(self):
        self.proof()
        connect = mock.Mock()
        self.assertFalse(egress.enforced(connect=connect))
        connect.assert_not_called()
        self.proof(f"{NOW} {self.inode + 1} {TICKS + 7}\n", name="aria2")
        ok = mock.MagicMock()
        for attempts, allowed in (([ok, TimeoutError()], True), ([ok, ok], False),
                                  ([ok, ConnectionRefusedError()], False), ([TimeoutError()], False),
                                  ([ConnectionRefusedError()], False)):
            connect.side_effect = attempts
            self.assertIs(egress.enforced(connect=connect), allowed)
        for name, line in (("own-namespace", None), ("old-format", f"{NOW} {self.inode + 1}\n"),
                           ("zero-ticks", f"{NOW} {self.inode + 1} 0\n"),
                           ("padded-ticks", f"{NOW} {self.inode + 1} 07\n")):
            with self.subTest(engine=name):
                connect.side_effect = [ok, TimeoutError()]
                self.proof(line, name="aria2")
                self.assertFalse(egress.enforced(connect=connect))
        self.proof(f"{NOW} {self.inode + 1} {TICKS}\n", name="aria2")  # the engine's ticks may equal ours
        connect.side_effect = [ok, TimeoutError()]
        self.assertTrue(egress.enforced(connect=connect))

    def test_stale_start_is_refused(self):
        # Same namespace inode, fresh epoch, but written for an earlier PID 1: a recreated container.
        for ticks in (TICKS - 1, TICKS + 1, 1):
            with self.subTest(ticks=ticks):
                self.proof(f"{NOW} {self.inode} {ticks}\n")
                self.assertIs(egress.verified(), False)
        self.proof()
        self.assertIs(egress.verified(), True)
        self.stat.write_text(STAT.format(ticks=TICKS + 500))  # this container restarted
        self.assertIs(egress.verified(), False)

    def test_old_two_field_format_is_refused(self):
        self.proof(f"{NOW} {self.inode}\n")
        self.assertIs(egress.verified(), False)

    def test_start_ticks_reads_field_22(self):
        self.assertEqual(egress.start_ticks(), TICKS)
        self.assertIs(type(egress.start_ticks()), int)
        self.stat.write_text(f"1 (sh) S 0 1 1 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 {2 ** 64 - 1} 0\n")
        self.assertEqual(egress.start_ticks(), 2 ** 64 - 1)
        with mock.patch.object(egress, "STAT", "/proc/1/stat"):
            self.assertGreater(egress.start_ticks(), 0)
            self.proof(f"{NOW} {self.inode} {egress.start_ticks()}\n")
            self.assertIs(egress.verified(), True)

    def test_unreadable_start_fails_closed(self):
        self.proof()
        good = STAT.format(ticks=TICKS)
        lines = {
            "empty": "", "no-paren": good.replace("(", "").replace(")", ""), "short": "1 (sh) S 0 1 1\n",
            "zero": STAT.format(ticks=0), "padded": STAT.format(ticks=f"0{TICKS}"),
            "negative": STAT.format(ticks=-TICKS), "word": STAT.format(ticks="soon"),
            "too-long": STAT.format(ticks="9" * 21), "paren-after": good.replace(" 1000 ", " 1000) "),
        }
        for name, line in lines.items():
            with self.subTest(stat=name):
                self.stat.write_text(line)
                self.assertRaises(ValueError, egress.start_ticks)
                self.assertIs(egress.verified(), False)
        self.stat.unlink()
        self.assertRaises(OSError, egress.start_ticks)
        self.assertIs(egress.verified(), False)
        self.stat.write_text(good)
        self.assertIs(egress.verified(), True)

    def test_defaults_name_the_inbox_proof(self):
        mock.patch.stopall()
        self.assertEqual((egress.DIRECTORY, egress.NAME, egress.NAMESPACE, egress.STAT, egress.OWNER,
                          egress.MAX_AGE), ("/run/media-egress", "inbox", "/proc/self/ns/net", "/proc/1/stat", 0, 30))

    def test_real_namespace_inode_is_read(self):
        with mock.patch.object(egress, "NAMESPACE", "/proc/self/ns/net"):
            self.proof(f"{NOW} {os.stat('/proc/self/ns/net').st_ino} {TICKS}\n")
            self.assertIs(egress.verified(), True)
            self.proof(f"{NOW} {self.inode} {TICKS}\n")
            self.assertIs(egress.verified(), False)

    def test_age_boundaries(self):
        self.proof()
        for age, expected in ((-1, False), (0, True), (1, True), (30, True), (31, False), (86400, False)):
            with self.subTest(age=age):
                self.now = NOW + age
                self.assertIs(egress.verified(), expected)

    def test_other_namespace_is_refused(self):
        other = self.base / "other"
        other.write_bytes(b"")
        self.proof(f"{NOW} {other.stat().st_ino} {TICKS}\n")
        self.assertIs(egress.verified(), False)
        self.proof(f"{NOW} {self.inode + 1} {TICKS}\n")
        self.assertIs(egress.verified(), False)
        self.proof()
        self.namespace.unlink()  # the namespace cannot be read
        self.assertIs(egress.verified(), False)

    def test_only_the_inbox_file_counts(self):
        self.proof(name="aria2")
        self.proof(name="verified-at")
        self.assertIs(egress.verified(), False)
        self.proof()
        self.assertIs(egress.verified(), True)

    def test_malformed_lines_are_refused(self):
        pair, tail = f"{NOW} {self.inode}", f" {TICKS}\n"
        good = pair + f" {TICKS}"
        lines = {
            "empty": "", "only-lf": "\n", "no-lf": good, "crlf": good + "\r\n", "two-lf": good + "\n\n",
            "two-lines": good + "\n" + good + "\n", "leading-space": " " + good + "\n",
            "trailing-space": good + " \n", "two-spaces": f"{NOW}  {self.inode}" + tail,
            "tab": f"{NOW}\t{self.inode}" + tail, "ticks-tab": pair + f"\t{TICKS}\n",
            "ticks-two-spaces": pair + f"  {TICKS}\n",
            "no-inode": f"{NOW}\n", "no-epoch": f" {self.inode}" + tail, "no-ticks": pair + "\n",
            "empty-ticks": pair + " \n", "fourth-field": good + " 1\n",
            "nine-digits": f"{NOW // 10} {self.inode}" + tail, "eleven-digits": f"{NOW}0 {self.inode}" + tail,
            "zero-padded-epoch": f"0{NOW // 10} {self.inode}" + tail, "zero-inode": f"{NOW} 0" + tail,
            "padded-inode": f"{NOW} 0{self.inode}" + tail, "signed-inode": f"{NOW} +{self.inode}" + tail,
            "negative-epoch": f"-{NOW // 10} {self.inode}" + tail, "hex-inode": f"{NOW} 0x{self.inode:x}" + tail,
            "float-epoch": f"{NOW}.0 {self.inode}" + tail, "other-digits": f"{NOW} ٤٢".encode() + tail.encode(),
            "nul": good + "\0\n", "long-inode": f"{NOW} {'9' * 21}" + tail,
            "zero-ticks": pair + " 0\n", "padded-ticks": pair + f" 0{TICKS}\n", "signed-ticks": pair + f" +{TICKS}\n",
            "negative-ticks": pair + f" -{TICKS}\n", "hex-ticks": pair + f" 0x{TICKS:x}\n",
            "float-ticks": pair + f" {TICKS}.0\n", "long-ticks": pair + f" {'9' * 21}\n",
            "oversized": good + "\n" + "#" * 64,
        }
        for name, text in lines.items():
            with self.subTest(line=name):
                self.proof(text)
                self.assertIs(egress.verified(), False)
        self.proof()
        self.assertIs(egress.verified(), True)

    def test_file_must_be_regular_with_mode_0644(self):
        elsewhere = self.base / "elsewhere"
        elsewhere.write_text(f"{NOW} {self.inode} {TICKS}\n")
        elsewhere.chmod(0o644)
        path = self.folder / "inbox"

        self.assertIs(egress.verified(), False)  # missing
        path.symlink_to(elsewhere)
        self.assertIs(egress.verified(), False)
        path.unlink()
        path.mkdir()
        self.assertIs(egress.verified(), False)
        path.rmdir()
        os.mkfifo(path, 0o644)
        self.assertIs(egress.verified(), False)  # and it did not block on the pipe
        path.unlink()
        for mode in (0o600, 0o640, 0o664, 0o666, 0o755, 0o444, 0o4644):
            with self.subTest(mode=oct(mode)):
                self.proof(mode=mode)
                self.assertIs(egress.verified(), False)
        self.proof()
        self.assertIs(egress.verified(), True)

    def test_owner_must_match(self):
        self.proof()
        with mock.patch.object(egress, "OWNER", os.geteuid() + 1):
            self.assertIs(egress.verified(), False)

    @unittest.skipIf(os.geteuid() == 0, "root's own files are root-owned")
    def test_unprivileged_writer_cannot_satisfy_the_real_owner(self):
        self.proof()
        with mock.patch.object(egress, "OWNER", 0):
            self.assertIs(egress.verified(), False)

    def test_folder_must_be_read_only_and_closed_to_other_writers(self):
        self.proof()
        self.flag = os.ST_NOSUID  # mounted read-write
        self.assertIs(egress.verified(), False)
        self.flag = os.ST_RDONLY
        for mode in (0o775, 0o757, 0o777, 0o1777):
            with self.subTest(mode=oct(mode)):
                self.folder.chmod(mode)
                self.assertIs(egress.verified(), False)
        self.folder.chmod(0o755)
        self.assertIs(egress.verified(), True)

    def test_folder_must_be_a_real_directory(self):
        self.proof()
        link = self.base / "link"
        link.symlink_to(self.folder, target_is_directory=True)
        for name, path in (("symlink", link), ("absent", self.base / "absent"), ("file", self.folder / "inbox")):
            with self.subTest(folder=name), mock.patch.object(egress, "DIRECTORY", str(path)):
                self.assertIs(egress.verified(), False)

    def test_faults_fail_closed(self):
        self.proof()
        for name, target in (("fstatvfs", "fstatvfs"), ("read", "read"), ("fstat", "fstat")):
            with self.subTest(fault=name), mock.patch.object(os, target, side_effect=OSError(5, "synthetic")):
                self.assertIs(egress.verified(), False)
        self.assertIs(egress.verified(), True)


if __name__ == "__main__":
    unittest.main()
