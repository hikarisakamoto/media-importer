"""Durable inbox queue. Network operations happen between, never inside, transactions."""

import hashlib
import json
import random
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass


_SCHEMA = """
CREATE TABLE jobs (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    created_at REAL NOT NULL, updated_at REAL NOT NULL, submitter TEXT NOT NULL,
    state TEXT NOT NULL, category_hint TEXT, title_hint TEXT, provider TEXT, kind TEXT,
    resource_ref TEXT, input_redacted TEXT, input_sha256 TEXT NOT NULL,
    secret_ref TEXT REFERENCES secrets(handle), aria2_gid TEXT UNIQUE,
    expected_size INTEGER, bytes_done INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at REAL,
    last_error_code TEXT, last_error_text TEXT, target_path TEXT, review_reason TEXT,
    control TEXT, reserved_bytes INTEGER NOT NULL DEFAULT 0 CHECK(reserved_bytes >= 0),
    dispatch_key TEXT UNIQUE, dispatch_status TEXT
);
CREATE UNIQUE INDEX one_source ON jobs(input_sha256) WHERE state != 'cancelled';
CREATE UNIQUE INDEX one_import ON jobs(state) WHERE state = 'organising';
CREATE TABLE events (
    seq INTEGER PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id), at REAL NOT NULL,
    from_state TEXT, to_state TEXT NOT NULL, detail TEXT
);
CREATE INDEX job_events ON events(job_id, seq);
CREATE TABLE files (
    job_id TEXT REFERENCES jobs(id), path_in_job TEXT, size INTEGER, sha256_partial TEXT,
    sha256_full TEXT, role TEXT, parsed TEXT, tmdb TEXT, final_path TEXT, state TEXT,
    PRIMARY KEY(job_id, path_in_job)
) WITHOUT ROWID;
CREATE TABLE tokens (
    name TEXT PRIMARY KEY, sha256 TEXT NOT NULL, created_at REAL NOT NULL,
    last_used_at REAL, revoked_at REAL
);
CREATE TABLE secrets (handle TEXT PRIMARY KEY, ciphertext BLOB NOT NULL, created_at REAL NOT NULL);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

# The migration chain: step n moves a database at version n to n + 1, and every step after the first
# sets the new number itself. The first creates the base tables; it always runs together with the
# second, in one transaction. A new step is one more entry at the end. The scripts keep the exact text
# earlier releases ran, white space included, because SQLite stores each statement as written.
_MIGRATIONS = (
    _SCHEMA,
    """
                    CREATE TABLE owner (
                        id INTEGER PRIMARY KEY CHECK(id=1), salt BLOB NOT NULL, verifier BLOB NOT NULL
                    );
                    CREATE UNIQUE INDEX token_hash ON tokens(sha256);
                    CREATE TABLE sessions (
                        digest TEXT PRIMARY KEY, device TEXT REFERENCES tokens(name), expires REAL NOT NULL
                    );
                    CREATE TABLE login_attempts (at REAL NOT NULL);
                    PRAGMA user_version=2;
                """,
    """
                    ALTER TABLE jobs ADD COLUMN auth_profile TEXT;
                    CREATE INDEX job_quota ON jobs(submitter, created_at);
                    PRAGMA user_version=3;
                """,
    """
                    ALTER TABLE jobs ADD COLUMN transfer_identity TEXT;
                    ALTER TABLE jobs ADD COLUMN transfer_name TEXT;
                    PRAGMA user_version=4;
                """,
    """
                    ALTER TABLE jobs ADD COLUMN cleared INTEGER NOT NULL DEFAULT 0;
                    DROP INDEX one_source;
                    CREATE UNIQUE INDEX one_source ON jobs(input_sha256)
                        WHERE state != 'cancelled' AND cleared=0;
                    CREATE TABLE temporary_files (
                        job_id TEXT NOT NULL REFERENCES jobs(id), source TEXT NOT NULL,
                        relative TEXT NOT NULL, device INTEGER NOT NULL, inode INTEGER NOT NULL,
                        size INTEGER NOT NULL, mtime INTEGER NOT NULL, ctime INTEGER NOT NULL,
                        removed REAL, PRIMARY KEY(job_id, source)
                    );
                    CREATE UNIQUE INDEX temporary_path ON temporary_files(relative) WHERE removed IS NULL;
                    PRAGMA user_version=5;
                """,
    """
                    ALTER TABLE jobs ADD COLUMN provider_polls INTEGER NOT NULL DEFAULT 0;
                    CREATE TABLE provider_creates (
                        digest TEXT PRIMARY KEY, item INTEGER, started REAL NOT NULL
                    );
                    CREATE TABLE provider_consent (
                        digest TEXT PRIMARY KEY, challenge TEXT NOT NULL, expires REAL NOT NULL
                    );
                    PRAGMA user_version=6;
                """,
    """
                    ALTER TABLE files ADD COLUMN device INTEGER;
                    ALTER TABLE files ADD COLUMN inode INTEGER;
                    ALTER TABLE files ADD COLUMN published_device INTEGER;
                    ALTER TABLE files ADD COLUMN published_inode INTEGER;
                    ALTER TABLE jobs ADD COLUMN review_action TEXT;
                    ALTER TABLE jobs ADD COLUMN review_snapshot TEXT;
                    CREATE INDEX duplicate_candidate ON files(size,sha256_partial);
                    PRAGMA user_version=7;
                """,
)
SCHEMA_VERSION = len(_MIGRATIONS)

_NEXT = {
    "queued": {"resolving"},
    "resolving": {"waiting-space", "pending-provider", "pending-selection", "review"},
    "pending-selection": {"resolving"},
    "pending-provider": {"resolving", "pending-selection", "waiting-space"},
    "waiting-space": {"resolving"},
    "downloading": {"link-expired", "verifying", "review"},
    "paused": set(),
    "link-expired": {"resolving"},
    "verifying": {"organising", "review", "quarantine"},
    "organising": {"imported", "review", "quarantine", "waiting-library"},
    "waiting-library": {"organising"},
    "review": {"organising"},
    "quarantine": {"review"},
    "failed": set(),
}
_DISPATCHABLE = {"resolving", "pending-provider", "waiting-space"}
STATES = frozenset(_NEXT) | {"cancelled", "imported"}
_CONTROLS = {
    "pause": {"downloading": "paused"},
    "resume": {"paused": "downloading"},
    "retry": {"failed": "queued"},
    "keep": {state: "review" for state in ("downloading", "paused", "link-expired", "failed")},
    "cancel": {state: "cancelled" for state in _NEXT if state != "organising"},
}
# The last_error_code of a download the engine poll paused itself because a gate closed (`Queue.hold`).
# Such a job is `paused` with the inbox's own resume pending; a job that leaves `paused` drops the code.
PAUSED_BY_INBOX = "paused-by-inbox"


class SchemaVersionError(RuntimeError):
    """The database's schema number is one this release cannot open, usually a newer release's."""

    def __init__(self, found, supported):
        self.found, self.supported = found, supported
        super().__init__(f"database schema version {found} is not supported: "
                         f"this release opens versions 0 to {supported}")


class Conflict(ValueError):
    """The job changed or this action is not allowed in its current state."""


class Duplicate(Conflict):
    def __init__(self, job_id):
        self.job_id = job_id
        super().__init__(job_id)


class Capacity(Conflict):
    """Admission limit reached."""


@dataclass(frozen=True)
class Admission:
    max_queue: int
    per_hour: int
    category: str
    title: str | None
    canary: bool = False

    def check(self, db, submitter, now):
        if db.execute("SELECT COUNT(*) FROM jobs WHERE submitter=? AND created_at>?",
                      (submitter, now - 3600)).fetchone()[0] >= self.per_hour:
            raise Capacity("rate-limit")
        if db.execute("SELECT COUNT(*) FROM jobs WHERE state NOT IN ('cancelled','imported','failed')"
                      ).fetchone()[0] >= self.max_queue:
            raise Capacity("queue-full")


def _ulid(now):
    value = (int(now * 1000) << 80) | secrets.randbits(80)
    alphabet = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
    return "".join(alphabet[(value >> shift) & 31] for shift in range(125, -1, -5))


class Queue:
    def __init__(self, path, *, clock=time.time, jitter=random.random):
        self.path, self.clock, self.jitter = path, clock, jitter
        with self._connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if not 0 <= version <= SCHEMA_VERSION:
                raise SchemaVersionError(version, SCHEMA_VERSION)
            # Explicit autocommit mode keeps executescript inside our BEGIN.
            for script in _MIGRATIONS[version:]:
                db.executescript(script)
            db.execute("COMMIT")

    @contextmanager
    def _connection(self):
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            yield db

    @contextmanager
    def _write(self):
        # Acquire the writer lock before checking state, including across processes.
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.execute("COMMIT")
            # Closing without COMMIT on any exception rolls back the entire change.

    @staticmethod
    def _get(db, job_id):
        row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise KeyError(job_id)
        return row

    def get(self, job_id):
        with self._connection() as db:
            return self._get(db, job_id)

    def pending(self):
        """Recover in submission order, including intents requiring reconciliation."""
        with self._connection() as db:
            return db.execute("""
                SELECT * FROM jobs WHERE control IS NOT NULL OR dispatch_status = 'unknown'
                OR (state NOT IN ('cancelled','imported','failed','review','quarantine',
                                  'paused','pending-selection')
                    AND (next_attempt_at IS NULL OR next_attempt_at <= ?))
                ORDER BY seq
            """, (self.clock(),)).fetchall()

    @staticmethod
    def _maintenance(db):
        row = db.execute("SELECT value FROM settings WHERE key='imports'").fetchone()
        active = db.execute("SELECT id FROM jobs WHERE state='organising'").fetchone()
        mode = row[0] if row else None
        return {"paused": mode is not None, "migration": mode not in (None, "pause"),
                "canary": None if mode in (None, "pause", "migration") else mode,
                "active": active[0] if active else None}

    def maintenance(self, mode=None):
        with self._write() as db:
            if mode == "resume":
                db.execute("DELETE FROM settings WHERE key='imports'")
            elif mode in ("pause", "migration"):
                # Repeated pause requests must never reopen a consumed canary slot.
                if not self._maintenance(db)["migration"]:
                    db.execute("INSERT OR REPLACE INTO settings VALUES('imports',?)", (mode,))
            elif mode is not None:
                raise ValueError
            return self._maintenance(db)

    def submit(self, canonical_source, *, submitter, provider=None, public_ref=None, seal=None,
               admission=None):
        """Only numeric TorBox references may be stored in the clear."""
        if provider == "torbox":
            if (not isinstance(public_ref, dict) or set(public_ref) not in ({"item"}, {"item", "file"})
                    or any(type(v) is not int or v < 0 for v in public_ref.values()) or seal is not None):
                raise ValueError("Invalid provider reference")
        elif provider not in (None, "direct") or public_ref is not None:
            raise ValueError("Invalid source")
        if (provider == "direct") != (seal is not None):
            raise ValueError("Invalid storage policy")
        digest = hashlib.sha256(canonical_source.encode()).hexdigest()
        with self._write() as db:
            hold = self._maintenance(db)
            canary = bool(admission and admission.canary)
            if canary != hold["migration"] or (canary and (
                    submitter != "owner" or hold["active"] or hold["canary"])):
                raise Conflict("Submission gate closed")
            duplicate = db.execute(
                "SELECT id FROM jobs WHERE input_sha256=? AND state != 'cancelled' AND cleared=0", (digest,)
            ).fetchone()
            if duplicate:
                raise Duplicate(duplicate["id"])
            now = self.clock()
            if admission:
                admission.check(db, submitter, now)
            job_id = _ulid(now)
            if canary:
                db.execute("UPDATE settings SET value=? WHERE key='imports'", (job_id,))
            handle = None
            if seal is not None:
                handle = secrets.token_hex(16)
                db.execute("INSERT INTO secrets VALUES(?,?,?)", (handle, seal(job_id, digest), now))
            db.execute("""
                INSERT INTO jobs(id, created_at, updated_at, submitter, state, input_sha256,
                                 provider, secret_ref, input_redacted, resource_ref)
                VALUES(?,?,?,?, 'queued', ?, ?, ?, ?, ?)
            """, (job_id, now, now, submitter, digest, provider, handle, provider,
                  None if public_ref is None else json.dumps(public_ref, allow_nan=False)))
            if admission:
                db.execute("UPDATE jobs SET category_hint=?, title_hint=? WHERE id=?",
                           (admission.category, admission.title, job_id))
            db.execute("INSERT INTO events(job_id,at,to_state) VALUES(?,?,'queued')", (job_id, now))
            return job_id

    def forget(self, job_id):
        """Let the source of an imported job be submitted again: set `cleared`, which the duplicate
        rule above and the `one_source` index ignore. The owner's word that the job's file left the
        library by other means. The job stays imported and listed, and no file or file record changes;
        a job already cleared is left as it is."""
        with self._write() as db:
            job = self._get(db, job_id)
            if job["state"] != "imported":
                raise Conflict("Not imported")
            if not job["cleared"]:
                db.execute("UPDATE jobs SET cleared=1 WHERE id=?", (job_id,))

    def _move(self, db, job, target, **changes):
        if target == "verifying" and job["expected_size"]:
            changes["bytes_done"] = job["expected_size"]
        if target == "organising":
            hold = self._maintenance(db)
            if hold["active"] or (hold["paused"] and job["id"] != hold["canary"]):
                raise Conflict("Import busy or held")
        if target in {"cancelled", "imported", "review", "quarantine", "failed"}:
            changes["reserved_bytes"] = 0
        if target != "paused" and changes.get("last_error_code", job["last_error_code"]) == PAUSED_BY_INBOX:
            changes["last_error_code"] = None
        now = self.clock()
        changes.update(updated_at=now, state=target)
        changes.setdefault("next_attempt_at", None)
        # Column names come only from the methods below, never caller data.
        fields = ", ".join(f"{key}=?" for key in changes)
        db.execute(f"UPDATE jobs SET {fields} WHERE id=?", (*changes.values(), job["id"]))
        if job["secret_ref"] and target in {"cancelled", "imported"}:
            db.execute("UPDATE jobs SET secret_ref=NULL WHERE id=?", (job["id"],))
            db.execute("DELETE FROM secrets WHERE handle=?", (job["secret_ref"],))
        db.execute("INSERT INTO events(job_id,at,from_state,to_state) VALUES(?,?,?,?)",
                   (job["id"], now, job["state"], target))

    @staticmethod
    def _ready(job):
        if job["control"] or job["dispatch_status"] == "unknown":
            raise Conflict("Reconcile pending intent first")

    def transition(self, job_id, target):
        with self._write() as db:
            job = self._get(db, job_id)
            self._ready(job)
            if target not in _NEXT.get(job["state"], ()):
                raise Conflict("Illegal transition")
            if job["next_attempt_at"] is not None and job["next_attempt_at"] > self.clock():
                raise Conflict("Retry not due")
            self._move(db, job, target)

    def wait_library(self, job_id):
        with self._write() as db:
            job = self._get(db, job_id)
            self._ready(job)
            if job["state"] != "organising":
                raise Conflict("Not organising")
            self._move(db, job, "waiting-library", next_attempt_at=self.clock() + 600)

    def wait_provider(self, job_id):
        with self._write() as db:
            job = self._get(db, job_id)
            self._ready(job)
            if job["state"] != "resolving":
                raise Conflict("Not resolving")
            n = job["provider_polls"]
            self._move(db, job, "pending-provider", provider_polls=n + 1,
                       next_attempt_at=self.clock() + min(900, 30 * 2 ** min(n, 5)))

    def recheck_direct(self, job_id):
        """A terminal GET failure needs a fresh probe, even if HEAD was successful."""
        with self._write() as db:
            job = self._get(db, job_id)
            self._ready(job)
            if job["state"] != "downloading":
                raise Conflict("No transfer")
            self._move(db, job, "link-expired", last_error_code="recheck-source")

    def reject_source(self, job_id, code):
        with self._write() as db:
            job = self._get(db, job_id)
            self._ready(job)
            if job["state"] != "resolving" or code not in {
                    "link-expired-resubmit", "object-missing", "source-unavailable",
                    "invalid-response", "unsafe-source",
                    "provider-denied", "provider-key-exposed", "provider-unavailable"}:
                raise Conflict("Invalid source failure")
            self._move(db, job, "failed", last_error_code=code)

    def review_dispatch(self, job_id, code):
        """Hand a job whose dispatch failed for a reason of its own to a person, as `review` with
        `code`. A job that moved on, has a control pending or an unknown dispatch is left to the
        engine poll: returns False and changes nothing."""
        with self._write() as db:
            job = self._get(db, job_id)
            if job["state"] != "resolving" or job["control"] or job["dispatch_status"] == "unknown":
                return False
            self._move(db, job, "review", review_reason=code)
            return True

    def prepare_dispatch(self, job_id, reserved_bytes, *, name=None, identity=None, storage=None):
        """Return the committed aria2 GID. Even a crash before send requires reconciliation."""
        with self._write() as db:
            job = self._get(db, job_id)
            self._ready(job)
            if job["state"] not in _DISPATCHABLE or type(reserved_bytes) is not int or reserved_bytes < 0:
                raise Conflict("Invalid dispatch")
            if storage is not None and not storage.admit(db, job_id, name, reserved_bytes):
                if job["state"] != "waiting-space":
                    self._move(db, job, "waiting-space", reserved_bytes=0)
                return None
            if job["transfer_name"] is not None and (
                name != job["transfer_name"] or reserved_bytes != job["expected_size"]
                or identity != job["transfer_identity"]
            ):
                raise Conflict("Transfer identity changed")
            key = secrets.token_hex(8)
            db.execute("""
                UPDATE jobs SET dispatch_key=?, dispatch_status='unknown', reserved_bytes=?,
                                transfer_name=?, transfer_identity=?, expected_size=?,
                                updated_at=? WHERE id=?
            """, (key, reserved_bytes, name, identity, reserved_bytes, self.clock(), job_id))
            return key

    def reconcile(self, job_id, key, *, found):
        """Only report absence after checking active, waiting and stopped GIDs."""
        if type(found) is not bool:
            raise Conflict("Dispatch outcome still unknown")
        with self._write() as db:
            job = self._get(db, job_id)
            if job["dispatch_status"] != "unknown" or job["dispatch_key"] != key:
                raise Conflict("Stale dispatch")
            if found:
                self._move(db, job, "downloading", aria2_gid=key, dispatch_status="confirmed")
            else:
                db.execute("""UPDATE jobs SET dispatch_status='absent', reserved_bytes=0,
                              updated_at=? WHERE id=?""", (self.clock(), job_id))

    def request_control(self, job_id, action):
        """Store a control for the engine poll. The same control again while it is pending is
        already done; a different one is refused until the pending one is finished. On a job the
        inbox paused itself (`held`), a person's control first withdraws the inbox's own resume, so
        the job is theirs: Pause leaves it paused, the others then apply as to any paused job."""
        with self._write() as db:
            job = self._get(db, job_id)
            if self.held(job) and action in _CONTROLS:
                db.execute("UPDATE jobs SET control=NULL, last_error_code=NULL, updated_at=? WHERE id=?",
                           (self.clock(), job_id))
                if action == "pause":
                    return
                job = self._get(db, job_id)
            if action and job["control"] == action and job["dispatch_status"] != "unknown":
                return
            self._ready(job)
            if job["state"] not in _CONTROLS.get(action, {}):
                raise Conflict("Invalid control")
            if job["review_snapshot"] or job["state"] == "verifying":
                raise Conflict("Review in progress")
            if db.execute("SELECT 1 FROM files WHERE job_id=? AND final_path IS NOT NULL",
                          (job_id,)).fetchone():
                raise Conflict("Recover placement first")
            db.execute("UPDATE jobs SET control=?, updated_at=? WHERE id=?",
                       (action, self.clock(), job_id))

    @staticmethod
    def held(job):
        """True for a job the engine poll paused itself and will resume by itself (`hold`)."""
        return (job["state"] == "paused" and job["control"] == "resume"
                and job["last_error_code"] == PAUSED_BY_INBOX)

    def hold(self, job_id, key):
        """The engine poll paused the transfer `key` of a downloading job because a gate closed, and
        the engine now shows it paused. The job moves to `paused` with a resume already requested in
        the inbox's name and the code PAUSED_BY_INBOX. The engine poll carries that resume out as it
        does a person's, once every gate is open again. A stored control is what a reader of the
        database already treats as work the inbox still has to do, and an earlier release reads the
        row as a paused job whose Resume is pending."""
        with self._write() as db:
            job = self._get(db, job_id)
            self._ready(job)
            if job["state"] != "downloading" or key is None or job["aria2_gid"] != key:
                raise Conflict("No transfer")
            self._move(db, job, "paused", control="resume", last_error_code=PAUSED_BY_INBOX)

    def finish_control(self, job_id, action):
        with self._write() as db:
            job = self._get(db, job_id)
            if not action or action != job["control"]:
                raise Conflict("Stale control")
            target = _CONTROLS[action][job["state"]]
            self._move(db, job, target, control=None, attempts=0 if action == "retry" else job["attempts"],
                       last_error_code=None if action == "retry" else job["last_error_code"])

    def fail_attempt(self, job_id, *, retry_after=0):
        """Record a confirmed failure. Retry-After is a minimum delay in seconds."""
        with self._write() as db:
            job = self._get(db, job_id)
            self._ready(job)
            if job["state"] not in _DISPATCHABLE | {"downloading"}:
                raise Conflict("No active attempt")
            attempts = job["attempts"] + 1
            if attempts >= 8:
                self._move(db, job, "failed", attempts=attempts, last_error_code="retry-exhausted")
            else:
                delay = min(3600, 60 * 2 ** (attempts - 1) * (1 + self.jitter() * 0.1))
                self._move(db, job, "queued", attempts=attempts, reserved_bytes=0, last_error_code=None,
                           next_attempt_at=self.clock() + max(delay, retry_after))
