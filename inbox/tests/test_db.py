import json
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from media_inbox import db as module
from media_inbox.db import Conflict, Duplicate, Queue, SchemaVersionError


class QueueTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "inbox.sqlite"
        self.now = 1000
        self.queue = self.reopen()

    def reopen(self):
        return Queue(self.path, clock=lambda: self.now, jitter=lambda: 0)

    def submit(self, name="example"):
        return self.queue.submit(name, submitter="test")

    def states(self, job):
        db = sqlite3.connect(self.path)
        try:
            return db.execute(
                "SELECT from_state,to_state FROM events WHERE job_id=? ORDER BY seq", (job,)
            ).fetchall()
        finally:
            db.close()

    def test_interrupted_commit(self):
        job = self.submit()
        second = self.submit("second")
        # Kill only this synthetic writer, immediately before or after SQLite commits.
        code = """
import os, sys
from media_inbox.db import Queue
queue = Queue(sys.argv[1])
if sys.argv[3] == 'before':
    original = queue._move
    def interrupt(*args, **kwargs):
        original(*args, **kwargs)
        os._exit(23)
    queue._move = interrupt
queue.transition(sys.argv[2], 'resolving')
os._exit(24)
"""
        expected = [(None, "queued")]
        for phase, status in [("before", 23), ("after", 24)]:
            result = subprocess.run([sys.executable, "-B", "-c", code, self.path, job, phase], timeout=10)
            self.assertEqual(result.returncode, status)
            if phase == "after":
                expected.append(("queued", "resolving"))
            recovered = self.reopen().pending()
            self.assertEqual([row["id"] for row in recovered], [job, second])
            self.assertEqual(recovered[0]["state"], expected[-1][1])
            self.assertEqual(self.states(job), expected)
        with self.assertRaises(Conflict):
            self.queue.transition(job, "imported")
        self.assertEqual(self.states(job), expected)

    def test_concurrent_submission_and_lost_rpc_reply(self):
        start = threading.Barrier(2)

        def submit(_):
            start.wait(timeout=5)
            try:
                return "new", self.submit()
            except Duplicate as duplicate:
                return "duplicate", duplicate.job_id

        with ThreadPoolExecutor(2) as pool:
            results = dict(pool.map(submit, range(2)))
        job = results["new"]
        self.assertEqual(results["duplicate"], job)
        self.queue.transition(job, "resolving")
        key = self.queue.prepare_dispatch(job, 4096)
        restarted = self.reopen()
        row, = restarted.pending()
        self.assertEqual((row["dispatch_key"], row["dispatch_status"], row["reserved_bytes"]),
                         (key, "unknown", 4096))
        with self.assertRaises(Conflict):
            restarted.prepare_dispatch(job, 4096)
        with self.assertRaises(Conflict):
            restarted.reconcile(job, "stale", found=True)
        with self.assertRaises(Conflict):
            restarted.reconcile(job, key, found=None)
        restarted.reconcile(job, key, found=True)
        self.assertEqual(restarted.get(job)["aria2_gid"], key)
        with self.assertRaises(Conflict):
            restarted.reconcile(job, key, found=True)
        self.assertEqual(self.states(job).count(("resolving", "downloading")), 1)

    def test_selection_missing_dispatch_and_controls(self):
        q = self.queue
        job = q.submit("example", submitter="test", provider="torbox", public_ref={"item": 17})
        q.transition(job, "resolving")
        q.transition(job, "pending-selection")
        recovered = self.reopen().get(job)
        self.assertEqual(recovered["state"], "pending-selection")
        self.assertEqual(json.loads(recovered["resource_ref"]), {"item": 17})
        self.assertFalse(q.pending())
        q.transition(job, "resolving")
        key = q.prepare_dispatch(job, 123)
        q.reconcile(job, key, found=False)
        self.assertEqual(q.get(job)["reserved_bytes"], 0)
        q.reconcile(job, q.prepare_dispatch(job, 123), found=True)
        for action, target in [("pause", "paused"), ("resume", "downloading"), ("cancel", "cancelled")]:
            q.request_control(job, action)
            q = self.reopen()
            self.assertEqual(q.pending()[0]["control"], action)
            with self.assertRaises(Conflict):
                q.transition(job, "verifying")
            q.finish_control(job, action)
            self.assertEqual(q.get(job)["state"], target)
        self.assertFalse(q.pending())
        self.assertEqual(q.get(job)["reserved_bytes"], 0)
        self.assertNotEqual(job, self.submit())

    def test_a_pending_control_repeated_is_already_done(self):
        q = self.queue
        job = self.submit()
        q.transition(job, "resolving")
        q.reconcile(job, q.prepare_dispatch(job, 123), found=True)
        q.request_control(job, "pause")
        stored = q.get(job)
        self.now += 5
        q.request_control(job, "pause")      # the same request again: accepted, nothing new stored
        self.assertEqual(dict(q.get(job)), dict(stored))
        for other in ("cancel", "keep", "resume"):
            with self.subTest(other=other), self.assertRaises(Conflict):
                q.request_control(job, other)
        self.assertEqual(q.get(job)["control"], "pause")
        q.finish_control(job, "pause")
        self.assertEqual((q.get(job)["state"], q.get(job)["control"]), ("paused", None))
        with self.assertRaises(Conflict):
            q.request_control(job, "pause")  # finished: judged by the job's state again

    def test_a_newer_database_is_refused_by_name_and_left_as_it_was(self):
        for found in (module.SCHEMA_VERSION + 1, 99, -1):
            with self.subTest(found=found):
                db = sqlite3.connect(self.path)
                try:
                    db.execute(f"PRAGMA user_version={found}")
                finally:
                    db.close()
                with self.assertRaises(SchemaVersionError) as caught:
                    self.reopen()
                self.assertEqual((caught.exception.found, caught.exception.supported),
                                 (found, module.SCHEMA_VERSION))
                self.assertIsInstance(caught.exception, RuntimeError)
                self.assertIn(f"version {found} ", str(caught.exception))
                self.assertIn(str(module.SCHEMA_VERSION), str(caught.exception))
                db = sqlite3.connect(self.path)
                try:
                    self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], found)
                finally:
                    db.close()

    def test_each_step_of_the_chain_sets_the_number_it_reaches(self):
        self.assertEqual(module.SCHEMA_VERSION, 7)
        self.assertNotIn("user_version", module._MIGRATIONS[0])
        for version, script in enumerate(module._MIGRATIONS[1:], start=2):
            with self.subTest(version=version):
                self.assertEqual(re.findall(r"PRAGMA user_version=(\d+);", script), [str(version)])

    def test_retry_backoff_cap_and_manual_retry(self):
        job = self.submit()
        q = self.queue
        for delay in [60, 120, 240, 480, 960, 1920, 3600]:
            q.transition(job, "resolving")
            q.fail_attempt(job)
            self.assertFalse(q.pending())
            with self.assertRaises(Conflict):
                q.transition(job, "resolving")
            self.now += delay
            self.assertEqual(q.pending()[0]["next_attempt_at"], self.now)
        q.transition(job, "resolving")
        q.fail_attempt(job)
        self.assertEqual(q.get(job)["state"], "failed")
        q.request_control(job, "retry")
        q.finish_control(job, "retry")
        self.assertEqual(q.get(job)["attempts"], 0)
        q.transition(job, "resolving")
        q.fail_attempt(job, retry_after=5000)
        self.assertEqual(q.get(job)["next_attempt_at"], self.now + 5000)

    def test_only_one_import_survives_restart(self):
        first, second = self.submit(), self.submit("second")
        q = self.queue
        for job in (first, second):
            q.transition(job, "resolving")
            q.reconcile(job, q.prepare_dispatch(job, 42), found=True)
            q.transition(job, "verifying")
        q.transition(first, "organising")
        q = self.reopen()
        with self.assertRaises(Conflict):
            q.transition(second, "organising")
        q.transition(first, "imported")
        q.transition(second, "organising")
        self.assertEqual(q.pending()[0]["id"], second)

    def test_forget_frees_the_source_of_an_imported_job_and_nothing_else(self):
        q = self.queue
        jobs = {}
        for state in sorted(module.STATES):
            job = jobs[state] = self.submit("source-" + state)
            with q._write() as db:
                db.execute("UPDATE jobs SET state=? WHERE id=?", (state, job))
        for state, job in jobs.items():
            with self.subTest(state=state):
                if state == "imported":
                    continue
                with self.assertRaises(Conflict):
                    q.forget(job)
                self.assertEqual(q.get(job)["cleared"], 0)
        with self.assertRaises(KeyError):
            q.forget("01JABCDEFGHJKMNPQRSTVWXYZ0")
        imported = jobs["imported"]
        with self.assertRaises(Duplicate):
            self.submit("source-imported")
        before = dict(q.get(imported))
        events = self.states(imported)
        q.forget(imported)
        self.assertEqual(dict(q.get(imported)), {**before, "cleared": 1})
        q.forget(imported)                                 # repeated: nothing new is stored
        self.assertEqual(dict(q.get(imported)), {**before, "cleared": 1})
        self.assertEqual(self.states(imported), events)
        again = self.submit("source-imported")
        self.assertEqual(q.get(again)["state"], "queued")
        with self.assertRaises(Duplicate):                 # the new job holds the source now
            self.submit("source-imported")
