"""Single-worker dispatch and recovery. No provider URLs in durable state or diagnostics.

A download reaches the engine only when the engine proves it enforces the reservation
(`Rpc.ensure_guard`) and the last poll found no transfer in it that no job owns (those are paused,
counted and recorded under `ORPHANS`). Either condition holds new work like a closed egress gate:
`Driver.gate` answers False, so the fetchers start nothing, and `dispatch` raises `NotReady` (an
`RpcError`, never a `Conflict`), so the worker's pass ends and every job stays pending. Each download
is added paused and started only after the engine shows it carries the size and ETag that were sent
(`Rpc.start_guarded`); a download without them is removed unstarted and counts as a failed attempt,
as does an `addUri` the engine refuses.

When a gate lapses (the egress proof, or the staging storage's health) the poll pauses every active
transfer. A transfer it paused that way, and that still has the size it was given, is then recorded
with `Queue.hold`: the job waits as `paused` with a resume of the inbox's own pending. That resume
runs on the path a person's Resume takes, once the egress gate, the storage and the engine's
readiness (`Driver.gate`) are all open again. A pause a person asked for is never resumed here.

Log lines go to standard error as `media-inbox: <event> (<code>)` and carry only fixed codes and
counts, never a URL or engine text.
"""

import hashlib
import re
import sqlite3
import stat
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .db import PAUSED_BY_INBOX, Conflict, Queue
from .discard import discard
from .egress import enforced
from .rpc import RpcError, RpcRefused, Unguarded
from .security import Vetted

ORPHANS = "aria2.orphans"  # settings key: live engine transfers no job owns, as last counted by a poll
HELD_REPEAT = 3600.0  # seconds before a dispatch still held for the same reason logs it again


class NotReady(RpcError):
    """The engine may not get a new download now: it does not prove the reservation guard, or it holds
    transfers no job owns. An `RpcError`, so a worker pass treats it like an engine outage."""

    text = "aria2 not ready"


def _log(event, code):
    print(f"media-inbox: {event} ({code})", file=sys.stderr, flush=True)


@dataclass(frozen=True)
class Transfer:
    source: Vetted = field(repr=False)
    name: str
    size: int
    # Provider-scoped strong validator, not a weak ETag or an expiry token.
    validator: str | None = field(repr=False)
    range_verified: bool
    etag: str | None = field(default=None, repr=False)
    splits: int = 1
    # The source's Last-Modified date when one usable date was seen. Only a provider without an ETag
    # reads it (torbox.py); the engine never gets it.
    modified: str | None = field(default=None, repr=False)

    def identity(self):
        if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._ -]{0,199}", self.name)
                or self.name.endswith((".", " ", ".aria2"))
                or type(self.size) is not int or not 0 < self.size < 2**63):
            raise Conflict("Invalid transfer metadata")
        if not self.validator or self.validator.startswith("W/"):
            return None
        return hashlib.sha256(self.validator.encode()).hexdigest()


