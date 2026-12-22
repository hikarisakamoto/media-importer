"""Place one planned file in the temporary library without ever replacing a file.

`place(source_root, source, library_root, target, *, size, sha256, device, inode, token, published,
record, gate)` moves `source_root/<source>` to `library_root/temporary/<target>` and returns None
once the destination holds the planned bytes durably and the source name is gone. It does no
database work: the caller keeps the journal and passes two callbacks.

- `size`, `sha256`, `device`, `inode` are the source as planned. A source that is not that regular
  file, has another link, changes while it is read or hashes differently raises `db.Conflict`.
- `gate(copy_bytes)` raises when the library is blocked. It runs before anything is written to the
  library: with 0 before each link, with `size` before a copy across mounts.
- `record(device, inode)` must commit the inode about to be published. It runs before every
  exclusive link, so a destination is only ever accepted as ours by that recorded inode.
- `published` is the last tuple `record` committed for this file, or None.
- `token` (64 lowercase hex, stable for this file) names the copy in `library_root/.importing`.

Same filesystem: hash the source, fsync it, gate(0), record its inode, link it into place
(exclusive), fsync the folder, unlink the source. When that link answers EXDEV, or the devices
differ: gate(size), copy to `.importing/<token>`, fsync, compare size and hash of the copy,
gate(0), record the copy's inode, link it into place, fsync, drop the copy, unlink the source.

Every call starts from what is on disk, so it can be repeated after a crash at any point:

- destination present with the recorded inode: verify its size and hash, fsync, drop a leftover
  copy and unlink the source if it is still the planned one (no gate: nothing is added);
- destination present otherwise (any type, or `published` is None): `FileExistsError`, nothing
  touched. A competitor that wins the exclusive link gets the same answer;
- destination absent: a leftover copy is removed and the placement starts again; with the source
  gone as well, `FileNotFoundError`.

Paths are relative, split on `/`, with no empty, `.` or `..` part. Every directory is opened from
its parent's descriptor without following a symlink and must stay on its root's device and mount;
missing library folders are created (0755, `.importing` 0700) only after the gate. The link names
the opened descriptor through `/proc/self/fd`, so the inode that was hashed is the one published.
Anything unsafe raises `db.Conflict`; storage faults (full disk, I/O) raise `OSError` and leave the
source and any existing destination as they were.
"""

import errno
import hashlib
import os
import re
import stat
from contextlib import ExitStack
from pathlib import Path

from .cleanup import _mount
from .db import Conflict

AREA = "temporary"
SCRATCH = ".importing"
HEX = re.compile(r"[0-9a-f]{64}")
CHUNK = 1 << 20
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_COPY = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC


def _parts(relative) -> list[str]:
    parts = relative.split("/") if type(relative) is str and "\0" not in relative else [""]
    if any(part in ("", ".", "..") for part in parts):
        raise Conflict("Unsafe path")
    return parts


def _enter(stack, parent, name, make=None) -> int:
    """Open a root (parent None) or one directory below `parent`; `make` creates it durably."""
    if make is not None:
        try:
            os.mkdir(name, make, dir_fd=parent)
        except FileExistsError:
            pass
        os.fsync(parent)
    try:
        fd = os.open(name, _DIRECTORY, dir_fd=parent)
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR):  # a symlink or a non-directory
            raise Conflict("Unsafe path") from None
        raise
    stack.callback(os.close, fd)
    if parent is not None and (os.fstat(fd).st_dev != os.fstat(parent).st_dev or _mount(fd) != _mount(parent)):
        raise Conflict("Nested mount")
    return fd


def _descend(stack, parent, parts, make=None) -> int:
    for part in parts:
        parent = _enter(stack, parent, part, make)
    return parent


