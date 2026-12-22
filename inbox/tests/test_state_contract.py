"""The "state read" contract (docs/contracts/state-read.v1.json) checked against the code.

The contract is what a program outside the inbox may rely on when it reads the database or publishes
the nightly copy. The image's test stage cannot see docs/, so the tests read the copy in
fixtures/; outside the image the first test requires both files to be identical.
"""

import fnmatch
import json
import os
import re
import sqlite3
import stat
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from media_inbox import backup, db as queue_module
from media_inbox.backup import Backup
from media_inbox.db import STATES, Queue
from media_inbox.health import Health
from test_schema_v7 import GOLDEN, rebuild_golden
from test_support import ROOT, fixture

PACKAGE = Path(queue_module.__file__).resolve().parent
COPY = Path(__file__).resolve().parent / "fixtures" / "state-read.v1.json"
CONTRACT = json.loads(COPY.read_text())
QUERIES = CONTRACT["queries"]
BACKUP = CONTRACT["backup"]
SIDECARS = ("-wal", "-shm", "-journal")


def at(day, hour=3, minute=30, second=0):
    return datetime(2027, 1, day, hour, minute, second, tzinfo=UTC).timestamp()


def run(uri, sql):
    db = sqlite3.connect(uri, uri=True)
    try:
        cursor = db.execute(sql)
        return [column[0] for column in cursor.description], cursor.fetchall()
    finally:
        db.close()


def ro(path):
    return f"file:{path}?mode=ro"


def immutable(path):
    return f"file:{path}?mode=ro&immutable=1"


def sidecars(path):
    return [suffix for suffix in SIDECARS if os.path.lexists(f"{path}{suffix}")]


