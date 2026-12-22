"""Downloads the inbox paused itself because a gate closed, against a small fake engine.

When the egress proof lapses or the staging storage stops being healthy, the engine poll pauses every
active transfer. Such a job is stored as `paused` with a resume of the inbox's own pending, and the
code `paused-by-inbox`. The poll carries that resume out like a person's once every gate the dispatch
path asks is open again. A pause a person asked for is never resumed by the inbox.
"""

import io
import secrets
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock
from unittest.mock import Mock

from media_inbox.aria2 import Driver, Transfer
from media_inbox.db import Conflict, Queue
from media_inbox.rpc import PROVEN_FOR, Rpc, RpcError
from media_inbox.security import Destination, Vetted
from test_aria2 import SECRET, FakeAria2
from test_schema_v7 import rebuild_golden

HELD = ("paused", "resume", "paused-by-inbox")  # state, control, last_error_code of a job the inbox paused
PAUSED = ("paused", None, None)                 # a pause a person asked for
PAUSED_LINE = "media-inbox: download paused (paused-by-inbox)"
RESUMED_LINE = "media-inbox: download resumed (paused-by-inbox)"


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "incoming").mkdir()
        self.engine = FakeAria2()
        self.addCleanup(self.engine.close)
        self.now = 1000.0
        self.egress = self.healthy = True
        self.path = self.root / "inbox.sqlite"
        self.queue, self.driver = self.process()
        self.transfer = Transfer(Vetted(Destination("https", "files.example.org", 443, "/a.mkv"), ()),
                                 "media.mkv", 1048576, '"v1"', True, etag='"v1"')
        self.log = io.StringIO()
        stderr = redirect_stderr(self.log)
        stderr.__enter__()
        self.addCleanup(stderr.__exit__, None, None, None)

    def process(self):
        """A new inbox process on the database: its own queue, engine client and driver."""
        queue = Queue(self.path, clock=lambda: self.now, jitter=lambda: 0)
        storage = Mock(maximum=120 << 30)
        storage.healthy.side_effect = lambda: self.healthy
        rpc = Rpc(SECRET, "127.0.0.1", self.engine.server_address[1], clock=lambda: self.now)
        driver = Driver(queue, rpc, gate=lambda *_: self.egress, storage=storage,
                        incoming=self.root / "incoming", clock=lambda: self.now)
        return queue, driver

    def start(self):
        jid = self.queue.submit(secrets.token_hex(8), submitter="test")
        self.queue.transition(jid, "resolving")
        gid = self.driver.dispatch(jid, self.transfer)
        self.assertEqual(self.status(gid), "active")
        return jid, gid

    def poll(self, times=1):
        for _ in range(times):
            self.now += 5
            self.driver.poll()

    def job(self, jid):
        row = self.queue.get(jid)
        return row["state"], row["control"], row["last_error_code"]

    def moves(self, jid):
        with self.queue._connection() as db:
            return [row[0] for row in db.execute("SELECT to_state FROM events WHERE job_id=? ORDER BY seq", (jid,))]

    def status(self, gid):
        item = self.engine.downloads.get(gid)
        return item and item["status"]

    def lines(self):
        return self.log.getvalue().splitlines()

    def lapse(self):
        """Close the egress gate for two polls: the first pauses the transfers, the second sees them paused."""
        self.egress = False
        self.poll(2)


