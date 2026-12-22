"""Remove a job's partial transfer from the staging area when the job is cancelled.

Call `discard(incoming, job)` only after the worker has proved that aria2 no longer writes the
job; nothing here checks for a writer. It removes at most two names, `job["transfer_name"]` and
that name plus `.aria2`, directly inside `incoming/<job id>`, then the job folder itself if that
left it empty. Other files are never touched, and a folder that still holds any stays. A job
without a transfer name removes nothing. A missing folder or file is already done, so the call
can be repeated after a crash; a missing `incoming` is a storage fault and raises `OSError`, as
does a failed removal.

`incoming` and the job folder are opened by descriptor without following a symlink in their last
component, and both names are resolved against the folder's descriptor, so no path is walked
twice. The folder must be on the same mount as `incoming` (mount IDs from `/proc/self/fdinfo`,
as in `cleanup.py`: a bind mount of the same filesystem keeps `st_dev`) and on the same device.
Before anything is removed, both entries must be regular files with a single link on that
device. A symlink, hardlink, directory, special file, other mount or device, or an unsafe id or
name raises `db.Conflict` and leaves everything in place. The data file goes first: a control
file left alone claims nothing, while a full-size data file without one could pass for a
finished download.
"""

import errno
import os
import re
import sqlite3
import stat
from pathlib import Path

from .cleanup import _mount
from .db import Conflict

JOB = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")  # db._ulid
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ -]{0,199}")  # the rule in aria2.Transfer.identity
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _directory(path, dir_fd=None) -> int:
    try:
        return os.open(path, _DIRECTORY, dir_fd=dir_fd)
    except OSError as error:
        if error.errno not in (errno.ELOOP, errno.ENOTDIR):  # a symlink or a non-directory
            raise
    raise Conflict("Unsafe staging path")


def discard(incoming: Path, job: sqlite3.Row) -> None:
    job_id, name = job["id"], job["transfer_name"]
    if type(job_id) is not str or not JOB.fullmatch(job_id):
        raise Conflict("Invalid job id")
    if name is None:
        return
    if type(name) is not str or not NAME.fullmatch(name) or name.endswith((".", " ", ".aria2")):
        raise Conflict("Invalid transfer metadata")

    root = _directory(incoming)
    try:
        try:
            folder = _directory(job_id, dir_fd=root)
        except FileNotFoundError:
            return
        try:
            device = os.fstat(root).st_dev
            if _mount(folder) != _mount(root) or os.fstat(folder).st_dev != device:
                raise Conflict("Unsafe staging path")
            present = []
            for entry in (name, name + ".aria2"):
                try:
                    info = os.stat(entry, dir_fd=folder, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_dev != device:
                    raise Conflict("Unsafe staging path")
                present.append(entry)
            for entry in present:
                try:
                    os.unlink(entry, dir_fd=folder)
                except FileNotFoundError:
                    pass
            if present:
                os.fsync(folder)
        finally:
            os.close(folder)
        try:
            os.rmdir(job_id, dir_fd=root)
        except FileNotFoundError:
            return
        except OSError as error:
            if error.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                raise
            return  # other files are not ours to remove; the folder stays with them
        os.fsync(root)
    finally:
        os.close(root)
