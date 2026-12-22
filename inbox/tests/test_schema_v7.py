"""Schema 7 compatibility: the current code opens a database written by an earlier build unchanged.

`fixtures/golden-v7.sql` is a dump of a database that an earlier build filled through its own methods
with synthetic rows: a job in every state, and rows in every table that build writes.
`fixtures/golden-v7.json` holds the test values that unlock it (key, password, token, sessions).
`fixtures/make_golden_v7.py` made both and says how. Each test rebuilds the database in a
temporary folder; no database file is kept in the repository.
"""

import io
import json
import re
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from media_inbox.auth import Auth, Denied, Request
from media_inbox.cleanup import Cleanup
from media_inbox.db import STATES, Queue
from media_inbox.direct import Held
from media_inbox.inputs import Inputs
from media_inbox.limits import Limits
from media_inbox.server import Jobs
from media_inbox.torbox import TorBox

FIXTURES = Path(__file__).resolve().parent / "fixtures"
GOLDEN_SQL = FIXTURES / "golden-v7.sql"
GOLDEN = json.loads((FIXTURES / "golden-v7.json").read_text())


def rebuild_golden(folder: Path) -> Path:
    """The golden database, rebuilt from its dump in `folder`."""
    path = folder / "inbox.sqlite"
    db = sqlite3.connect(path)
    try:
        db.executescript(GOLDEN_SQL.read_text())
    finally:
        db.close()
    return path


def schema(path) -> list[tuple]:
    """sqlite_master without page numbers, with white space collapsed, sorted."""
    db = sqlite3.connect(path)
    try:
        rows = db.execute("SELECT type, name, tbl_name, sql FROM sqlite_master").fetchall()
    finally:
        db.close()
    return sorted((kind, name, table, sql and re.sub(r"\s+", " ", sql).strip()) for kind, name, table, sql in rows)


def pragma(path, name):
    db = sqlite3.connect(path)
    try:
        return db.execute(f"PRAGMA {name}").fetchall()
    finally:
        db.close()


