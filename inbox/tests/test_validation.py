"""Offline validation tests, including which check detects which kind of truncation. Every clip
is generated with FFmpeg's lavfi sources into a temporary folder; nothing is fetched and no real
media is used.

Truncation record (FFmpeg n9.1, measured while writing these tests):
- MP4 with `moov` at the end, cut: ffprobe fails, so it is detected without a reference.
- MKV cut or with a damaged tail or head: ffprobe still passes (the header keeps the full
  duration) and ffmpeg exits 0; only its stderr ("File ended prematurely", "Truncating packet",
  EBML errors) shows it, so a clean head/tail read must also leave stderr empty.
- MPEG-TS cut or with a garbage tail: ffprobe, head and tail all pass. Only the provider size
  or hash detects it. A passing probe is not a full integrity guarantee.
"""

import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from media_inbox import inventory, validation

TOOLS = shutil.which("ffmpeg") and shutil.which("ffprobe")
JOB = "01JVALIDATIONTESTJOB000000"
NETWORK = re.compile(r"^(https?|tcp|udp|rtmp\w*|rtsp|ftp|tls|srt|unix|sftp|gopher)s?:", re.IGNORECASE)


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-v", "error", "-y", *args],
                   check=True, stdin=subprocess.DEVNULL, timeout=60)


def clip(path, seconds=4, video="mpeg4", audio="aac", source="testsrc2=size=160x90:rate=25"):
    args = ["-f", "lavfi", "-i", f"{source}:duration={seconds}"]
    if audio:
        args += ["-f", "lavfi", "-i", f"sine=duration={seconds}", "-c:a", audio, "-shortest"]
    ffmpeg(*args, "-c:v", video, str(path))


def digest(path, name="sha256"):
    return hashlib.new(name, Path(path).read_bytes()).hexdigest()


def cut(source, target, fraction):
    data = Path(source).read_bytes()
    Path(target).write_bytes(data[: int(len(data) * fraction)])


def damage(source, target, offset, length):
    data = bytearray(Path(source).read_bytes())
    start = offset if offset >= 0 else len(data) + offset
    data[start:start + length] = os.urandom(len(data[start:start + length]))
    Path(target).write_bytes(bytes(data))


