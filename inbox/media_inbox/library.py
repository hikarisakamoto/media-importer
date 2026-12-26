"""Library gate, checked before every placement.

`Library(queue, settings).ready(job_id, copy_bytes=..., outstanding=...)` answers whether the
organising job may be placed now. All of these must hold, on the one directory opened for the
check:

- `root` is a real directory (not a symlink) holding a regular `.media-library` on the same
  mount, with exactly one `library_id=<uuid>` line equal to `LIBRARY_ID`;
- its filesystem is not mounted read-only and the directory's mode lets this process write;
- free space minus `copy_bytes` (what a copy across mounts will add; 0 for a rename) minus
  `outstanding` (reserved bytes on this filesystem that are not allocated yet, from the staging
  budget when it shares the disk) stays at or above `MEDIA_MIN_FREE_GIB`.

Any failure, including an I/O error, calls `queue.wait_library(job_id)` (organising to
waiting-library, retried after ten minutes) and returns False. Nothing is written to the library.

The soft limit never blocks. While the library shares its parent's filesystem and its regular
files add up to `MEDIA_LIBRARY_SOFT_GIB` or more, `state/markers/library-soft` exists for a host
monitor; it is removed when the total drops or the library moves to its own disk. It is
refreshed only once the marker id has been verified, so a wrong disk is never measured.
"""

import os
import re
import stat
from pathlib import Path
from uuid import UUID

from .cleanup import _mount
from .db import Conflict

GIB = 1 << 30
MARKER = ".media-library"
MAX_MARKER = 4096
WARNING = "library-soft"
IDENTITY = re.compile(r"library_id=([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})")
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class Library:
    def __init__(self, queue, settings, root=Path("/data/library"), state=Path("/state")):
        self.queue, self.root = queue, Path(root)
        self.identity = settings.library_id
        self.floor = settings.min_free_gib * GIB
        self.soft = settings.library_soft_gib * GIB
        self.warning = Path(state) / "markers" / WARNING
        self.available = False

    def refresh(self, needed=0):
        """Call on activation, mount changes and placement, never from idle polls."""
        self.available = self._gate(needed)
        return self.available

    def present(self) -> bool:
        """The library with this identity is mounted, whatever its free space. Opens the library: for
        a request that needs it, never for an idle poll."""
        try:
            fd = os.open(self.root, _DIRECTORY)
        except OSError:
            return False
        try:
            return self._marker(fd) == self.identity
        except (OSError, ValueError, Conflict):
            return False
        finally:
            os.close(fd)

    def ready(self, job_id, *, copy_bytes=0, outstanding=0) -> bool:
        if any(type(value) is not int or value < 0 for value in (copy_bytes, outstanding)):
            raise ValueError("Invalid byte count")
        if self.queue.get(job_id)["state"] != "organising":
            raise Conflict("Not organising")
        if self.refresh(copy_bytes + outstanding):
            return True
        self.queue.wait_library(job_id)
        return False

    def _gate(self, needed: int) -> bool:
        try:
            fd = os.open(self.root, _DIRECTORY)
        except OSError:
            return False
        try:
            if self._marker(fd) != self.identity:
                return False
            self._warn(fd)
            fs = os.fstatvfs(fd)
            return (not fs.f_flag & os.ST_RDONLY
                    and os.access(".", os.W_OK | os.X_OK, dir_fd=fd, effective_ids=True)
                    and fs.f_bavail * fs.f_frsize - needed >= self.floor)
        except (OSError, ValueError, Conflict):
            return False
        finally:
            os.close(fd)

    @staticmethod
    def _marker(fd: int) -> UUID | None:
        marker = os.open(MARKER, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
        try:
            info = os.fstat(marker)
            if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_MARKER or _mount(marker) != _mount(fd):
                return None
            data = os.read(marker, MAX_MARKER + 1)
        finally:
            os.close(marker)
        if len(data) > MAX_MARKER:
            return None
        lines = [line for line in data.decode("ascii").split("\n") if line.startswith("library_id=")]
        match = IDENTITY.fullmatch(lines[0]) if len(lines) == 1 else None
        return UUID(match[1]) if match else None

    def _warn(self, fd: int) -> None:
        try:
            device = os.fstat(fd).st_dev
            used = self._used(fd, device) if os.stat("..", dir_fd=fd).st_dev == device else 0
            if used >= self.soft:
                temporary = self.warning.with_name(f".{WARNING}.tmp")
                self.warning.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                temporary.write_text(f"over used_bytes={used} soft_bytes={self.soft}\n")
                os.replace(temporary, self.warning)
            else:
                self.warning.unlink(missing_ok=True)
        except OSError:
            pass  # a warning that cannot be measured or written must not hold an import

    @staticmethod
    def _used(fd: int, device: int) -> int:
        """Logical bytes of the regular files in the tree, without following symlinks or mounts."""
        def fail(error):
            raise error

        total = 0
        for _, folders, files, here in os.fwalk(".", dir_fd=fd, onerror=fail):
            if os.fstat(here).st_dev != device:
                folders[:] = []
                continue
            for name in files:
                info = os.stat(name, dir_fd=here, follow_symlinks=False)
                if stat.S_ISREG(info.st_mode) and info.st_dev == device:
                    total += info.st_size
        return total
