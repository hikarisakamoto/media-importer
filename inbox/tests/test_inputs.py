import json
import os
import tempfile
import unittest
from pathlib import Path

from media_inbox.db import Queue
from media_inbox.inputs import Inputs, Resubmit, job_html, log_line


class InputTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.key = self.root / "key"
        self.key.write_text(os.urandom(32).hex() + "\n")
        self.db = self.root / "jobs.db"
        self.queue = Queue(self.db)
        self.inputs = Inputs(self.queue, self.key)
        self.marker = "synthetic-token-725"
        self.url = f"https://files.example.org/{self.marker}/a.mkv?sig={self.marker}"

    def test_restart_and_output(self):
        job = self.inputs.direct(self.url, submitter="fixture")
        self.queue.transition(job, "resolving")
        key = self.queue.prepare_dispatch(job, 1024)
        self.queue.reconcile(job, key, found=True)
        restarted = Queue(self.db)
        recovered = Inputs(restarted, self.key).recover(job)
        self.assertEqual(recovered.reveal(), self.url)
        self.assertEqual(restarted.pending()[0]["aria2_gid"], key)
        row = dict(restarted.get(job))
        with restarted._connection() as db:
            self.assertNotIn(self.marker, "\n".join(db.iterdump()))
            for path in self.root.glob("jobs.db*"):
                self.assertNotIn(self.marker.encode(), path.read_bytes())
        row.update(last_error_text=self.url, title_hint=self.url, submitter=self.url)
        self.assertEqual(json.loads(log_line(row))["input"], "direct")
        for value in (str(recovered), repr(recovered), log_line(row), job_html(row)):
            self.assertNotIn(self.marker, value)
        restarted.request_control(job, "cancel")
        restarted.finish_control(job, "cancel")
        with restarted._connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM secrets").fetchone()[0], 0)

    def test_wrong_key_missing_key_and_swapped_payloads(self):
        job = self.inputs.direct(self.url, submitter="fixture")
        original = self.key.read_bytes()
        for value in (None, self.marker, os.urandom(32).hex()):
            if value is None:
                self.key.unlink()
            else:
                self.key.write_text(value)
            with self.assertRaises(Resubmit) as exc:
                self.inputs.recover(job)
            self.assertNotIn(self.marker, repr(exc.exception))
        self.key.write_bytes(original)
        other = self.inputs.direct(self.url + "2", submitter="fixture")
        with self.queue._write() as db:
            db.execute("UPDATE jobs SET secret_ref=(SELECT secret_ref FROM jobs WHERE id=?) WHERE id=?",
                       (other, job))
        with self.assertRaises(Resubmit):
            self.inputs.recover(job)

    def test_volatile_input_and_torbox_need_no_link_key(self):
        self.key.unlink()
        job = self.inputs.direct(self.url, submitter="fixture", volatile=True)
        item = self.inputs.torbox(42, 0, submitter="fixture")
        self.queue.transition(job, "resolving")
        gid = self.queue.prepare_dispatch(job, 1024)
        self.queue.reconcile(job, gid, found=True)
        self.queue.transition(job, "link-expired")
        restarted = Inputs(Queue(self.db), self.key)
        self.assertEqual(restarted.recover(item), {"item": 42, "file": 0})
        for supplied in (None, self.url + "2"):
            with self.assertRaises(Resubmit):
                restarted.recover(job, supplied=supplied)
        self.assertEqual(restarted.recover(job, supplied=self.url).reveal(), self.url)
        held = restarted.queue.get(job)
        self.assertEqual((held["state"], held["aria2_gid"], held["reserved_bytes"]), ("link-expired", gid, 1024))
        self.assertIsNone(self.queue.get(job)["secret_ref"])
        with self.assertRaises(Resubmit):
            restarted.direct(self.url + "3", submitter="fixture")

    def test_reject_stream_wrappers_and_freeform_references(self):
        for route in ("stream/video", "playback", "%72esolve", "video.m3u8", "requestdl"):
            with self.assertRaises(ValueError) as exc:
                self.inputs.direct(f"https://files.example.org/{route}?token={self.marker}", submitter="test")
            self.assertNotIn(self.marker, str(exc.exception))
        with self.assertRaises(ValueError):
            self.queue.submit("id", provider="torbox", public_ref={"item": self.url}, submitter="test")
        self.assertEqual(self.queue.pending(), [])
