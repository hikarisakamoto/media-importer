"""Readiness checks behind `/healthz` and `/api/v1/healthz`.

`Health.check()` returns one boolean per name in `CHECKS`, always all of them, in that order:

    database  a write transaction on the queue database commits within DB_WAIT seconds
    aria2     the engine answers `aria2.getVersion` over the private RPC, proves it enforces the
              reservation (`Rpc.ensure_guard`: `getGlobalOption` lists `expected-size`), and the
              last dispatch poll recorded no transfer in it that no job owns (`aria2.ORPHANS`)
    egress    the injected callable says outbound traffic is still filtered
    library   the injected callable says the library gate holds (cached by its owner)
    storage   `storage.healthy()`: staging within its cap, floor free, not read-only
    backup    a database copy exists for the latest daily backup slot (allowing the grace to make it)

A check is True only when its probe returns exactly True in time. A raised error, any other
value and a probe that has not answered after `timeout` seconds are all False.

Every probe runs in its own daemon thread, at most one per check: while one is still running,
later calls wait for that same run until its deadline and start nothing new. The checks run side
by side, so `check()` takes about `timeout` at worst however many of them hang, and a hung call
costs one thread, not one per poll.

This module never touches the library: that check is the callable's answer alone, so an idle
health loop reads nothing from the library disk.

For each failing check except `backup` (the nightly backup writes `inbox-backup` itself) the
host monitor finds `state/markers/inbox-<check>` holding `unhealthy since=<UTC time>`, the time
of the first failed poll; the file goes when the check passes again. Markers and results carry
no error text, path or address. Importing performs no I/O.
"""

import os
import sqlite3
import stat
import threading
import time
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .aria2 import ORPHANS
from .backup import GRACE, SLOT, slot

CHECKS = ("database", "aria2", "egress", "library", "storage", "backup")
MARKED = CHECKS[:-1]
TIMEOUT = 3.0    # seconds for all checks together; below the Compose probe's four
DB_WAIT = 2.0    # seconds to wait for the database's writer lock
MARK_WAIT = 1.0  # seconds to wait for the marker files


class _Run:
    def __init__(self):
        self.started, self.done, self.ok = time.monotonic(), threading.Event(), False


class _Probe:
    """One check, run in at most one thread at a time; callers share the run in flight."""

    def __init__(self, name, work):
        self.name, self.work, self.lock, self.run = name, work, threading.Lock(), None

    def start(self) -> _Run:
        with self.lock:
            if self.run is None or self.run.done.is_set():
                self.run = run = _Run()
                try:
                    threading.Thread(target=self._work, args=(run,), name=f"health-{self.name}", daemon=True).start()
                except RuntimeError:
                    run.done.set()  # no thread to be had: a failure
            return self.run

    def _work(self, run):
        try:
            run.ok = self.work() is True
        except Exception:  # any fault means not healthy; nothing of it is kept
            pass
        finally:
            run.done.set()


def _wait(run: _Run, seconds: float) -> bool:
    return run.done.wait(max(0.0, run.started + seconds - time.monotonic())) and run.ok


class Health:
    def __init__(self, queue, rpc, storage, *, egress, library, state=Path("/state"), clock=time.time,
                 timeout=TIMEOUT, backup_at=SLOT, backup_grace=GRACE):
        self.queue, self.rpc, self.clock, self.timeout = queue, rpc, clock, timeout
        self.backup_at, self.backup_grace = backup_at, backup_grace
        self.backups, self.markers = Path(state) / "backup", Path(state) / "markers"
        work = {"database": self._database, "aria2": self._aria2, "egress": egress, "library": library,
                "storage": storage.healthy, "backup": self._backup}
        self._probes = [_Probe(name, work[name]) for name in CHECKS]
        self._marking = _Probe("markers", self._mark)
        self._latest = dict.fromkeys(CHECKS, False)

    def check(self) -> dict[str, bool]:
        runs = [probe.start() for probe in self._probes]
        self._latest = results = {name: _wait(run, self.timeout) for name, run in zip(CHECKS, runs)}
        _wait(self._marking.start(), MARK_WAIT)
        return results

    def _database(self) -> bool:
        # mode=rw: a missing database is a failure, not a reason to create an empty one.
        uri = Path(self.queue.path).resolve().as_uri() + "?mode=rw"
        db = sqlite3.connect(uri, uri=True, timeout=DB_WAIT, autocommit=True)
        try:
            db.execute("BEGIN IMMEDIATE")
            db.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('health', ?)", (str(int(self.clock())),))
            db.execute("COMMIT")
        finally:
            db.close()
        return True

    def _aria2(self) -> bool:
        reply = self.rpc.call("getVersion")
        if not (isinstance(reply, dict) and isinstance(reply.get("version"), str) and reply["version"]):
            return False
        self.rpc.ensure_guard(fresh=True)  # raises unless the engine enforces the reservation
        # mode=ro: reading the poll's record must never create a database.
        uri = Path(self.queue.path).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=DB_WAIT)) as db:
            row = db.execute("SELECT value FROM settings WHERE key=?", (ORPHANS,)).fetchone()
        return row is None or row[0] == "0"

    def _backup(self) -> bool:
        now = self.clock()
        start = slot(now, self.backup_at)
        days = [start.date()]
        if now < start.timestamp() + self.backup_grace:  # tonight's copy is still being made
            days.append((start - timedelta(days=1)).date())
        for day in days:
            try:
                info = os.lstat(self.backups / f"inbox-{day.isoformat()}.sqlite")
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode) and info.st_size > 0:
                return True
        return False

    def _mark(self) -> None:
        results = self._latest
        since = datetime.fromtimestamp(self.clock(), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        for name in MARKED:
            marker = self.markers / f"inbox-{name}"
            try:
                if results[name]:
                    marker.unlink(missing_ok=True)
                elif not os.path.lexists(marker):  # an existing marker keeps the first failure's time
                    temporary = marker.with_name(f".inbox-{name}.tmp")
                    self.markers.mkdir(mode=0o700, parents=True, exist_ok=True)
                    temporary.write_text(f"unhealthy since={since}\n")
                    os.replace(temporary, marker)
            except OSError:
                pass  # the result still says so; the next poll tries again
