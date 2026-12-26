"""Durable, single-worker Watch Later journal. Only validated plans reach this layer."""

import hashlib
import os
import unicodedata
from dataclasses import dataclass
from pathlib import PurePosixPath

from . import placement
from .cleanup import _open
from .db import Conflict
from .inventory import SUBTITLE, VIDEO, sanitise


@dataclass(frozen=True)
class File:
    source: str
    target: str
    role: str
    size: int
    partial: str
    digest: str
    device: int
    inode: int


def partial(fd, size):
    window = 16 << 20
    h = hashlib.sha256()
    for offset in (0, max(0, size - window)):
        data = os.pread(fd, window, offset)
        if len(data) != min(size, window):
            raise Conflict("Short read")
        h.update(data)
    return h.hexdigest()


def _key(path):
    return unicodedata.normalize("NFKC", path).casefold()


def _forgotten(row, gone):
    """True for the record of a placed file whose job the owner forgot and whose file `gone` finds
    no longer at its Watch Later path: it no longer counts as a copy in the library."""
    return bool(row["cleared"]) and row["relative"] is not None and gone(row)


def _duplicate(db, jid, files, gone=lambda row: False):
    targets, videos = set(), set()
    for f in files:
        extensions = SUBTITLE if f.role == "subtitle" else VIDEO
        if (f.role not in {"video", "subtitle"} or f.size <= 0
                or any(not p or p != sanitise(p) for p in (f.source + "/" + f.target).split("/"))
                or PurePosixPath(f.target).suffix.lower() not in extensions
                or PurePosixPath(f.source).suffix.lower() != PurePosixPath(f.target).suffix.lower()):
            raise Conflict("Invalid file plan")
        if _key(f.target) in targets:
            return "collision"
        targets.add(_key(f.target))
        if f.role != "subtitle":
            if f.digest in videos:
                return "duplicate"
            videos.add(f.digest)
            rows = db.execute("""SELECT f.sha256_full, j.cleared, t.relative, t.device, t.inode, t.size, t.mtime, t.ctime
                FROM files f JOIN jobs j ON j.id=f.job_id
                LEFT JOIN temporary_files t ON t.job_id=f.job_id AND t.source=f.path_in_job
                WHERE f.size=? AND f.sha256_partial=? AND f.job_id!=? AND t.removed IS NULL""",
                              (f.size, f.partial, jid))
            if any(row[0] == f.digest and not _forgotten(row, gone) for row in rows):
                return "duplicate"
    for row in db.execute("""SELECT f.final_path, j.cleared, t.relative, t.device, t.inode, t.size, t.mtime, t.ctime
            FROM files f JOIN jobs j ON j.id=f.job_id LEFT JOIN temporary_files t
            ON t.job_id=f.job_id AND t.source=f.path_in_job
            WHERE f.job_id!=? AND t.removed IS NULL AND f.final_path IS NOT NULL""", (jid,)):
        if _key(row[0]) in targets and not _forgotten(row, gone):
            return "alternate-version"
    return None


# Placement tries since the owner's confirmation, ten minutes apart. When the last of them ends in a
# conflict with nothing placed, the job goes back to review. A storage fault (OSError) counts as a try
# but never ends the retries: they go on for as long as the fault lasts.
PLACEMENT_TRIES = 6


def _untouched(db, jid):
    """True when no file of the job was linked, or recorded as about to be, in the library."""
    return not db.execute("""SELECT 1 FROM files WHERE job_id=?
        AND (state != 'planned' OR published_inode IS NOT NULL)""", (jid,)).fetchone()


def _bounces(db, jid):
    """Failed placement tries since the owner's last confirmation, from the job's durable history.

    No column counts them: `attempts` holds the download's count, which the API shows. Every failed
    try is one move from organising to waiting-library in `events`, so the count survives a restart.
    """
    return db.execute("""SELECT count(*) FROM events WHERE job_id=? AND from_state='organising'
        AND to_state='waiting-library' AND seq > coalesce((SELECT max(seq) FROM events
            WHERE job_id=? AND from_state='review' AND to_state='organising'), 0)""",
                      (jid, jid)).fetchone()[0]


class _Waiting(Exception):
    pass


