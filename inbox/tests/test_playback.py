"""The report of what is being played: read only from the host's root, only while fresh, and otherwise
"not known". The folder and clock are synthetic; the file checks themselves are test_egress.py's."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from media_inbox import egress, playback

NOW = 1_700_000_000
FILM = "North Wind (2012)/North Wind (2012).mkv"


class Report(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.folder.chmod(0o755)
        self.flag, self.now = os.ST_RDONLY, NOW
        for patcher in (
            mock.patch.object(playback, "DIRECTORY", str(self.folder)),
            mock.patch.object(egress, "OWNER", os.geteuid()),
            mock.patch.object(os, "fstatvfs", side_effect=lambda fd: SimpleNamespace(f_flag=self.flag)),
            mock.patch.object(playback.time, "time", side_effect=lambda: self.now),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, data, mode=0o644):
        path = self.folder / playback.NAME
        path.write_text(data if isinstance(data, str) else json.dumps(data))
        path.chmod(mode)

    def report(self, active=()):
        self.write({"version": 1, "at": NOW, "active": list(active)})

    def test_a_fresh_report_answers_for_each_file(self):
        self.report([FILM])
        self.assertEqual(playback.status(FILM), {"active": True})
        self.assertEqual(playback.status("Other/Other.mkv"), {"active": False})
        self.report()
        self.assertEqual(playback.status(FILM), {"active": False})

    def test_no_report_is_not_known(self):
        self.assertEqual(playback.status(FILM), {})
        with mock.patch.object(playback, "DIRECTORY", str(self.folder / "absent")):
            self.assertEqual(playback.status(FILM), {})

    def test_age(self):
        self.report()
        for age, known in ((-1, False), (0, True), (playback.MAX_AGE, True), (playback.MAX_AGE + 1, False)):
            with self.subTest(age=age):
                self.now = NOW + age
                self.assertEqual(playback.status(FILM), {"active": False} if known else {})

    def test_anything_malformed_is_not_known(self):
        for text in ("", "{", "null", "[]", "[" * 20_000, '{"version":1,"at":NaN,"active":[]}'):
            with self.subTest(text=text[:40]):
                self.write(text)
                self.assertEqual(playback.status(FILM), {})
        for changes in ({"version": 2}, {"version": True}, {"at": str(NOW)}, {"at": None}, {"at": True},
                        {"active": None}, {"active": FILM}, {"active": {}}, {"active": [1]}):
            with self.subTest(changes=changes):
                self.write({"version": 1, "at": NOW, "active": [], **changes})
                self.assertEqual(playback.status(FILM), {})
        self.report(["x" * playback.MAX_BYTES])
        self.assertEqual(playback.status(FILM), {})

    def test_only_the_hosts_root_is_believed(self):
        self.report()
        self.flag = 0  # mounted read-write
        self.assertEqual(playback.status(FILM), {})
        self.flag = os.ST_RDONLY
        with mock.patch.object(egress, "OWNER", os.geteuid() + 1):
            self.assertEqual(playback.status(FILM), {})
        self.write({"version": 1, "at": NOW, "active": []}, mode=0o664)
        self.assertEqual(playback.status(FILM), {})


if __name__ == "__main__":
    unittest.main()