class Golden(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = rebuild_golden(self.root)
        self.before = schema(self.path), pragma(self.path, "user_version")
        self.now = GOLDEN["clock"] + 60
        self.queue = Queue(self.path, clock=lambda: self.now, jitter=lambda: 0.0)
        self.key = self.root / "inbox_link_key"
        self.key.write_text(GOLDEN["link_key_hex"] + "\n")
        self.inputs = Inputs(self.queue, self.key)
        self.auth = Auth(self.queue, GOLDEN["origin"], GOLDEN["session_signing_key"].encode())
        self.cleanup = Cleanup(self.auth, lambda _: {"active": False, "played": True},
                               root=self.root / "library" / "temporary")
        self.api = Jobs(self.auth, self.inputs, None, SimpleNamespace(max_queue=100, submissions_per_hour=60),
                        cleanup=self.cleanup, limits=Limits(self.queue, None))
        self.device = Request(bearer=GOLDEN["device"]["token"])
        self.owner = Request(origin=GOLDEN["origin"], cookie=GOLDEN["sessions"]["owner"])

    def assertUnchanged(self):
        self.assertEqual((schema(self.path), pragma(self.path, "user_version")), self.before)
        self.assertEqual(pragma(self.path, "user_version"), [(7,)])

    def test_the_dump_is_schema_7_with_a_job_in_every_state(self):
        self.assertEqual(GOLDEN["schema_version"], 7)
        self.assertEqual({job["state"] for job in GOLDEN["jobs"]}, set(STATES))

    def test_opening_changes_neither_version_nor_schema_and_checks_pass(self):
        self.assertUnchanged()
        self.assertEqual(pragma(self.path, "integrity_check"), [("ok",)])
        self.assertEqual(pragma(self.path, "foreign_key_check"), [])

    def test_every_job_is_listed_and_read_through_the_api(self):
        status, body = self.api.handle(self.device, "GET", "/api/v1/jobs?limit=100")
        self.assertEqual(status, 200)
        listed = {job["id"]: job["state"] for job in body["jobs"]}
        self.assertEqual(listed, {job["id"]: job["state"] for job in GOLDEN["jobs"]})
        for job in GOLDEN["jobs"]:
            with self.subTest(job=job["label"]):
                status, details = self.api.handle(self.device, "GET", f"/api/v1/jobs/{job['id']}")
                self.assertEqual(status, 200)
                self.assertEqual(details["state"], job["state"])
                self.assertTrue(details["events"])
                self.assertEqual(self.queue.get(job["id"])["state"], job["state"])
        status, body = self.api.handle(self.device, "GET", "/api/v1/status")
        self.assertEqual(status, 200)
        counts = {}
        for job in GOLDEN["jobs"]:
            counts[job["state"]] = counts.get(job["state"], 0) + 1
        self.assertEqual(body["counts"], counts)
        self.assertEqual(body["limits"], GOLDEN["limits"])
        self.assertUnchanged()

    def test_the_recovery_pass_and_controls_work_on_golden_jobs(self):
        ids = {job["label"]: job["id"] for job in GOLDEN["jobs"]}
        pending = {row["id"] for row in self.queue.pending()}
        self.assertIn(ids["resolving-unknown-dispatch"], pending)
        self.assertIn(ids["review"], pending)          # its cancel is not finished yet
        self.assertNotIn(ids["failed"], pending)
        self.queue.request_control(ids["failed"], "retry")
        self.queue.finish_control(ids["failed"], "retry")
        self.assertEqual(self.queue.get(ids["failed"])["state"], "queued")
        self.queue.finish_control(ids["review"], "cancel")
        self.assertEqual(self.queue.get(ids["review"])["state"], "cancelled")
        self.assertUnchanged()

    def test_the_golden_link_decrypts_with_the_test_key(self):
        secret = self.inputs.recover(GOLDEN["direct_link"]["job"])
        self.assertEqual(secret.reveal(), GOLDEN["direct_link"]["url"])

    def test_the_owner_password_token_and_sessions_are_accepted(self):
        cookie = self.auth.login(Request(origin=GOLDEN["origin"]), password=GOLDEN["owner_password"])
        self.assertTrue(cookie.startswith("__Host-inbox="))
        with self.assertRaises(Denied):
            self.auth.login(Request(origin=GOLDEN["origin"]), password="synthetic-wrong-password")
        name = GOLDEN["device"]["name"]
        self.assertEqual(self.auth.authorize(self.device, "list"), name)
        self.assertEqual(self.auth.authorize(self.owner, "devices"), "owner")
        self.assertEqual(self.auth.authorize(Request(cookie=GOLDEN["sessions"]["device"]), "list"), name)
        self.assertEqual([row["name"] for row in self.auth.devices(self.owner)], [name])
        self.assertUnchanged()

    def test_the_saved_limits_and_holds_are_found(self):
        self.assertEqual(Limits(self.queue, None).get(), GOLDEN["limits"])
        hold = self.queue.maintenance()
        self.assertTrue(hold["paused"])
        self.assertFalse(hold["migration"])
        self.assertIsNotNone(hold["active"])           # the golden job in organising
        provider = TorBox(self.inputs, SimpleNamespace(gate=lambda *_: True), SimpleNamespace(torbox_auth="query"),
                          relay=SimpleNamespace())
        self.now = GOLDEN["provider_retry_until"] - 1
        with self.assertRaises(Held):
            provider._allowed(None)
        self.now = GOLDEN["provider_retry_until"] + 1
        provider._allowed(None)

    def test_the_watch_later_register_is_read(self):
        status, body = self.api.handle(self.owner, "POST", "/api/v1/cleanup/items", io.BytesIO(b""), 0)
        self.assertEqual(status, 200)
        self.assertEqual(sorted(item["relative"] for item in body["items"]), GOLDEN["watch_later"])


class Chain(unittest.TestCase):
    """The migration chain in db.py, run to the end and stopped after each earlier step."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def test_the_chain_from_empty_gives_the_golden_schema(self):
        Queue(self.root / "fresh.sqlite")
        self.assertEqual(pragma(self.root / "fresh.sqlite", "user_version"), [(7,)])
        self.assertEqual(schema(self.root / "fresh.sqlite"), schema(rebuild_golden(self.root)))

    def test_each_earlier_version_upgrades_to_7_with_its_rows(self):
        Queue(self.root / "fresh.sqlite")
        expected = schema(self.root / "fresh.sqlite")
        for version in range(1, 7):
            with self.subTest(version=version):
                path = self.root / f"v{version}.sqlite"
                stopped(path, version)
                self.assertEqual(pragma(path, "user_version"), [(version,)])
                counts = fill(path)
                Queue(path, clock=lambda: 1_900_000_000.0)
                self.assertEqual(pragma(path, "user_version"), [(7,)])
                self.assertEqual(schema(path), expected)
                self.assertEqual(pragma(path, "integrity_check"), [("ok",)])
                self.assertEqual(pragma(path, "foreign_key_check"), [])
                db = sqlite3.connect(path)
                try:
                    for table, count in counts.items():
                        self.assertEqual(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], count, table)
                    self.assertEqual(db.execute(
                        "SELECT id, state, cleared, provider_polls, review_action FROM jobs").fetchall(),
                        [("01SYNTHETICJOB0000000000V" + str(version), "queued", 0, 0, None)])
                finally:
                    db.close()


class _StoppingConnection:
    """Runs only the first `budget` migration scripts of Queue.__init__; the rest become no-ops."""

    def __init__(self, db, owner):
        self._db, self._owner = db, owner

    def executescript(self, script):
        if self._owner.budget <= 0:
            return None
        self._owner.budget -= 1
        return self._db.executescript(script)

    def __getattr__(self, name):
        return getattr(self._db, name)


class _StoppedQueue(Queue):
    def __init__(self, path, budget):
        self.budget = budget
        super().__init__(path)

    @contextmanager
    def _connection(self):
        with super()._connection() as db:
            yield _StoppingConnection(db, self)


def stopped(path, version):
    """A database at `version` as db.py's own chain leaves it after that step.

    Script 1 creates the base tables and script n (n >= 2) moves version n-1 to n. The chain never
    writes user_version 1 itself (script 1 leaves it at 0 and script 2 writes 2), so a version-1
    database gets its number here; db.py still has the step for it."""
    _StoppedQueue(path, version)
    if version == 1:
        db = sqlite3.connect(path)
        try:
            db.execute("PRAGMA user_version=1")
        finally:
            db.close()


def fill(path) -> dict[str, int]:
    """One synthetic row in each table that exists at this version; returns the row counts."""
    version = pragma(path, "user_version")[0][0]
    tables = {row[1] for row in schema(path) if row[0] == "table"}
    job = "01SYNTHETICJOB0000000000V" + str(version)
    rows = [
        ("secrets", "INSERT INTO secrets VALUES('synthetic-handle', x'00', 1.0)"),
        ("jobs", f"""INSERT INTO jobs(id, created_at, updated_at, submitter, state, input_sha256, provider,
                     resource_ref) VALUES('{job}', 1.0, 1.0, 'owner', 'queued', 'synthetic-digest', 'torbox',
                     '{{"item": 1, "file": 0}}')"""),
        ("events", f"INSERT INTO events(job_id, at, to_state) VALUES('{job}', 1.0, 'queued')"),
        ("files", f"INSERT INTO files(job_id, path_in_job, size, role) VALUES('{job}', 'media.mkv', 1, 'video')"),
        ("tokens", "INSERT INTO tokens(name, sha256, created_at) VALUES('synthetic-phone', 'synthetic-token-digest', 1.0)"),
        ("settings", "INSERT INTO settings VALUES('max_concurrent', '3')"),
        ("owner", "INSERT INTO owner VALUES(1, x'01', x'02')"),
        ("sessions", "INSERT INTO sessions VALUES('synthetic-session-digest', 'synthetic-phone', 2.0)"),
        ("login_attempts", "INSERT INTO login_attempts VALUES(1.0)"),
        ("temporary_files", f"""INSERT INTO temporary_files(job_id, source, relative, device, inode, size, mtime,
                                ctime) VALUES('{job}', 'media.mkv', 'Synthetic/media.mkv', 1, 2, 1, 1, 1)"""),
        ("provider_creates", "INSERT INTO provider_creates VALUES('synthetic-create', 7, 1.0)"),
        ("provider_consent", "INSERT INTO provider_consent VALUES('synthetic-consent', 'synthetic-challenge', 2.0)"),
    ]
    db = sqlite3.connect(path)
    try:
        for table, sql in rows:
            if table in tables:
                db.execute(sql)
        db.commit()
        return {table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in sorted(tables)
                if table != "sqlite_sequence"}
    finally:
        db.close()


if __name__ == "__main__":
    unittest.main()