def _size(path, *, directory=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if directory:
        if stat.S_ISDIR(info.st_mode):
            return info.st_size
    elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
        return info.st_size
    raise Conflict("Unsafe staging path")


def classify(code):
    # 22 includes 403 and 410 but does not prove expiry. Re-probe outside RPC.
    if code in {"22", "24", "3"}:
        return "recheck-source"
    if code == "9":
        return "space"
    if code in {"2", "5", "6", "19", "29"}:
        return "retry"
    return "review"


def _fits(job, row):
    """The engine reports no other length than the one reserved, and has written no more than it."""
    return (int(row["totalLength"]) in (0, job["expected_size"])
            and int(row["completedLength"]) <= job["expected_size"])


class Driver:
    def __init__(self, queue, rpc, *, storage, gate=enforced, incoming=Path("/data/downloads/incoming"),
                 clock=time.monotonic):
        self.queue, self.rpc, self.egress = queue, rpc, gate
        self.storage = storage
        self.incoming, self.clock = incoming, clock
        self.next_poll = 0
        self.lock = threading.Lock()
        self.orphans = None  # unowned live transfers at the last poll; None before the first one
        self.held_at = None  # clock time of the last "dispatch held" line; None while not held
        self.pausing = set()  # transfers this process paused because a gate closed, until seen paused

    @property
    def gate(self):
        """What the fetchers ask before any work towards a new download: True only when the egress
        gate (the callable given as `gate`) is True and the engine is ready (`_ready`). Assigning a
        callable replaces the egress part; readiness is always asked too."""
        return self._gate

    @gate.setter
    def gate(self, egress):
        self.egress = egress

    def _gate(self, job_id, size):
        return self.egress(job_id, size) is True and self._ready_now()

    def _check(self, job_id, size):
        if self.egress(job_id, size) is not True:
            raise Conflict("Transfer gates closed")

    def _ready(self):
        """Raise `NotReady` while unowned transfers are recorded or the engine does not prove the guard."""
        if self.orphans:
            raise NotReady
        try:
            self.rpc.ensure_guard()
        except Unguarded:
            now = self.clock()
            if self.held_at is None or now - self.held_at >= HELD_REPEAT:
                self.held_at = now
                _log("dispatch held", "engine-unguarded")
            raise NotReady from None
        self.held_at = None

    def _ready_now(self):
        """`_ready` as a yes or no: False while it would raise, an engine that does not answer included."""
        try:
            self._ready()
        except RpcError:
            return False
        return True

    def _discard(self, gid):
        """Remove a download that never started, and its result if the engine kept one."""
        self.rpc.call("forceRemove", gid)
        try:
            self.rpc.call("removeDownloadResult", gid)
        except RpcRefused:
            pass  # a download removed while waiting leaves no result behind

    def _refused(self, job_id, gid, code):
        """The engine answered but holds no transfer for this intent: a failed attempt, counted."""
        if gid in self.rpc.snapshot():
            raise RpcError  # not settled yet: the poll reconciles the intent
        self.queue.reconcile(job_id, gid, found=False)
        self.queue.fail_attempt(job_id)
        _log("dispatch failed", code)

    def _start(self, job_id, gid, options):
        """Start the paused download `gid` if it carries the reservation; True when it was started."""
        try:
            self.rpc.start_guarded(gid, options)
        except Unguarded:
            self._discard(gid)
            self._refused(job_id, gid, "download-unguarded")
            return False
        return True

    def dispatch(self, job_id, transfer):
        with self.lock:
            return self._dispatch(job_id, transfer)

    def _dispatch(self, job_id, transfer):
        job = self.queue.get(job_id)
        if job["state"] != "resolving":
            raise Conflict("Not resolving")
        if type(transfer.size) is not int or not 0 < transfer.size <= self.storage.maximum:
            self.queue.transition(job_id, "waiting-space")
            return None
        identity = transfer.identity()
        if type(transfer.splits) is not int or not 1 <= transfer.splits <= 4:
            raise Conflict("Invalid connection limit")
        if transfer.etag is not None and not re.fullmatch(r'"[!#-~]{1,256}"', transfer.etag):
            raise Conflict("Invalid validator")
        self._check(job_id, transfer.size)
        self._ready()
        rows = self.rpc.snapshot()
        directory = f"/downloads/{job_id}"
        if any(row["dir"] == directory and row["status"] in {"active", "waiting", "paused"}
               for row in rows.values()):
            raise Conflict("Transfer still present")
        local = self.incoming / job_id
        _size(local, directory=True)
        data = _size(local / transfer.name)
        control = _size(local / (transfer.name + ".aria2"))
        prior = job["transfer_name"] is not None
        if ((prior and (job["transfer_name"], job["expected_size"], job["transfer_identity"])
             != (transfer.name, transfer.size, identity))
                or ((data is not None or control is not None) and not (
                    prior and identity and transfer.range_verified is True and control
                    and data is not None and data <= transfer.size))):
            self.queue.transition(job_id, "review")
            return None
        gid = self.queue.prepare_dispatch(job_id, transfer.size, name=transfer.name, identity=identity,
                                          storage=self.storage)
        if gid is None:
            return None
        connections = str(transfer.splits) if transfer.range_verified and transfer.etag else "1"
        # Every value is a JSON string: the engine takes a number for expected-size without an
        # error and leaves the guard off. "pause" holds the download until start_guarded has seen
        # the reservation on it.
        options = {"gid": gid, "dir": directory, "out": transfer.name, "split": connections,
                   "expected-size": str(transfer.size), "pause": "true",
                   "max-connection-per-server": connections, "max-tries": "1",
                   "continue": "true" if control else "false", "always-resume": "true",
                   "allow-overwrite": "false", "auto-file-renaming": "false"}
        if transfer.etag:
            options["expected-etag"] = transfer.etag
        self._check(job_id, transfer.size)
        # A lost response leaves an unknown intent. Never issue a second add on timeout.
        try:
            added = self.rpc.call("addUri", [transfer.source.destination.url], options)
        except RpcRefused:
            self._refused(job_id, gid, "engine-refused")
            return None
        if added != gid:
            raise Conflict("Dispatch outcome unknown")
        if not self._start(job_id, gid, options):
            return None
        self.queue.reconcile(job_id, gid, found=True)
        return gid

    def poll(self):
        with self.lock:
            self._poll()

    def control(self, job_id, action):
        """Store a control and try to apply it at once. Once stored, it is the answer: the
        immediate poll is best effort, and a control it leaves pending is applied by the next one."""
        with self.lock:
            self.queue.request_control(job_id, action)
            try:
                self._poll(force=True)
                pending = self.queue.get(job_id)["control"] is not None
            except (Conflict, RpcError, OSError, sqlite3.Error):
                pending = True
            if pending:
                self.next_poll = 0

    def _poll(self, force=False):
        now = self.clock()
        if not force and now < self.next_poll:
            return
        if not force:
            self.next_poll = now + 5
        with self.queue._connection() as db:
            jobs = db.execute("""SELECT * FROM jobs WHERE dispatch_status='unknown'
                                 OR control IS NOT NULL OR state IN ('downloading','paused')""").fetchall()
        rows = self.rpc.snapshot()
        healthy = self.storage.healthy()
        allowed = self.egress(None, 0) is True
        closed = not healthy or not allowed
        ready = None  # the engine's readiness, asked once and only for a job the inbox paused itself
        self.pausing &= rows.keys()
        owned = {j["dispatch_key"]: "/downloads/" + j["id"] for j in jobs}
        orphans = [gid for gid, row in rows.items()
                   if row["status"] in {"active", "waiting", "paused"} and owned.get(gid) != row["dir"]]
        self._record(len(orphans))
        for gid in orphans:
            if rows[gid]["status"] != "paused":
                self.rpc.call("forcePause", gid)
        for job in jobs:
            gid = job["dispatch_key"]
            row = rows.get(gid)
            directory = "/downloads/" + job["id"]
            if job["control"] in {"cancel", "keep"} and any(
                    key != gid and r["dir"] == directory and r["status"] in {"active", "waiting", "paused"}
                    for key, r in rows.items()):
                raise Conflict("Unowned writer")
            if row and row["dir"] != owned[gid]:
                raise Conflict("Transfer directory mismatch")
            if job["dispatch_status"] == "unknown":
                if row and row["status"] == "paused":
                    # Added paused and never started (a reply was lost): prove and start it now.
                    # Only the size can be checked again; the engine has both options or neither.
                    if (not healthy or not allowed
                            or not self._start(job["id"], gid, {"expected-size": str(job["expected_size"])})):
                        continue
                    row = dict(row, status="waiting")
                self.queue.reconcile(job["id"], gid, found=row is not None)
                if not row:
                    continue
                job = self.queue.get(job["id"])
            if (row and row["status"] in {"active", "waiting"}
                    and job["control"] not in {"cancel", "keep"}
                    and (closed or not _fits(job, row))):
                self.rpc.call("forcePause", gid)
                if _fits(job, row):
                    self.pausing.add(gid)
                continue
            if job["control"] == "resume":
                if closed:
                    continue  # a person's resume and the inbox's own both wait for the gates
                if Queue.held(job):
                    if ready is None:
                        ready = self._ready_now()
                    if not ready:
                        continue  # the inbox's own also waits until new work may reach the engine
            self._observe(job, row, closed)

    def _record(self, count):
        """Keep the orphan count for dispatch and, in the database, for the health check."""
        if count == self.orphans:
            return
        with self.queue._write() as db:
            db.execute("INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)", (ORPHANS, str(count)))
        if count or self.orphans:
            _log(f"unowned transfers={count}", "engine-orphans")
        self.orphans = count

    def _observe(self, job, row, closed=False):
        jid, gid = job["id"], job["aria2_gid"]
        status = row["status"] if row else "missing"
        live = status in {"active", "waiting", "paused"}
        action = job["control"]
        if action == "retry":
            self.queue.finish_control(jid, action)
            return
        if action in {"cancel", "keep"}:
            if live:
                self.rpc.call("forceRemove", gid)
                return
            if action == "cancel":
                discard(self.incoming, job)
            self.queue.finish_control(jid, action)
            return
        if action == "pause" or (job["state"] == "paused" and not action):
            if live and status != "paused":
                self.rpc.call("forcePause", gid)
            elif action:
                self.queue.finish_control(jid, action)
            return
        if action == "resume":
            self._check(jid, job["expected_size"])
            if live:
                # The URL may have expired while paused. Wait for a later snapshot
                # to prove the writer stopped before obtaining a fresh source.
                self.rpc.call("forceRemove", gid)
                return
            self.queue.finish_control(jid, action)
            if Queue.held(job):
                _log("download resumed", PAUSED_BY_INBOX)
            if status == "removed":
                self.queue.transition(jid, "link-expired")
                return
        if status == "paused":
            if (gid in self.pausing or closed) and _fits(job, row):
                # Paused by this poll because a gate closed (or seen paused while one is closed).
                self.pausing.discard(gid)
                self.queue.hold(jid, gid)
                _log("download paused", PAUSED_BY_INBOX)
                return
            self.queue.request_control(jid, "pause")
            self.queue.finish_control(jid, "pause")
            return
        if live:
            with self.queue._write() as db:
                db.execute("""UPDATE jobs SET bytes_done=?, updated_at=?
                              WHERE id=? AND aria2_gid=? AND state='downloading'""",
                           (int(row["completedLength"]), self.queue.clock(), jid, gid))
            return
        if status == "complete":
            path = self.incoming / jid
            _size(path, directory=True)
            size = job["expected_size"]
            valid = (size == int(row["completedLength"]) == int(row["totalLength"])
                     and _size(path / job["transfer_name"]) == size
                     and _size(path / (job["transfer_name"] + ".aria2")) is None)
            self.queue.transition(jid, "verifying" if valid else "review")
            return
        reason = "missing" if not row else classify(row.get("errorCode"))
        if reason == "retry":
            self.queue.fail_attempt(jid)
        elif reason == "recheck-source" and job["provider"] == "direct":
            self.queue.recheck_direct(jid)
        elif reason == "recheck-source" and job["provider"] == "torbox":
            self.queue.fail_attempt(jid)
        elif reason in {"missing", "recheck-source"}:
            self.queue.transition(jid, "link-expired")
        else:
            self.queue.transition(jid, "review")