class Lapse(Case):
    def test_a_lapse_pauses_downloads_and_they_start_again_by_themselves(self):
        for gate in ("egress", "healthy"):
            with self.subTest(gate=gate):
                self.setUp()
                jid, gid = self.start()
                setattr(self, gate, False)
                self.poll()
                self.assertEqual(self.status(gid), "paused")
                self.poll(3)
                self.assertEqual(self.job(jid), HELD)
                self.assertEqual(self.status(gid), "paused")  # nothing more while the gate is closed
                setattr(self, gate, True)
                self.poll(2)
                # A person's Resume: the paused transfer is removed and the source looked at again.
                self.assertEqual(self.job(jid), ("link-expired", None, None))
                self.assertIsNone(self.status(gid))
                self.queue.transition(jid, "resolving")
                self.assertIsNotNone(self.driver.dispatch(jid, self.transfer))
                self.assertEqual(self.job(jid), ("downloading", None, None))
                self.assertEqual(self.lines(), [PAUSED_LINE, RESUMED_LINE])
                self.assertNotIn("files.example.org", self.log.getvalue())

    def test_a_lapse_shorter_than_a_poll_still_counts(self):
        jid, gid = self.start()
        self.egress = False
        self.poll()
        self.egress = True  # open again before the poll that sees the transfer paused
        self.poll()
        self.assertEqual(self.job(jid), HELD)
        self.poll(2)
        self.assertEqual(self.job(jid), ("link-expired", None, None))

    def test_the_mark_survives_a_new_process(self):
        jid, gid = self.start()
        self.lapse()
        self.assertEqual(self.job(jid), HELD)
        self.queue, self.driver = self.process()
        self.poll(2)
        self.assertEqual((self.job(jid), self.status(gid)), (HELD, "paused"))
        self.egress = True
        self.poll(2)
        self.assertEqual(self.job(jid), ("link-expired", None, None))

    def test_a_size_the_engine_got_wrong_is_left_to_a_person(self):
        jid, gid = self.start()
        self.engine.downloads[gid]["options"]["expected-size"] = "5"  # what the engine now reports
        self.egress = False
        self.poll(2)
        self.egress = True
        self.poll(3)
        self.assertEqual((self.job(jid), self.status(gid)), (PAUSED, "paused"))


class People(Case):
    def test_a_pause_a_person_asked_for_stays_through_a_lapse(self):
        (mine, kept), (other, _) = self.start(), self.start()
        self.driver.control(mine, "pause")
        self.poll()
        self.assertEqual(self.job(mine), PAUSED)
        self.lapse()
        self.assertEqual((self.job(mine), self.job(other)), (PAUSED, HELD))
        self.egress = True
        self.poll(3)
        self.assertEqual((self.job(mine), self.status(kept)), (PAUSED, "paused"))
        self.assertEqual(self.job(other)[0], "link-expired")

    def test_a_persons_pause_on_a_held_job_keeps_it_paused(self):
        jid, gid = self.start()
        self.lapse()
        self.assertEqual(self.job(jid), HELD)
        self.driver.control(jid, "pause")
        self.assertEqual(self.job(jid), PAUSED)
        self.egress = True
        self.poll(3)
        self.assertEqual((self.job(jid), self.status(gid)), (PAUSED, "paused"))
        self.driver.control(jid, "resume")  # and their own Resume works as on any paused job
        self.poll()
        self.assertEqual(self.job(jid), ("link-expired", None, None))
        self.assertEqual(self.lines(), [PAUSED_LINE])

    def test_resume_cancel_and_keep_on_a_held_job_do_what_they_do_on_any_paused_job(self):
        for action, gated in (("resume", True), ("cancel", False), ("keep", False)):
            with self.subTest(action=action):
                self.egress = True
                (person, _), (inbox, _) = self.start(), self.start()
                self.driver.control(person, "pause")
                self.poll()
                self.lapse()
                self.assertEqual((self.job(person), self.job(inbox)), (PAUSED, HELD))
                for jid in (person, inbox):
                    self.driver.control(jid, action)
                self.poll()
                closed = (self.job(person), self.job(inbox))
                self.assertEqual(closed[0], closed[1])
                if gated:  # a person's resume waits for the gates
                    self.assertEqual(closed[0], ("paused", "resume", None))
                self.egress = True
                self.poll(3)
                self.assertEqual(self.job(person), self.job(inbox))
                self.assertEqual(self.job(inbox),
                                 ({"resume": "link-expired", "cancel": "cancelled", "keep": "review"}[action],
                                  None, None))
                self.assertEqual(self.moves(person)[-3:], self.moves(inbox)[-3:])

    def test_retry_is_refused_and_leaves_the_mark(self):
        jid, _ = self.start()
        self.lapse()
        with self.assertRaises(Conflict):
            self.queue.request_control(jid, "retry")
        self.assertEqual(self.job(jid), HELD)