@unittest.skipUnless(TOOLS, "ffmpeg and ffprobe are required (the inbox test image installs them)")
class ValidationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp_dir = tempfile.TemporaryDirectory()
        tmp = Path(cls.tmp_dir.name)
        cls.parent = tmp / "incoming"
        cls.job = cls.parent / JOB
        cls.job.mkdir(parents=True)
        j = cls.job
        clip(j / "valid.mkv")
        clip(j / "valid.mp4")
        clip(j / "valid.ts", video="mpeg2video", audio="mp2")
        clip(j / "long.mkv", seconds=601, audio=None, source="color=black:size=16x16:rate=1")
        ffmpeg("-f", "lavfi", "-i", "sine=duration=2", "-c:a", "aac", str(j / "audio-only.mkv"))
        ffmpeg("-f", "lavfi", "-i", "sine=duration=2", "-f", "lavfi", "-i", "color=red:size=32x32:duration=1",
               "-map", "0", "-map", "1", "-c:a", "aac", "-c:v", "png", "-frames:v", "1",
               "-disposition:v:0", "attached_pic", str(j / "cover-only.mp4"))
        shutil.copyfile(j / "valid.mkv", j / "-i evil:name.mkv")       # option and protocol look-alike
        shutil.copyfile(j / "valid.mp4", j / "mp4-inside.mkv")
        shutil.copyfile(j / "valid.ts", j / "ts-inside.mp4")
        cut(j / "valid.mp4", j / "cut.mp4", 0.5)
        cut(j / "valid.mkv", j / "cut.mkv", 0.5)
        cut(j / "valid.mkv", j / "cut90.mkv", 0.9)
        cut(j / "valid.ts", j / "cut.ts", 0.5)
        # Sound that runs on after the last picture, as in many film releases, and one with hardly any picture.
        for name, seconds in (("sound-runs-on.mkv", 40), ("sound-runs-on.mp4", 40), ("mostly-sound.mkv", 20)):
            ffmpeg("-f", "lavfi", "-i", f"testsrc2=size=160x90:rate=10:duration={seconds}",
                   "-f", "lavfi", "-i", "sine=duration=44", "-c:v", "mpeg4", "-c:a", "aac", str(j / name))
        cut(j / "sound-runs-on.mkv", j / "sound-runs-on-cut.mkv", 0.8)
        damage(j / "valid.mkv", j / "tail-damaged.mkv", -40000, 40000)
        damage(j / "valid.ts", j / "tail-damaged.ts", -60000, 60000)
        damage(j / "valid.mkv", j / "head-damaged.mkv", 8192, 60000)

        cls.fifo = tmp / "outside" / "sentinel.ts"          # outside the job: a reference must not reach it
        cls.fifo.parent.mkdir()
        os.mkfifo(cls.fifo)
        (j / "hls.mkv").write_text(
            f"#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2.0,\n{cls.fifo}\n#EXTINF:2.0,\nfile:{cls.fifo}\n#EXT-X-ENDLIST\n")
        (j / "concat.mkv").write_text(f"ffconcat version 1.0\nfile '{cls.fifo}'\nfile 'file:{cls.fifo}'\n")

        result = inventory.inventory(cls.parent, JOB)
        cls.entries = {e.parts[-1]: e for e in result.entries}
        cls.originals = {
            "valid.mkv": j / "valid.mkv", "valid.mp4": j / "valid.mp4", "valid.ts": j / "valid.ts",
        }

    @classmethod
    def tearDownClass(cls):
        cls.tmp_dir.cleanup()

    def validate(self, name, *, fd=None, **kwargs):
        """Validate one fixture through a caller-owned read-only fd and check that the source,
        the fd and the job folder are left exactly as they were."""
        path = self.job / name
        kwargs.setdefault("expected_size", path.stat().st_size)
        before = (digest(path), sorted(p.name for p in self.job.iterdir()))
        own = fd is None
        if own:
            fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
        try:
            result = validation.validate(fd, self.entries[name], **kwargs)
            os.fstat(fd)  # still open: the caller keeps ownership
        finally:
            if own:
                os.close(fd)
        self.assertEqual((digest(path), sorted(p.name for p in self.job.iterdir())), before)
        return result

    def assertReason(self, expected, name, **kwargs):
        result = self.validate(name, **kwargs)
        if isinstance(expected, set):
            self.assertIn(result.reason, expected)
        else:
            self.assertEqual(result.reason, expected)
        return result

    # Success

    def test_valid_short_clips(self):
        for name in ("valid.mkv", "valid.mp4", "valid.ts", "-i evil:name.mkv"):
            with self.subTest(name=name):
                result = self.assertReason(None, name)
                self.assertEqual(result.sha256, digest(self.job / name))
                self.assertAlmostEqual(result.duration, 4.0, delta=0.25)

    def test_video_without_audio(self):
        result = self.assertReason(None, "long.mkv", category="movie")
        self.assertAlmostEqual(result.duration, 601.0, delta=1.0)

    # Size comes before any probe

    def test_size(self):
        size = (self.job / "valid.mkv").stat().st_size
        self.assertReason("size", "valid.mkv", expected_size=size + 1)
        self.assertReason("size", "valid.mkv", expected_size=size - 1)
        self.assertReason("unverified-size", "valid.mkv", expected_size=None)

    # Truncation: which check detects which cut

    def test_truncation_with_the_expected_size(self):
        for name, original in [("cut.mp4", "valid.mp4"), ("cut.mkv", "valid.mkv"), ("cut90.mkv", "valid.mkv"),
                               ("cut.ts", "valid.ts")]:
            with self.subTest(name=name):
                self.assertReason("size", name, expected_size=self.originals[original].stat().st_size)

    def test_truncation_without_reference(self):
        self.assertReason("probe", "cut.mp4")                    # moov atom not found
        self.assertReason({"head", "tail"}, "cut.mkv")           # stderr only: "File ended prematurely"
        self.assertReason({"head", "tail"}, "cut90.mkv")
        # Known limitation: a cut transport stream is a valid shorter stream.
        self.assertReason(None, "cut.ts")

    def test_sound_that_outlasts_the_picture_is_not_a_damaged_end(self):
        for name in ("sound-runs-on.mkv", "sound-runs-on.mp4"):
            with self.subTest(name=name):
                result = self.assertReason(None, name)
                self.assertGreater(result.duration, 43)          # the container's: its longest track

    def test_a_cut_file_whose_sound_ran_on_is_still_held(self):
        self.assertReason({"head", "tail"}, "sound-runs-on-cut.mkv")

    def test_a_picture_far_shorter_than_the_file_is_held(self):
        result = self.assertReason("tail", "mostly-sound.mkv")
        self.assertEqual(result.sha256, digest(self.job / "mostly-sound.mkv"))  # read whole: the owner may add it

    def test_the_length_of_the_picture(self):
        def picture(duration=100.0, **video):
            return validation._picture(video, duration)
        self.assertEqual(picture(duration=8797.76, tags={"DURATION": "02:26:12.431000000"}), 8772.431)
        self.assertEqual(picture(tags={"DURATION-eng": "00:01:35.500000000"}), 95.5)
        self.assertEqual(picture(duration=100.0, tags={"DURATION": "N/A"}), 100.0)
        self.assertEqual(validation._picture({"duration": "96.000000"}, 100.0), 96.0)
        for text in ("", "nan", "inf", "-5", "0", "00:00:10.0", "00:02:00.0", "1:35", "a:b:c", "1:2:3:4", None):
            with self.subTest(text=text):  # not a length, longer than the file, or far too short
                self.assertEqual(picture(tags={"DURATION": text}), 100.0)

    def test_damaged_tail_same_size(self):
        self.assertReason({"head", "tail"}, "tail-damaged.mkv")
        damaged = self.assertReason(None, "tail-damaged.ts")     # limitation: only a hash tells it apart
        self.assertNotEqual(damaged.sha256, digest(self.job / "valid.ts"))

    def test_damaged_head(self):
        self.assertReason({"probe", "head"}, "head-damaged.mkv")

    # Streams and container

    def test_streams(self):
        self.assertReason("stream", "audio-only.mkv")
        self.assertReason("stream", "cover-only.mp4")            # attached picture is not a video

    def test_container_must_match_extension(self):
        self.assertReason("container", "mp4-inside.mkv")
        self.assertReason("container", "ts-inside.mp4")

    # Samples

    def test_samples(self):
        self.assertReason(None, "valid.mkv", category="video")   # short clips are fine as videos
        self.assertReason("sample", "valid.mkv", category="movie")   # a movie under 600 s
        size = (self.job / "long.mkv").stat().st_size
        self.assertReason(None, "long.mkv", category="movie", largest_size=size)
        self.assertReason("sample", "long.mkv", category="movie", largest_size=size * 100)  # under 5 %

    # Playlists and external references

    def test_playlists_never_open_references(self):
        for name in ("hls.mkv", "concat.mkv"):
            with self.subTest(name=name):
                reached = threading.Event()
                finished = threading.Event()

                def watch():
                    fd = os.open(self.fifo, os.O_WRONLY)   # returns only once someone opens it to read
                    if not finished.is_set():
                        reached.set()
                    os.close(fd)
                watcher = threading.Thread(target=watch, daemon=True)
                watcher.start()
                try:
                    result = self.validate(name, timeout=20)
                finally:
                    finished.set()
                    release = os.open(self.fifo, os.O_RDONLY | os.O_NONBLOCK)
                    watcher.join(5)
                    os.close(release)
                self.assertFalse(reached.is_set(), "validation opened a reference outside the job")
                self.assertIn(result.reason, {"probe", "container", "stream"})

    # Subprocesses: argument lists, no shell, local only, bounded

    def test_subprocesses_are_local_argument_lists(self):
        real = subprocess.Popen
        calls = []

        def record(args, *rest, **kwargs):
            calls.append((args, kwargs))
            return real(args, *rest, **kwargs)
        with mock.patch("subprocess.Popen", side_effect=record):
            for name in ("valid.mkv", "hls.mkv", "cut.mkv"):
                self.validate(name, timeout=20)
        self.assertTrue(calls, "no subprocess recorded")
        for args, kwargs in calls:
            with self.subTest(args=args):
                self.assertNotIsInstance(args, (str, bytes))
                self.assertFalse(kwargs.get("shell"))
                self.assertIn(Path(str(args[0])).name, {"ffprobe", "ffmpeg"})
                self.assertFalse([a for a in map(str, args) if NETWORK.match(a)])
                self.assertFalse([a for a in map(str, args) if str(self.fifo) in a])

    def test_timeout(self):
        real = subprocess.Popen
        children = []

        def hang(args, *rest, **kwargs):
            child = real([sys.executable, "-c", "import time; time.sleep(60)"], *rest, **kwargs)
            children.append(child)
            return child
        start = time.monotonic()
        with mock.patch("subprocess.Popen", side_effect=hang):
            result = self.validate("valid.mkv", timeout=1)
        self.assertEqual(result.reason, "timeout")
        self.assertLess(time.monotonic() - start, 15)
        self.assertTrue(children)
        for child in children:
            self.assertIsNotNone(child.poll(), "a timed-out child was left running")

    # The fd must still be the inventoried file

    def test_changed(self):
        fd = os.open(self.job / "valid.mp4", os.O_RDONLY | os.O_CLOEXEC)
        try:
            self.assertReason("changed", "valid.mkv", fd=fd)
        finally:
            os.close(fd)

    def test_unreadable(self):
        fd = os.open(self.job / "valid.mkv", os.O_WRONLY | os.O_CLOEXEC)   # same inode, cannot be read
        try:
            self.assertReason("unreadable", "valid.mkv", fd=fd)
        finally:
            os.close(fd)


if __name__ == "__main__":
    unittest.main()