class Case(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.path = self.state / CONTRACT["database"]["file"]
        self.now = at(16, 12)
        self.queue = Queue(self.path, clock=lambda: self.now, jitter=lambda: 0.0)

    def submit(self, item):
        return self.queue.submit(f"torbox:{item}:0", submitter="owner", provider="torbox",
                                 public_ref={"item": item, "file": 0})


class ContractFile(unittest.TestCase):
    def test_the_fixture_is_the_published_contract(self):
        published = fixture(self, ROOT / "docs" / "contracts" / "state-read.v1.json")
        self.assertEqual(published.read_bytes(), COPY.read_bytes(),
                         "copy docs/contracts/state-read.v1.json to inbox/tests/fixtures/")

    def test_version_1_applies_to_the_current_schema(self):
        self.assertEqual((CONTRACT["contract"], CONTRACT["version"]), ("state-read", 1))
        with tempfile.TemporaryDirectory() as folder:
            Queue(Path(folder) / "inbox.sqlite")
            _, rows = run(ro(Path(folder) / "inbox.sqlite"), "PRAGMA user_version")
        self.assertEqual(rows, [(CONTRACT["schema_version"],)])
        self.assertEqual(CONTRACT["database"]["user_version"], CONTRACT["schema_version"])


class Queries(Case):
    """Both queries, word for word, with the columns the contract names."""

    def test_a_fresh_database_answers_both_queries(self):
        for name, query in QUERIES.items():
            with self.subTest(query=name):
                columns, rows = run(ro(self.path), query["sql"])
                self.assertEqual(columns, query["columns"])
                self.assertEqual(rows, [])

    def test_the_answers_on_the_golden_database(self):
        path = rebuild_golden(self.root)
        Queue(path)
        _, counts = run(ro(path), QUERIES["job_counts"]["sql"])
        expected = {}
        for job in GOLDEN["jobs"]:
            expected[job["state"]] = expected.get(job["state"], 0) + 1
        self.assertEqual(dict(counts), expected)
        _, files = run(ro(path), QUERIES["watch_later_files"]["sql"])
        self.assertEqual(sorted(row[0] for row in files), GOLDEN["watch_later"])

    def test_a_running_read_sees_committed_rows_without_blocking(self):
        self.submit(1)
        with self.queue._write() as db:
            db.execute("UPDATE jobs SET state='resolving'")
            self.assertTrue(os.path.exists(f"{self.path}-wal"))
            columns, rows = run(ro(self.path), QUERIES["job_counts"]["sql"])
            self.assertEqual(rows, [("queued", 1)])     # the open transaction is not visible
        self.assertEqual(run(ro(self.path), QUERIES["job_counts"]["sql"])[1], [("resolving", 1)])


class States(Case):
    """The state list and its classes against db.py and the worker's recovery pass."""

    def test_the_contract_lists_exactly_the_states_of_the_code(self):
        self.assertEqual(set(CONTRACT["states"]), set(STATES))

    def test_every_state_the_code_can_move_to_is_known(self):
        produced = {"queued"}                                        # submit() inserts 'queued'
        produced |= {target for targets in queue_module._NEXT.values() for target in targets}
        produced |= {target for moves in queue_module._CONTROLS.values() for target in moves.values()}
        literal = re.compile(r'(?:_move\(\s*db,\s*[^,()]+(?:\([^()]*\))?,|transition\(\s*[^,]+,)\s*"([a-z-]+)"')
        for source in sorted(PACKAGE.glob("*.py")):
            produced |= set(literal.findall(source.read_text()))
        self.assertEqual(produced, set(STATES))

    def test_every_state_has_a_class(self):
        self.assertTrue(set(CONTRACT["states"].values()) <= set(CONTRACT["classes"]))
        self.assertEqual(set(CONTRACT["classes"]), {"idle", "active"})

    def test_a_job_is_active_exactly_when_the_recovery_pass_picks_it(self):
        ids = {}
        for item, state in enumerate(sorted(STATES), start=1):
            ids[state] = jid = self.submit(item)
            with self.queue._write() as db:
                db.execute("UPDATE jobs SET state=? WHERE id=?", (state, jid))
        picked = {row["id"] for row in self.queue.pending()}
        for state, jid in ids.items():
            with self.subTest(state=state):
                self.assertEqual(jid in picked, CONTRACT["states"][state] == "active")

    def test_an_idle_job_with_a_control_or_an_open_dispatch_is_work_the_counts_do_not_show(self):
        cancel, dispatch = self.submit(1), self.submit(2)
        with self.queue._write() as db:
            db.execute("UPDATE jobs SET state='review', control='cancel' WHERE id=?", (cancel,))
            db.execute("UPDATE jobs SET state='failed', dispatch_status='unknown' WHERE id=?", (dispatch,))
        self.assertEqual({row["id"] for row in self.queue.pending()}, {cancel, dispatch})
        _, counts = run(ro(self.path), QUERIES["job_counts"]["sql"])
        self.assertTrue(all(CONTRACT["states"][state] == "idle" for state, _ in counts))


class Backups(Case):
    """Copy names, slot, pruning, the leftover sweep and a copy published from outside."""

    def setUp(self):
        super().setUp()
        self.backup = Backup(self.queue, self.state, clock=lambda: self.now)
        self.folder = self.state / BACKUP["folder"]
        self.health = Health(self.queue, None, SimpleNamespace(healthy=lambda: True), egress=lambda: True,
                             library=lambda: True, state=self.state, clock=lambda: self.now)

    def test_the_slot_grace_keep_and_pattern_are_the_code_defaults(self):
        hour, minute = map(int, BACKUP["slot_default"].split(":"))
        self.assertEqual(backup.SLOT, (hour, minute))
        self.assertEqual(backup.GRACE, BACKUP["grace_default"])
        self.assertEqual(backup.KEEP, BACKUP["keep"])
        self.assertEqual(backup.NAME.pattern, BACKUP["name_pattern"])
        self.assertEqual(backup.slot(at(16, 3, 29)).date().isoformat(), "2027-01-15")
        self.assertEqual(backup.slot(at(16, 3, 30)).date().isoformat(), "2027-01-16")

    def test_the_copy_is_named_and_made_as_the_contract_says(self):
        self.submit(1)
        made = self.backup.run(self.now)
        self.assertEqual(made.parent, self.folder)
        self.assertEqual(made.name, BACKUP["name_template"].format(date="2027-01-16"))
        self.assertRegex(made.name, f"^{BACKUP['name_pattern']}$")
        info = made.stat()
        self.assertEqual((stat.S_IMODE(info.st_mode), info.st_mtime), (0o600, self.now))
        self.assertEqual(sidecars(made), [])
        self.assertEqual(run(ro(made), "PRAGMA journal_mode")[1], [("delete",)])
        self.assertEqual(run(ro(made), "PRAGMA user_version")[1], [(CONTRACT["schema_version"],)])
        self.assertEqual(backup.verify(made), CONTRACT["schema_version"])

    def test_todays_copy_and_the_grace(self):
        self.folder.mkdir()
        self.now = at(16, 3, 35)
        (self.folder / BACKUP["name_template"].format(date="2027-01-15")).write_bytes(b"x")
        self.assertTrue(self.health._backup())                   # within the grace, yesterday's counts
        self.now = at(16, 3, 41)
        self.assertFalse(self.health._backup())
        today = self.folder / BACKUP["name_template"].format(date="2027-01-16")
        today.symlink_to(self.folder / BACKUP["name_template"].format(date="2027-01-15"))
        self.assertFalse(self.health._backup())                  # a link does not count
        today.unlink()
        today.write_bytes(b"")
        self.assertFalse(self.health._backup())                  # nor an empty file
        today.write_bytes(b"x")
        os.utime(today, (at(16, 3, 41), at(16, 3, 41)))
        self.assertTrue(self.health._backup())
        self.assertEqual(self.backup.status(self.now).state, "late")

    def test_the_sweep_deletes_exactly_the_contract_glob(self):
        self.folder.mkdir()
        examples = BACKUP["examples"]
        for name in examples["swept"] + examples["spared"]:
            (self.folder / name).write_bytes(b"x")
        for name in examples["swept"]:
            self.assertTrue(fnmatch.fnmatchcase(name, BACKUP["inbox_sweeps"]), name)
        for name in examples["spared"]:
            self.assertFalse(fnmatch.fnmatchcase(name, BACKUP["inbox_sweeps"]), name)
            self.assertTrue(name.startswith(BACKUP["outside_writer"]["temporary_prefix"]) or name == "notes.txt")
        self.backup.run(self.now)
        left = {path.name for path in self.folder.iterdir()}
        self.assertEqual(left, set(examples["spared"]) | {BACKUP["name_template"].format(date="2027-01-16")})

    def test_pruning_keeps_the_newest_seven_including_outside_copies(self):
        self.folder.mkdir()
        for day in range(1, 10):
            (self.folder / BACKUP["name_template"].format(date=f"2027-01-{day:02}")).write_bytes(b"x")
        self.backup.run(self.now)
        dates = sorted(path.name for path in self.folder.iterdir())
        self.assertEqual(len(dates), BACKUP["keep"])
        self.assertEqual(dates[-1], BACKUP["name_template"].format(date="2027-01-16"))
        self.assertEqual(dates[0], BACKUP["name_template"].format(date="2027-01-04"))

    def test_a_copy_published_from_outside_while_stopped_is_taken_as_the_inbox_own(self):
        self.submit(1)
        self.now = at(16, 3, 32)
        self.assertEqual(sidecars(self.path), [])                # the queue is closed
        self.folder.mkdir(mode=0o700)
        prefix = BACKUP["outside_writer"]["temporary_prefix"]
        temporary = self.folder / f"{prefix}copy.tmp"
        before = os.stat(self.path)
        source = sqlite3.connect(immutable(self.path), uri=True, autocommit=True)
        try:
            target = sqlite3.connect(temporary, autocommit=True)
            try:
                source.backup(target)
                target.execute("PRAGMA journal_mode=DELETE")
            finally:
                target.close()
        finally:
            source.close()
        after = os.stat(self.path)
        self.assertEqual((before.st_ino, before.st_size, before.st_mtime_ns),
                         (after.st_ino, after.st_size, after.st_mtime_ns))
        self.assertEqual(sidecars(self.path), [])
        self.assertEqual(backup.verify(temporary), CONTRACT["schema_version"])
        temporary.chmod(0o600)
        os.utime(temporary, (self.now, self.now))
        final = self.folder / BACKUP["name_template"].format(date="2027-01-16")
        os.replace(temporary, final)
        inode = final.stat().st_ino
        self.assertTrue(self.health._backup())
        self.assertEqual(self.backup.tick(self.now).state, "ok")
        self.assertEqual(final.stat().st_ino, inode)             # the inbox did not make another
        self.assertFalse((self.state / "markers" / backup.MARKER).exists())


class CleanClose(Case):
    """What the inbox leaves on disk when its last connection closes, and what readers leave."""

    def test_a_clean_close_leaves_only_the_database(self):
        jid = self.submit(1)
        self.queue.transition(jid, "resolving")
        Backup(self.queue, self.state, clock=lambda: self.now).run(self.now)
        Health(self.queue, None, SimpleNamespace(healthy=lambda: True), egress=lambda: True,
               library=lambda: True, state=self.state, clock=lambda: self.now)._database()
        self.assertEqual(CONTRACT["clean_close"]["database_files_left"], [self.path.name])
        files = sorted(path.name for path in self.state.iterdir() if path.is_file())
        self.assertEqual(files, CONTRACT["clean_close"]["database_files_left"])
        for name in CONTRACT["clean_close"]["absent"]:
            self.assertFalse(os.path.lexists(self.state / name), name)

    def test_a_closed_database_reads_as_immutable_and_stays_closed(self):
        jid = self.submit(1)
        _, rows = run(immutable(self.path), "PRAGMA user_version")
        self.assertEqual(rows, [(CONTRACT["schema_version"],)])
        self.assertEqual(run(immutable(self.path), QUERIES["job_counts"]["sql"])[1], [("queued", 1)])
        self.assertEqual(run(immutable(self.path), QUERIES["watch_later_files"]["sql"])[1], [])
        self.assertEqual(sidecars(self.path), [])
        self.assertEqual(self.queue.get(jid)["state"], "queued")

    def test_a_reader_that_closes_last_leaves_the_wal_until_the_inbox_opens_again(self):
        self.submit(1)
        inbox = sqlite3.connect(self.path)
        inbox.execute("SELECT count(*) FROM jobs").fetchone()
        reader = sqlite3.connect(ro(self.path), uri=True)
        reader.execute(QUERIES["job_counts"]["sql"]).fetchall()
        inbox.close()
        reader.close()
        self.assertEqual(sidecars(self.path), ["-wal", "-shm"])
        self.queue.get(self.queue.pending()[0]["id"])
        self.assertEqual(sidecars(self.path), [])


if __name__ == "__main__":
    unittest.main()