class Failures(Case):
    def test_a_lost_transfer_ends_where_a_persons_resume_ends(self):
        (inbox, first), (person, second) = self.start(), self.start()
        self.driver.control(person, "pause")
        self.poll()
        self.lapse()
        self.driver.control(person, "resume")  # waits for the gates, like the inbox's own
        self.assertEqual(self.job(inbox), HELD)
        del self.engine.downloads[first], self.engine.downloads[second]  # the engine lost both
        self.egress = True
        self.poll(2)
        self.assertEqual(self.job(inbox), ("link-expired", None, None))
        self.assertEqual(self.job(person), self.job(inbox))
        self.assertEqual(self.moves(inbox)[-3:], ["paused", "downloading", "link-expired"])
        self.assertEqual(self.moves(person)[-3:], self.moves(inbox)[-3:])
        self.poll(3)  # nothing more: no second resume
        self.assertEqual(self.moves(inbox)[-1], "link-expired")
        self.assertEqual(self.lines().count(RESUMED_LINE), 1)

    def test_an_engine_fault_leaves_the_job_held_for_the_next_poll(self):
        jid, gid = self.start()
        self.lapse()
        self.egress = True
        with mock.patch.object(Rpc, "call", side_effect=RpcError), self.assertRaises(RpcError):
            self.poll()
        self.assertEqual((self.job(jid), self.status(gid)), (HELD, "paused"))
        self.poll(2)
        self.assertEqual(self.job(jid), ("link-expired", None, None))

    def test_an_engine_that_is_not_ready_keeps_held_jobs_until_it_is(self):
        jid, gid = self.start()
        self.lapse()
        self.engine.patched = False  # a stock engine: it no longer proves the reservation guard
        self.now += PROVEN_FOR
        self.egress = True
        self.assertIs(self.driver.gate(jid, 0), False)
        self.poll(3)
        self.assertEqual((self.job(jid), self.status(gid)), (HELD, "paused"))
        self.assertIn("media-inbox: dispatch held (engine-unguarded)", self.lines())
        self.engine.patched = True
        self.poll(2)
        self.assertEqual(self.job(jid), ("link-expired", None, None))
        self.queue.transition(jid, "resolving")
        self.assertIsNotNone(self.driver.dispatch(jid, self.transfer))

        jid, gid = self.start()
        self.lapse()
        self.engine.downloads["00000000000000aa"] = {"status": "active",
                                                     "options": {"dir": "/downloads/other", "expected-size": "5"}}
        self.egress = True
        self.poll(3)  # an unowned transfer holds new work, and so the inbox's own resume
        self.assertEqual((self.job(jid), self.status(gid)), (HELD, "paused"))
        del self.engine.downloads["00000000000000aa"]
        self.poll(2)
        self.assertEqual(self.job(jid), ("link-expired", None, None))


class OlderDatabase(Case):
    PAUSED_JOB, PAUSED_GID = "01MCC5S3M039GXTPJBN31PBSEX", "08a52516587ba096"
    ACTIVE_JOB, ACTIVE_GID = "01MCC5S0P8RR1GR1R6WBYKHC6N", "53c13c91cd91fd08"

    def test_a_paused_job_without_the_mark_is_never_resumed(self):
        (self.root / "older").mkdir()
        self.path = rebuild_golden(self.root / "older")  # written by an earlier build
        self.queue, self.driver = self.process()
        for job, gid, status in ((self.PAUSED_JOB, self.PAUSED_GID, "paused"),
                                 (self.ACTIVE_JOB, self.ACTIVE_GID, "active")):
            self.engine.downloads[gid] = {"status": status,
                                          "options": {"dir": f"/downloads/{job}", "expected-size": "1000000"}}
        self.assertEqual(self.job(self.PAUSED_JOB), PAUSED)
        self.lapse()
        self.assertEqual(self.job(self.ACTIVE_JOB), HELD)
        self.egress = True
        self.poll(3)
        self.assertEqual(self.job(self.ACTIVE_JOB)[0], "link-expired")
        self.assertEqual((self.job(self.PAUSED_JOB), self.status(self.PAUSED_GID)), (PAUSED, "paused"))


class Queueing(Case):
    def test_only_the_transfer_the_job_owns_is_held(self):
        jid, gid = self.start()
        for key in ("0" * 16, None):
            with self.subTest(key=key), self.assertRaises(Conflict):
                self.queue.hold(jid, key)
        self.assertEqual(self.job(jid), ("downloading", None, None))
        self.queue.hold(jid, gid)
        self.assertEqual(self.job(jid), HELD)
        with self.assertRaises(Conflict):  # already paused
            self.queue.hold(jid, gid)


if __name__ == "__main__":
    unittest.main()
