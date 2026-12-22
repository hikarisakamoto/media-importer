"""Nightly online backup of the inbox database.

At the daily slot (`BACKUP_SLOT_UTC`, 03:30 by default), copy the live WAL database with the SQLite online
backup API into `/state/backup/inbox-<date>.sqlite`, verify the copy, publish it by atomic
rename and keep seven generations. The slot is meant to come shortly before an external backup
picks up `/state`; the grace (`BACKUP_GRACE_SECONDS`, 600 by default) is how long after the slot
that external backup waits. A copy is named after the slot it serves, not the moment it was written, so a
catch-up after sleep or downtime fills the missed slot and an older generation is never taken
for today's.

The worker calls `tick()` from its loop. `status()` reports, from the files alone:
`ok`, `late` (today's copy was written after the grace ran out), `stale` (no copy for the
latest slot) or `failed` (the last attempt failed). A non-ok state is also written to
`/state/markers/inbox-backup` for a host monitor; a stopped inbox writes nothing, so a
monitor should also check that a file for today's date exists.

Errors carry a fixed reason code, never paths or data. Importing performs no I/O.
"""

import argparse
import os
import re
import secrets
import sqlite3
import sys
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

SLOT = (3, 30)                # default slot, UTC hour and minute
GRACE = 600                   # default seconds after the slot before a copy counts as late
RETRY_AFTER = 900             # wait after a failed attempt
KEEP = 7
NAME = re.compile(r"inbox-(\d{4}-\d{2}-\d{2})\.sqlite")
MARKER = "inbox-backup"


class BackupError(RuntimeError):
    """A failed backup step; the message is a fixed reason code."""


@dataclass(frozen=True, slots=True)
class Status:
    state: str                # ok, late, stale, failed
    expected: date            # the slot date a fresh copy must carry
    newest: date | None       # newest published generation
    error: str | None = None


def slot(now: float, at: tuple[int, int] = SLOT) -> datetime:
    """The latest daily slot `at` (UTC hour and minute) at or before `now`."""
    moment = datetime.fromtimestamp(now, UTC)
    start = moment.replace(hour=at[0], minute=at[1], second=0, microsecond=0)
    return start if moment >= start else start - timedelta(days=1)


def generations(directory: Path) -> list[tuple[date, Path]]:
    """Published copies, newest first."""
    found = []
    for path in directory.glob("inbox-*.sqlite"):
        match = NAME.fullmatch(path.name)
        if match:
            try:
                found.append((date.fromisoformat(match[1]), path))
            except ValueError:
                pass
    return sorted(found, reverse=True)


def verify(path: Path, version: int | None = None) -> int:
    """Open read-only and require a clean integrity and foreign key check. Returns the
    schema version (PRAGMA user_version), which must match `version` when given."""
    try:
        uri = path.resolve().as_uri() + "?mode=ro"
        db = sqlite3.connect(uri, uri=True, autocommit=True)
        try:
            ok = db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            ok = ok and not db.execute("PRAGMA foreign_key_check").fetchall()
            found = db.execute("PRAGMA user_version").fetchone()[0]
            ok = ok and db.execute("SELECT 1 FROM sqlite_schema WHERE name='jobs'").fetchone() is not None
        finally:
            db.close()
    except (sqlite3.Error, OSError):
        raise BackupError("integrity") from None
    if not ok:
        raise BackupError("integrity")
    if found == 0 or (version is not None and found != version):
        raise BackupError("version")
    return found


def _copy(source: sqlite3.Connection, target: Path) -> None:
    """One-step online copy: a consistent WAL snapshot while writers continue."""
    db = sqlite3.connect(target, autocommit=True)
    try:
        source.backup(db)
        db.execute("PRAGMA journal_mode=DELETE")  # a standalone file without -wal/-shm
    finally:
        db.close()


