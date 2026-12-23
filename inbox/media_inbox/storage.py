"""Staging accounting. Admission runs inside Queue.prepare_dispatch's write lock."""

import os
import stat
from dataclasses import dataclass
from pathlib import Path

from .db import Conflict

GIB = 1 << 30


@dataclass(frozen=True)
class Budget:
    charged: int
    outstanding: int
    free: int
    allowed: bool


class Storage:
    def __init__(self, queue, settings, root=Path("/data/downloads")):
        self.queue, self.root = queue, root
        self.maximum = settings.max_job_gib * GIB
        self.cap = settings.downloads_max_gib * GIB
        self.floor = settings.min_free_gib * GIB

    def measure(self, db, candidate=None):
        # Count every regular file, even orphans and control files. Only a
        # reservation's own output gets credit for bytes already on disk.
        reserved = {(row["id"], row["transfer_name"]): row["reserved_bytes"]
                    for row in db.execute("SELECT * FROM jobs WHERE reserved_bytes>0")}
        if candidate:
            jid, name, size = candidate
            reserved[jid, name] = size
        charged = 0
        root = self.root.lstat()
        if not stat.S_ISDIR(root.st_mode):
            raise Conflict("Unsafe staging root")
        device = root.st_dev
        for area in ("incoming", "review", "quarantine"):
            base = self.root / area
            if not stat.S_ISDIR(base.lstat().st_mode):
                raise Conflict("Unsafe staging area")
            def fail(error):
                raise error
            for path, dirs, files, fd in os.fwalk(base, onerror=fail):
                if os.fstat(fd).st_dev != device:
                    raise Conflict("Unexpected staging device")
                for entry in dirs:
                    if not stat.S_ISDIR(os.stat(entry, dir_fd=fd, follow_symlinks=False).st_mode):
                        raise Conflict("Unsafe staging directory")
                for entry in files:
                    info = os.stat(entry, dir_fd=fd, follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode) or info.st_dev != device or info.st_nlink != 1:
                        raise Conflict("Unsafe staging file")
                    allocated = info.st_blocks * 512
                    logical = info.st_size
                    parts = Path(path).relative_to(base).parts
                    key = (parts[0], entry) if area == "incoming" and len(parts) == 1 else None
                    if key in reserved:
                        promised = reserved[key]
                        reserved[key] = max(0, promised - allocated)
                        charged += max(logical, promised) - reserved[key]
                    else:
                        charged += logical
        outstanding = sum(reserved.values())
        charged += outstanding
        fs = os.statvfs(self.root)
        free = fs.f_bavail * fs.f_frsize
        return Budget(charged, outstanding, free, not (fs.f_flag & os.ST_RDONLY)
                      and charged <= self.cap and free - outstanding >= self.floor)

    def admit(self, db, jid, name, size):
        if type(size) is not int or not 0 < size <= self.maximum:
            return False
        try:
            return self.measure(db, (jid, name, size)).allowed
        except (OSError, Conflict):
            return False

    def capacity(self):
        """The downloads filesystem's size for a person to read, or None when it cannot be told.

        `available_bytes` is what an unprivileged process may still write (`f_bavail`, so without the
        blocks kept for root) and `total_bytes` the filesystem's size (`f_blocks`), both in bytes. They
        are the disk's own figures, not the staging cap or the free-space floor. Only the downloads
        root is opened (as a directory, not through a symbolic link): never the library, so reading
        this wakes no library disk. Nothing of a failure is kept: no path, no error text.
        """
        try:
            fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            return None
        try:
            fs = os.fstatvfs(fd)
        except OSError:
            return None
        finally:
            os.close(fd)
        available, total = fs.f_bavail * fs.f_frsize, fs.f_blocks * fs.f_frsize
        if not (type(available) is int and type(total) is int and 0 <= available <= total and total > 0):
            return None
        return {"available_bytes": available, "total_bytes": total}

    def healthy(self):
        try:
            with self.queue._connection() as db:
                return self.measure(db).allowed
        except (OSError, Conflict):
            return False
