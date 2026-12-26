"""Owner-confirmed, one-file-at-a-time removal from the private Watch Later tree.

A file may also leave the tree by other means, such as a delete in the media server. `sweep()` finds
those and records them as removed, so that their source can be submitted again. It deletes nothing.
"""

import os
import secrets
import stat
import threading
from contextlib import contextmanager, ExitStack
from pathlib import Path

from .db import Conflict


ROOT = Path("/data/library/temporary")
DIRECTORY = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY


def _mount(fd):
    for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
        if line.startswith("mnt_id:"):
            return int(line.split()[1])
    raise Conflict("Unknown mount")


def _identity(parent, name):
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise Conflict("Untracked alias or non-file")
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@contextmanager
def _open(root, relative):
    parts = relative.split("/")
    if any(part in {"", ".", ".."} or "\\" in part for part in parts):
        raise Conflict("Invalid temporary path")
    with ExitStack() as stack:
        parent = os.open(root, DIRECTORY)
        stack.callback(os.close, parent)
        mount = _mount(parent)
        for component in parts[:-1]:
            parent = os.open(component, DIRECTORY, dir_fd=parent)
            stack.callback(os.close, parent)
            if _mount(parent) != mount:
                raise Conflict("Nested mount")
        identity = _identity(parent, parts[-1])
        file = os.open(parts[-1], os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
        stack.callback(os.close, file)
        if _mount(file) != mount or _identity(parent, parts[-1]) != identity:
            raise Conflict("Nested mount")
        yield parent, parts[-1], identity


def _absent(root, relative):
    """True only when nothing is at the path below an existing root. Whatever cannot be read, and
    anything else that is there, counts as present."""
    with ExitStack() as stack:
        try:
            parent = os.open(root, DIRECTORY)
        except OSError:
            return False
        stack.callback(os.close, parent)
        *folders, name = relative.split("/")
        try:
            for component in folders:
                parent = os.open(component, DIRECTORY, dir_fd=parent)
                stack.callback(os.close, parent)
            os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return True
        except OSError:
            pass
        return False


def _prune(root, relative):
    """Remove the folders a removed file leaves empty, never the root or a folder that holds anything."""
    folders = relative.split("/")[:-1]
    try:
        while folders:
            with ExitStack() as stack:
                parent = os.open(root, DIRECTORY)
                stack.callback(os.close, parent)
                for component in folders[:-1]:
                    parent = os.open(component, DIRECTORY, dir_fd=parent)
                    stack.callback(os.close, parent)
                os.rmdir(folders.pop(), dir_fd=parent)
    except OSError:
        pass  # not empty, or already gone: the file itself is removed either way


class Cleanup:
    def __init__(self, auth, playback, *, root=ROOT, present=lambda: False):
        """`present` says whether the library itself is mounted; without it nothing counts as gone."""
        self.auth, self.queue = auth, auth.queue
        self.root, self.playback, self.present = root, playback, present
        self.pending = {}
        self.lock = threading.Lock()

    def _status(self, relative):
        state = self.playback(relative)
        if not isinstance(state, dict):
            state = {}
        return {key: state[key] if type(state.get(key)) is bool else None
                for key in ("active", "played")}

    def register(self, db, job_id, source, relative):
        """Importer only, under its final transaction, after publishing the file."""
        if self.queue._get(db, job_id)["state"] != "organising":
            raise Conflict("Not importing")
        with _open(self.root, relative) as (_, _, identity):
            db.execute("""INSERT INTO temporary_files
                          (job_id,source,relative,device,inode,size,mtime,ctime)
                          VALUES(?,?,?,?,?,?,?,?)""", (job_id, source, relative, *identity))

    def items(self, request):
        self.auth.authorize(request, "cleanup")
        self.sweep()
        with self.queue._connection() as db:
            rows = db.execute("""SELECT job_id,source,relative FROM temporary_files
                                 JOIN jobs ON id=job_id WHERE removed IS NULL
                                 AND state='imported' ORDER BY seq,source""").fetchall()
        return [dict(row, **self._status(row["relative"])) for row in rows]

    def sweep(self):
        """Record as removed every placed file that is no longer in the tree; True when there was one.
        Reads the library, so it is called when a request or an import needs the answer, never on a timer."""
        with self.queue._connection() as db:
            rows = db.execute("""SELECT job_id,source,relative FROM temporary_files
                                 JOIN jobs ON id=job_id WHERE removed IS NULL
                                 AND state='imported'""").fetchall()
        if not rows or not self.present():
            return False
        gone = [row for row in rows if _absent(self.root, row["relative"])]
        # Asked again: a library unmounted during the walk would make every file look gone.
        if not gone or not self.present():
            return False
        with self.queue._write() as db:
            for row in gone:
                self._removed(db, row["job_id"], row["source"])
        return True

    def _removed(self, db, job_id, source):
        db.execute("""UPDATE temporary_files SET removed=? WHERE job_id=? AND source=?
                      AND removed IS NULL""", (self.queue.clock(), job_id, source))
        db.execute("""UPDATE jobs SET cleared=1 WHERE id=? AND NOT EXISTS
                      (SELECT 1 FROM temporary_files WHERE job_id=? AND removed IS NULL)""",
                   (job_id, job_id))

    def _lookup(self, db, job_id, source):
        row = db.execute("""SELECT relative,device,inode,size,mtime,ctime FROM temporary_files
                            JOIN jobs ON id=job_id WHERE job_id=? AND source=?
                            AND removed IS NULL AND state='imported'""", (job_id, source)).fetchone()
        if not row:
            raise Conflict("No eligible temporary import")
        return tuple(row)

    def select(self, request, job_id, source):
        self.auth.authorize(request, "cleanup")
        with self.queue._connection() as db:
            row = self._lookup(db, job_id, source)
        if self._status(row[0])["active"] is not False:
            raise Conflict("Playback active or unknown")
        with _open(self.root, row[0]) as (_, _, identity):
            if identity != row[1:]:
                raise Conflict("Import changed")
        token = secrets.token_urlsafe(32)
        now = self.queue.clock()
        with self.lock:
            self.pending = {k: v for k, v in self.pending.items() if v[0] > now}
            self.pending[token] = (now + 60, job_id, source, row)
        return {"relative": row[0], "confirm": token}

    def confirm(self, request, token):
        self.auth.authorize(request, "cleanup")
        with self.lock:
            intent = self.pending.pop(token, None)
        if not intent or intent[0] <= self.queue.clock():
            raise Conflict("Select again")
        deadline, job_id, source, expected = intent
        if self._status(expected[0])["active"] is not False:
            raise Conflict("Playback active or unknown")
        with self.queue._write() as db:
            self.auth._authorize(db, request, "cleanup")
            if self._lookup(db, job_id, source) != expected or deadline <= self.queue.clock():
                raise Conflict("Select again")
            with _open(self.root, expected[0]) as (parent, name, identity):
                if identity != expected[1:]:
                    raise Conflict("Import changed")
                os.unlink(name, dir_fd=parent)
                os.fsync(parent)
            self._removed(db, job_id, source)
        _prune(self.root, expected[0])