def _key(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns  # ctime moves with every link


def _digest(fd) -> str:
    digest, offset = hashlib.sha256(), 0
    while block := os.pread(fd, CHUNK, offset):
        digest.update(block)
        offset += len(block)
    return digest.hexdigest()


def _copy(source, target) -> None:
    offset = 0
    while block := os.pread(source, CHUNK, offset):
        offset += len(block)
        view = memoryview(block)
        while view:
            view = view[os.write(target, view):]


def _link(fd, folder, name) -> None:
    """Exclusive (EEXIST when the name is taken), and of the opened inode, not of a name."""
    os.link(f"/proc/self/fd/{fd}", name, dst_dir_fd=folder, follow_symlinks=True)


def _remove(scratch, token) -> None:
    try:
        info = os.stat(token, dir_fd=scratch, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode):
        raise Conflict("Unsafe scratch")
    os.unlink(token, dir_fd=scratch)
    os.fsync(scratch)


def place(source_root: Path, source: str, library_root: Path, target: str, *, size: int, sha256: str,
          device: int, inode: int, token: str, published: tuple[int, int] | None, record, gate) -> None:
    *folders, leaf = _parts(source)
    *shelves, name = _parts(target)
    if not (all(type(value) is int and value >= 0 for value in (size, device, inode))
            and all(type(value) is str and HEX.fullmatch(value) for value in (sha256, token))):
        raise Conflict("Invalid placement")

    with ExitStack() as stack:
        parent = _enter(stack, None, source_root)
        try:
            parent = _descend(stack, parent, folders)
            before = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            before = None  # unlinked by an earlier call: only a recorded destination completes this one
        if before is not None and (not stat.S_ISREG(before.st_mode)
                                   or (before.st_dev, before.st_ino, before.st_size) != (device, inode, size)):
            raise Conflict("Source changed")

        library = _enter(stack, None, library_root)
        try:
            folder = _descend(stack, library, (AREA, *shelves))
            there = os.stat(name, dir_fd=folder, follow_symlinks=False)
        except FileNotFoundError:
            there = None

        if there is not None:
            if not stat.S_ISREG(there.st_mode) or (there.st_dev, there.st_ino) != published:
                raise FileExistsError(errno.EEXIST, "Different destination exists")
            fd = os.open(name, _FILE, dir_fd=folder)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) != published or (info.st_size, _digest(fd)) != (size, sha256):
                raise Conflict("Destination changed")
            os.fsync(fd)
            os.fsync(folder)
            try:
                _remove(_enter(stack, library, SCRATCH), token)
            except FileNotFoundError:
                pass
        elif before is None:
            raise FileNotFoundError(errno.ENOENT, "Nothing to place")
        else:
            fd = os.open(leaf, _FILE, dir_fd=parent)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if _key(info) != _key(before) or info.st_nlink != 1:
                raise Conflict("Source changed")
            linked = False
            if info.st_dev == os.fstat(library).st_dev:
                if _digest(fd) != sha256 or _key(os.fstat(fd)) != _key(info):
                    raise Conflict("Source changed")
                os.fsync(fd)
                gate(0)
                folder = _descend(stack, library, (AREA, *shelves), 0o755)
                record(info.st_dev, info.st_ino)
                try:
                    _link(fd, folder, name)
                except OSError as error:
                    if error.errno != errno.EXDEV:  # another mount of the same filesystem
                        raise
                else:
                    os.fsync(folder)
                    linked = True
            if not linked:
                gate(size)
                folder = _descend(stack, library, (AREA, *shelves), 0o755)
                scratch = _enter(stack, library, SCRATCH, 0o700)
                _remove(scratch, token)
                copy = os.open(token, _COPY, 0o600, dir_fd=scratch)
                try:
                    _copy(fd, copy)
                    os.fchmod(copy, stat.S_IMODE(info.st_mode) & 0o666)  # as a link would have kept it
                    os.fsync(copy)
                    os.fsync(scratch)
                    made = os.fstat(copy)
                    if (made.st_size, _digest(copy)) != (size, sha256) or _key(os.fstat(fd)) != _key(info):
                        raise Conflict("Source changed")
                    gate(0)
                    record(made.st_dev, made.st_ino)
                    _link(copy, folder, name)
                    os.fsync(folder)
                finally:
                    os.close(copy)
                    _remove(scratch, token)

        if before is not None:
            if _key(os.stat(leaf, dir_fd=parent, follow_symlinks=False)) != _key(before):
                raise Conflict("Source changed")
            os.unlink(leaf, dir_fd=parent)
            os.fsync(parent)