class Imports:
    def __init__(self, storage, library, cleanup):
        self.storage, self.library, self.cleanup = storage, library, cleanup
        self.queue = storage.queue
        if cleanup.root != library.root / "temporary":
            raise ValueError("Mismatched Watch Later root")

    def confirm(self, jid, files, *, action=None):
        if not any(f.role == "video" for f in files):
            raise Conflict("Missing video")
        self.cleanup.sweep()  # a file deleted elsewhere is not a copy already in the library
        with self.queue._write() as db:
            job = self.queue._get(db, jid)
            self.queue._ready(job)
            if job["state"] != "review" or job["review_action"] != action:
                raise Conflict("Not in review")
            if reason := _duplicate(db, jid, files, self._gone):
                self.queue._move(db, job, "review", review_reason=reason, review_action=None)
                return reason
            self.queue._move(db, job, "organising", review_reason=None, review_action=None)
            db.executemany("""INSERT INTO files(job_id,path_in_job,final_path,role,size,
                sha256_partial,sha256_full,device,inode,state) VALUES(?,?,?,?,?,?,?,?,?,'planned')""",
                           [(jid, f.source, f.target, f.role, f.size, f.partial, f.digest,
                             f.device, f.inode) for f in files])

    def _gone(self, row):
        """True when the file a record names is no longer at its Watch Later path: nothing is there,
        or another file is. The file is the recorded one only when its whole identity matches, as for
        a removal (`cleanup`): a file system may give a new file the inode number of a deleted one.
        Anything that cannot be read counts as still there."""
        try:
            with _open(self.cleanup.root, row["relative"]) as (_, _, identity):
                return identity != tuple(row[3:8])
        except (FileNotFoundError, NotADirectoryError):
            return True
        except (OSError, Conflict):
            return False

    def _gate(self, jid, size):
        with self.queue._connection() as db:
            try:
                outstanding = self.storage.measure(db).outstanding
            except Conflict:
                if not db.execute("SELECT 1 FROM files WHERE job_id=? AND state='linking'", (jid,)).fetchone():
                    raise
                # Link-before-unlink recovery may have a two-link staging file.
                # Charge all reservations without allocating any staging credit.
                outstanding = db.execute("SELECT coalesce(sum(reserved_bytes),0) FROM jobs").fetchone()[0]
        if not self.library.ready(jid, copy_bytes=size, outstanding=outstanding):
            raise _Waiting

    def run(self, jid):
        job = self.queue.get(jid)
        if job["state"] == "imported":
            return
        if job["state"] == "waiting-library":
            self.queue.transition(jid, "organising")
        elif job["state"] != "organising":
            raise Conflict("Not organising")
        with self.queue._connection() as db:
            rows = db.execute("SELECT * FROM files WHERE job_id=? ORDER BY path_in_job", (jid,)).fetchall()
        if not rows:
            raise Conflict("Missing journal")
        try:
            for row in rows:
                source = row["path_in_job"]
                def record(device, inode):
                    with self.queue._write() as db:
                        db.execute("""UPDATE files SET published_device=?,published_inode=?,state='linking'
                            WHERE job_id=? AND path_in_job=?""", (device, inode, jid, source))

                published = None
                if row["published_inode"] is not None:
                    published = row["published_device"], row["published_inode"]
                self._gate(jid, 0)
                placement.place(self.storage.root / "review", jid + "/" + source,
                                self.library.root, row["final_path"], size=row["size"],
                                sha256=row["sha256_full"], device=row["device"], inode=row["inode"],
                                token=hashlib.sha256(f"{jid}/{source}".encode()).hexdigest(),
                                published=published, record=record, gate=lambda size: self._gate(jid, size))
                with self.queue._write() as db:
                    db.execute("UPDATE files SET state='placed' WHERE job_id=? AND path_in_job=?",
                               (jid, source))
            self._gate(jid, 0)
            with self.queue._write() as db:
                for row in rows:
                    # Placement never replaces a file, so a forgotten job's record of this path names
                    # a file that is gone. Marked removed, it gives the path to this job's record.
                    db.execute("""UPDATE temporary_files SET removed=? WHERE relative=? AND removed IS NULL
                        AND job_id IN (SELECT id FROM jobs WHERE cleared=1 AND state='imported')""",
                               (self.queue.clock(), row["final_path"]))
                    self.cleanup.register(db, jid, row["path_in_job"], row["final_path"])
                matched = db.execute("""SELECT count(*) FROM files f JOIN temporary_files t
                    ON t.job_id=f.job_id AND t.source=f.path_in_job
                    WHERE f.job_id=? AND f.published_device=t.device AND f.published_inode=t.inode
                    AND f.size=t.size""", (jid,)).fetchone()[0]
                if matched != len(rows):
                    raise Conflict("Changed before registration")
                self.queue._move(db, self.queue._get(db, jid), "imported", review_reason=None)
        except _Waiting:
            return
        except (OSError, Conflict) as exc:
            with self.queue._write() as db:
                job = self.queue._get(db, jid)
                if job["state"] != "organising":
                    raise
                if isinstance(exc, FileExistsError) and not db.execute(
                        "SELECT 1 FROM files WHERE job_id=? AND state='placed'", (jid,)).fetchone():
                    db.execute("DELETE FROM files WHERE job_id=?", (jid,))
                    self.queue._move(db, job, "review", review_reason="alternate-version")
                elif (isinstance(exc, Conflict) and _untouched(db, jid)
                        and _bounces(db, jid) + 1 >= PLACEMENT_TRIES):
                    # A conflict that keeps coming back with nothing placed needs a person. Without
                    # its journal the job is an ordinary review again: fixed, confirmed or discarded.
                    db.execute("DELETE FROM files WHERE job_id=?", (jid,))
                    self.queue._move(db, job, "review", review_reason="placement-failed")
                else:
                    self.queue._move(db, job, "waiting-library", review_reason="placement-held",
                                     next_attempt_at=self.queue.clock() + 600)