def _fsync(path: Path, directory: bool = False) -> None:
    fd = os.open(path, os.O_RDONLY | (os.O_DIRECTORY if directory else 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Backup:
    def __init__(self, queue, state_dir: Path = Path("/state"), *, clock=time.time, keep: int = KEEP,
                 at: tuple[int, int] = SLOT, grace: int = GRACE):
        self.queue, self.clock, self.keep = queue, clock, keep
        self.at, self.grace = at, grace
        self.directory = Path(state_dir) / "backup"
        self.marker = Path(state_dir) / "markers" / MARKER
        self.error: str | None = None
        self._failed_at: float | None = None

    def path(self, day: date) -> Path:
        return self.directory / f"inbox-{day.isoformat()}.sqlite"

    def run(self, now: float | None = None) -> Path:
        """Copy, verify and publish the generation for the latest slot, then prune.
        On failure the previous generations stay untouched."""
        now = self.clock() if now is None else now
        final = self.path(slot(now, self.at).date())
        temporary = self.directory / f".inbox-{secrets.token_hex(4)}.tmp"
        try:
            try:
                self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                for leftover in self.directory.glob(".inbox-*.tmp*"):
                    leftover.unlink(missing_ok=True)
            except OSError:
                raise BackupError("directory") from None
            try:
                with self.queue._connection() as source:
                    version = source.execute("PRAGMA user_version").fetchone()[0]
                    _copy(source, temporary)
            except (sqlite3.Error, OSError):
                raise BackupError("copy") from None
            verify(temporary, version)
            try:
                temporary.chmod(0o600)
                os.utime(temporary, (now, now))  # mtime records when the copy was made
                _fsync(temporary)
                os.replace(temporary, final)
                _fsync(self.directory, directory=True)
            except OSError:
                raise BackupError("publish") from None
        except BackupError as error:
            self.error, self._failed_at = str(error), now
            raise
        finally:
            for name in (temporary, Path(f"{temporary}-journal"), Path(f"{temporary}-wal"), Path(f"{temporary}-shm")):
                name.unlink(missing_ok=True)
        self.error = self._failed_at = None
        for _, old in generations(self.directory)[self.keep:]:
            old.unlink(missing_ok=True)
        return final

    def status(self, now: float | None = None) -> Status:
        now = self.clock() if now is None else now
        start = slot(now, self.at)
        found = generations(self.directory) if self.directory.is_dir() else []
        newest = found[0][0] if found else None
        current = self.path(start.date())
        if current.is_file():
            late = current.stat().st_mtime > start.timestamp() + self.grace
            return Status("late" if late else "ok", start.date(), newest)
        return Status("failed" if self.error else "stale", start.date(), newest, self.error)

    def tick(self, now: float | None = None) -> Status:
        """Back up when the latest slot has no copy (including a missed start), retrying
        a failure after RETRY_AFTER, and refresh the marker."""
        now = self.clock() if now is None else now
        if self.status(now).state in ("stale", "failed") and (
            self._failed_at is None or now - self._failed_at >= RETRY_AFTER
        ):
            try:
                self.run(now)
            except BackupError:
                pass
        status = self.status(now)
        self._mark(status)
        return status

    def _mark(self, status: Status) -> None:
        if status.state == "ok":
            try:
                self.marker.unlink(missing_ok=True)
            except OSError:
                pass
            return
        text = f"{status.state} expected={status.expected} newest={status.newest} error={status.error}\n"
        temporary = self.marker.with_name(f".{MARKER}.tmp")
        try:
            self.marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            temporary.write_text(text)
            os.replace(temporary, self.marker)
        except OSError:
            pass  # a monitor that checks for today's file still sees a missing copy


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify an inbox backup copy (read-only).", allow_abbrev=False)
    parser.add_argument("--verify", type=Path, required=True, metavar="FILE")
    args = parser.parse_args(argv)
    try:
        version = verify(args.verify)
    except BackupError as error:
        print(f"backup: {error}", file=sys.stderr)
        return 1
    print(f"backup: ok (schema version {version})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
