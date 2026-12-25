"""Offline health-check tests: a real queue database in a temporary folder, stand-ins for the RPC
client, the storage accountant and the two injected callables, and a fixed clock. Nothing
contacts aria2, a network or a library."""

import re
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from media_inbox import health
from media_inbox.aria2 import ORPHANS
from media_inbox.db import Queue
from media_inbox.health import CHECKS, Health
from media_inbox.rpc import RpcError, RpcRefused, Unguarded

NOON = datetime(2026, 12, 17, 12, 0, tzinfo=UTC).timestamp()
SECRET = "PROCESS_ENV_SECRET"  # stands for anything a fault might carry
MARKER = re.compile(r"unhealthy since=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\n")


class Part:
    """A stand-in whose answer the test sets: a value, an exception, or an event to hang on."""

    def __init__(self, answer=True):
        self.answer, self.calls, self.entered, self.release = answer, [], threading.Event(), None

    def __call__(self, *args):
        self.calls.append(args)
        self.entered.set()
        if self.release is not None:
            self.release.wait(30)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    call = healthy = __call__

    def hang(self):
        self.release = threading.Event()
        return self.release


class Engine(Part):
    """The RPC client's stand-in: `call` answers like a Part; `ensure_guard` raises `guard` when it is set."""

    def __init__(self, answer):
        super().__init__(answer)
        self.guard, self.guards = None, []

    def ensure_guard(self, *, fresh=False):
        self.guards.append(fresh)
        if self.guard is not None:
            raise self.guard


def probes():
    return [thread for thread in threading.enumerate() if thread.name.startswith("health-")]


def until(read, expected, seconds=30):
    """`read()` once it equals `expected`, or its last value after `seconds`. For what a busy machine may
    delay past a short limit: the database check writes to disk, and a probe's thread ends when it is run."""
    deadline = time.monotonic() + seconds
    while (value := read()) != expected and time.monotonic() < deadline:
        time.sleep(0.05)
    return value


def settle():
    deadline = time.monotonic() + 5
    while probes() and time.monotonic() < deadline:
        time.sleep(0.01)
    return probes()


class HealthTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name)
        self.state = self.base / "state"
        self.state.mkdir()
        self.queue = Queue(self.state / "inbox.sqlite")
        self.now = NOON
        self.rpc, self.storage = Engine({"version": "1.37.0", "enabledFeatures": []}), Part()
        self.egress, self.library = Part(), Part()
        self.parts = {"aria2": self.rpc, "egress": self.egress, "library": self.library, "storage": self.storage}
        self.copy("2026-12-17")
        self.health = self.build()
        self.addCleanup(self.finish)

    def build(self, **options):
        return Health(self.queue, self.rpc, self.storage, egress=self.egress, library=self.library,
                      state=self.state, clock=lambda: self.now, **options)

    def finish(self):
        for part in self.parts.values():
            if part.release is not None:
                part.release.set()
        self.assertEqual(settle(), [])

    def copy(self, day, data=b"copy"):
        folder = self.state / "backup"
        folder.mkdir(exist_ok=True)
        (folder / f"inbox-{day}.sqlite").write_bytes(data)

    def markers(self):
        folder = self.state / "markers"
        return {path.name: path.read_text() for path in folder.iterdir()} if folder.is_dir() else {}

    def at(self, hour, minute):
        self.now = datetime(2026, 12, 17, hour, minute, tzinfo=UTC).timestamp()

    def test_all_healthy(self):
        result = self.health.check()
        self.assertEqual(list(result), list(CHECKS))
        self.assertEqual(CHECKS, ("database", "aria2", "egress", "library", "storage", "backup"))
        self.assertTrue(all(value is True for value in result.values()))
        self.assertEqual(self.markers(), {})
        self.assertEqual(self.rpc.calls, [("getVersion",)])
        self.assertEqual(self.rpc.guards, [True])  # a fresh proof each time, never a reused one
        self.assertEqual([part.calls for part in (self.egress, self.library, self.storage)], [[()], [()], [()]])

    def test_engine_without_the_reservation_guard_fails_aria2(self):
        for fault in (Unguarded(), RpcRefused(), RpcError()):
            with self.subTest(fault=type(fault).__name__):
                self.rpc.guard = fault
                self.assertEqual(self.health.check(), dict.fromkeys(CHECKS, True) | {"aria2": False})
                self.assertEqual(list(self.markers()), ["inbox-aria2"])
                self.rpc.guard = None
                self.assertTrue(all(self.health.check().values()))
                self.assertEqual(self.markers(), {})

    def test_recorded_unowned_transfers_fail_aria2(self):
        for value, healthy in (("2", False), ("1", False), ("0", True), (None, True)):
            with self.subTest(recorded=value):
                with closing(sqlite3.connect(self.queue.path, autocommit=True)) as db:
                    db.execute("DELETE FROM settings WHERE key=?", (ORPHANS,))
                    if value is not None:
                        db.execute("INSERT INTO settings(key, value) VALUES(?, ?)", (ORPHANS, value))
                self.assertEqual(self.health.check(), dict.fromkeys(CHECKS, True) | {"aria2": healthy})

    def test_each_fault_alone_fails_only_its_check(self):
        for name, part in self.parts.items():
            for answer in (False, None, 1, "yes", [True], OSError(5, SECRET), RpcError(), RuntimeError(SECRET)):
                with self.subTest(check=name, answer=repr(answer)[:30]):
                    healthy, part.answer = part.answer, answer
                    result = self.health.check()
                    self.assertEqual([key for key in CHECKS if not result[key]], [name])
                    self.assertIs(result[name], False)
                    self.assertEqual(list(self.markers()), [f"inbox-{name}"])
                    part.answer = healthy
                    self.assertTrue(all(self.health.check().values()))
                    self.assertEqual(self.markers(), {})

    def test_several_faults_are_all_reported(self):
        self.rpc.answer, self.library.answer = RpcError(), False
        result = self.health.check()
        self.assertEqual(result, dict.fromkeys(CHECKS, True) | {"aria2": False, "library": False})
        self.assertEqual(sorted(self.markers()), ["inbox-aria2", "inbox-library"])

    def test_engine_reply_must_carry_a_version(self):
        for reply in ({}, {"version": ""}, {"version": 137}, "1.37.0", ["1.37.0"], None, "OK"):
            with self.subTest(reply=reply):
                self.rpc.answer = reply
                self.assertIs(self.health.check()["aria2"], False)

    def test_markers_are_redacted_and_keep_the_first_failure(self):
        self.rpc.answer = RuntimeError(f"http://10.0.0.1:6800/jsonrpc token:{SECRET} /state/inbox.sqlite")
        self.assertIs(self.health.check()["aria2"], False)
        first = self.markers()
        self.assertEqual(first, {"inbox-aria2": "unhealthy since=2026-12-17T12:00:00Z\n"})
        self.assertRegex(first["inbox-aria2"], MARKER)
        self.now += 900
        self.health.check()
        self.assertEqual(self.markers(), first)
        self.assertEqual([path.name for path in (self.state / "markers").iterdir()], ["inbox-aria2"])  # no leftovers
        self.rpc.answer = {"version": "1.37.0"}
        self.assertIs(self.health.check()["aria2"], True)
        self.assertEqual(self.markers(), {})

    def test_a_marker_left_by_an_earlier_process_is_cleared_or_kept(self):
        folder = self.state / "markers"
        folder.mkdir()
        (folder / "inbox-egress").write_text("unhealthy since=2026-12-16T01:02:03Z\n")
        (folder / "inbox-backup").write_text("stale expected=2026-12-16 newest=None error=None\n")
        (folder / "library-soft").write_text("over used_bytes=1 soft_bytes=1\n")
        self.egress.answer = False
        self.build().check()
        self.assertEqual(self.markers()["inbox-egress"], "unhealthy since=2026-12-16T01:02:03Z\n")
        self.egress.answer = True
        self.build().check()
        self.assertEqual(sorted(self.markers()), ["inbox-backup", "library-soft"])  # other writers' markers stay

    def test_marker_faults_do_not_change_the_result(self):
        (self.state / "markers").write_text("not a folder")
        self.storage.answer = False
        self.assertEqual(self.health.check(), dict.fromkeys(CHECKS, True) | {"storage": False})

    def test_hung_marker_writer_is_bounded_and_not_repeated(self):
        release, entered = threading.Event(), []
        self.addCleanup(release.set)
        with mock.patch.object(health, "MARK_WAIT", 0.05), \
                mock.patch.object(Health, "_mark", lambda self: (entered.append(1), release.wait(30))):
            checker = self.build()
            started = time.monotonic()
            for _ in range(4):
                self.assertTrue(all(checker.check().values()))
            self.assertLess(time.monotonic() - started, 2)
            self.assertEqual(len(entered), 1)
            self.assertEqual([thread.name for thread in probes()], ["health-markers"])
            release.set()
            self.assertEqual(settle(), [])

    def test_database_write_commits(self):
        self.assertIs(self.health.check()["database"], True)
        with closing(sqlite3.connect(self.queue.path)) as db:
            self.assertEqual(db.execute("SELECT value FROM settings WHERE key='health'").fetchall(),
                             [(str(int(NOON)),)])
        self.now += 60
        self.health.check()
        with closing(sqlite3.connect(self.queue.path)) as db:
            self.assertEqual(db.execute("SELECT count(*), max(value) FROM settings").fetchone(),
                             (1, str(int(NOON) + 60)))

    def test_database_held_by_another_writer_fails_within_the_bound(self):
        holder = sqlite3.connect(self.queue.path, autocommit=True)
        self.addCleanup(holder.close)
        holder.execute("BEGIN IMMEDIATE")
        with mock.patch.object(health, "DB_WAIT", 0.1):
            started = time.monotonic()
            result = self.health.check()
            self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(result, dict.fromkeys(CHECKS, True) | {"database": False})
        self.assertEqual(list(self.markers()), ["inbox-database"])
        holder.execute("ROLLBACK")
        self.assertIs(self.health.check()["database"], True)
        self.assertEqual(self.markers(), {})

    def test_missing_or_foreign_database_fails_and_is_not_created(self):
        missing = self.base / "absent.sqlite"
        self.queue.path = missing
        self.assertIs(self.health.check()["database"], False)
        self.assertFalse(missing.exists())
        empty = self.base / "empty.sqlite"
        sqlite3.connect(empty).close()
        self.queue.path = empty
        self.assertIs(self.health.check()["database"], False)
        garbage = self.base / "garbage.sqlite"
        garbage.write_bytes(b"not a database" * 100)
        self.queue.path = garbage
        self.assertIs(self.health.check()["database"], False)

    def test_backup_slot_boundaries(self):
        folder = self.state / "backup"
        cases = (  # copies present, time, healthy
            (["2026-12-17"], (12, 0), True),
            ([], (12, 0), False),
            (["2026-12-16"], (12, 0), False),   # an older copy does not count
            (["2026-12-16"], (3, 29), True),    # before 03:30 yesterday's slot is the latest
            (["2026-12-15"], (3, 29), False),
            (["2026-12-16"], (3, 30), True),    # tonight's copy is being made
            (["2026-12-16"], (3, 39), True),
            (["2026-12-16"], (3, 40), False),   # the grace is over without it
            (["2026-12-15"], (3, 35), False),
            (["2026-12-17"], (3, 30), True),
            (["2026-12-18"], (12, 0), False),   # a copy from the future is not today's
        )
        for copies, (hour, minute), healthy in cases:
            with self.subTest(copies=copies, time=f"{hour:02}:{minute:02}"):
                for path in folder.iterdir():
                    path.unlink()
                for day in copies:
                    self.copy(day)
                self.at(hour, minute)
                self.assertIs(self.health.check()["backup"], healthy)
        self.assertNotIn("inbox-backup", self.markers())  # the backup writes that marker itself

    def test_backup_slot_and_grace_follow_the_settings(self):
        health = self.build(backup_at=(22, 15), backup_grace=120)
        folder = self.state / "backup"
        cases = (  # copies present, time, healthy
            (["2026-12-16"], (22, 14), True),   # before 22:15 yesterday's slot is the latest
            (["2026-12-16"], (22, 16), True),   # tonight's copy is being made
            (["2026-12-16"], (22, 17), False),  # the grace is over without it
            (["2026-12-17"], (22, 17), True),
            (["2026-12-17"], (12, 0), False),   # today's slot has not come yet
        )
        for copies, (hour, minute), healthy in cases:
            with self.subTest(copies=copies, time=f"{hour:02}:{minute:02}"):
                for path in folder.iterdir():
                    path.unlink()
                for day in copies:
                    self.copy(day)
                self.at(hour, minute)
                self.assertIs(health.check()["backup"], healthy)

    def test_backup_must_be_a_regular_file_with_content(self):
        current = self.state / "backup" / "inbox-2026-12-17.sqlite"
        elsewhere = self.base / "elsewhere.sqlite"
        elsewhere.write_bytes(b"copy")
        current.unlink()
        current.write_bytes(b"")
        self.assertIs(self.health.check()["backup"], False)
        current.unlink()
        current.symlink_to(elsewhere)
        self.assertIs(self.health.check()["backup"], False)
        current.unlink()
        current.mkdir()
        self.assertIs(self.health.check()["backup"], False)
        current.rmdir()
        (self.state / "backup").rmdir()
        self.assertIs(self.health.check()["backup"], False)

    def test_hung_call_fails_in_time_without_piling_up_threads(self):
        for name, part in self.parts.items():
            with self.subTest(check=name):
                # What the limit decides is asserted on every round: the hung check fails, in time, with
                # one call. A check that does not hang may miss the same limit on a busy machine (0.1 s,
                # then 0.5 s, each failed a release build once), so what is said of the others is polled.
                limit, rounds = 0.5, 3
                checker = self.build(timeout=limit)
                part.calls.clear()
                release = part.hang()
                try:
                    started = time.monotonic()
                    for _ in range(rounds):
                        self.assertIs(checker.check()[name], False)
                    self.assertLess(time.monotonic() - started, rounds * (limit + health.MARK_WAIT) + 2)
                    self.assertEqual(len(part.calls), 1)  # one call in flight, never a second

                    def failing():
                        return [key for key, healthy in checker.check().items() if not healthy]
                    self.assertEqual(until(failing, [name]), [name])  # the hang fails no other check
                    self.assertEqual(until(lambda: [thread.name for thread in probes()], [f"health-{name}"]),
                                     [f"health-{name}"])
                    self.assertEqual(until(lambda: (checker.check(), list(self.markers()))[1], [f"inbox-{name}"]),
                                     [f"inbox-{name}"])
                    self.assertEqual(len(part.calls), 1)
                finally:  # a failure above must not leave the part hung for the checks that follow
                    part.release = None
                    release.set()
                self.assertEqual(settle(), [])
                self.assertIs(checker.check()[name], True)
                self.assertEqual(len(part.calls), 2)
                self.assertIs(until(lambda: all(checker.check().values()), True), True)
                self.assertEqual(until(lambda: (checker.check(), self.markers())[1], {}), {})

    def test_everything_hung_still_answers_within_one_timeout(self):
        limit = 0.5  # room for the database and backup checks, which do not hang, on a slow machine
        checker = self.build(timeout=limit)
        for part in self.parts.values():
            part.hang()
        started = time.monotonic()
        result = checker.check()
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, limit * len(self.parts))  # side by side, not one after another
        self.assertEqual([result[name] for name in self.parts], [False] * len(self.parts))
        expected = dict.fromkeys(CHECKS, False) | {"database": True, "backup": True}
        self.assertEqual(until(checker.check, expected), expected)  # the two that do not hang still answer
        self.assertEqual(until(lambda: len(probes()), len(self.parts)), len(self.parts))
        self.assertEqual(sum(len(part.calls) for part in self.parts.values()), len(self.parts))  # one call each

    def test_concurrent_callers_share_one_probe(self):
        release = self.rpc.hang()
        results = []
        callers = [threading.Thread(target=lambda: results.append(self.health.check())) for _ in range(3)]
        callers[0].start()
        self.assertTrue(self.rpc.entered.wait(5))
        for caller in callers[1:]:
            caller.start()
        time.sleep(0.3)
        release.set()
        for caller in callers:
            caller.join(5)
        self.assertEqual(len(results), 3)
        self.assertTrue(all(all(result.values()) for result in results))
        self.assertEqual(len(self.rpc.calls), 1)

    def test_no_thread_available_fails_closed(self):
        with mock.patch.object(health.threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
            self.assertEqual(self.health.check(), dict.fromkeys(CHECKS, False))
        self.assertTrue(all(self.health.check().values()))

    def test_library_is_only_the_callable(self):
        # Health is given no library path; the callable is asked once per poll and nothing else is.
        self.assertNotIn("library", {name for name in vars(self.health) if not name.startswith("_")})
        for _ in range(3):
            self.health.check()
        self.assertEqual(self.library.calls, [(), (), ()])
        self.library.answer = False
        self.assertEqual(self.health.check(), dict.fromkeys(CHECKS, True) | {"library": False})

    def test_import_and_construction_do_no_work(self):
        fresh = self.base / "fresh"
        checker = Health(self.queue, self.rpc, self.storage, egress=self.egress, library=self.library, state=fresh)
        self.assertFalse(fresh.exists())
        self.assertEqual([part.calls for part in self.parts.values()], [[], [], [], []])
        self.assertEqual((checker.timeout, health.TIMEOUT, health.DB_WAIT), (3.0, 3.0, 2.0))
        self.assertEqual(probes(), [])


if __name__ == "__main__":
    unittest.main()
