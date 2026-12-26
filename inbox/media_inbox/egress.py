"""Egress proof for the inbox's own fetches (`engine/entrypoint.sh` holds the engine's twin of
this check).

The host's egress filter writes one file per fetcher into `/run/media-egress`, a root-owned
directory bound read-only into the container: `inbox` for this process, `aria2` for the engine.
Each is a root-owned regular file, mode 0644, holding one ASCII line

    <ten-digit epoch> <network namespace inode> <start ticks>\\n

written once the filter's rules cover that namespace. The start ticks are field 22 of the
container's `/proc/1/stat`: the kernel hands a freed namespace inode number out again, so the
inode alone does not tell a recreated container from the one the line was written for.
`verified()` is True only while the line is 0 to 30 seconds old and names the namespace this
process is in and the start of this container's PID 1, so a proof for another container, for an
earlier incarnation of this one or from a filter that stopped renewing does not count. The
engine's line must name another namespace and carry any positive start ticks; the engine checks
its own. Everything else, including any I/O error, is False: no proof, no outbound request.
"""

import os
import re
import socket
import stat
import time

from .settings import LISTEN_PORT

DIRECTORY = "/run/media-egress"
NAME = "inbox"
NAMESPACE = "/proc/self/ns/net"
STAT = "/proc/1/stat"
OWNER = 0
MAX_AGE = 30
MAX_BYTES = 53  # ten digits, then twice a space and at most twenty digits, a line feed
LINE = re.compile(rb"([1-9][0-9]{9}) ([1-9][0-9]{0,19}) ([1-9][0-9]{0,19})\n")


def verified() -> bool:
    try:
        return _verified()
    except (OSError, ValueError):
        return False


def start_ticks() -> int:
    """Start time of this container's PID 1 in clock ticks since boot: field 22 of its stat line."""
    descriptor = os.open(STAT, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        line = os.read(descriptor, 4096)
    finally:
        os.close(descriptor)
    # The command name (field 2) may hold spaces and parentheses: count from its last close paren.
    name, close, rest = line.rpartition(b")")
    fields = rest.split()
    if not close or len(fields) < 20 or not re.fullmatch(rb"[1-9][0-9]{0,19}", fields[19]):
        raise ValueError("no start time")
    return int(fields[19])


def leases_valid() -> bool:
    try:
        return verified() and _verified("aria2")
    except (OSError, ValueError):
        return False


def enforced(*_job, connect=socket.create_connection) -> bool:
    """Worker/driver gate. Only a drop between positive and negative loopback controls counts."""
    try:
        if not leases_valid():
            return False
        # Same wildcard HTTP listener, different loopback destination. No HTTP
        # request or DNS, and no contact with a LAN or public canary.
        with connect(("127.0.0.1", LISTEN_PORT), timeout=0.25):
            pass
        try:
            with connect(("127.0.0.2", LISTEN_PORT), timeout=0.25):
                return False
        except TimeoutError:
            pass
        return leases_valid()
    except (OSError, ValueError):
        return False


def read_proof(directory: str, name: str, limit: int) -> bytes | None:
    """A file only the host's root can have written: a root-owned regular file, mode 0644 and at most
    `limit` bytes, in a root-owned folder mounted read-only. None when it is anything else."""
    folder = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(folder)
        if info.st_uid != OWNER or info.st_mode & 0o022 or not os.fstatvfs(folder).f_flag & os.ST_RDONLY:
            return None
        proof = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=folder)
        try:
            info = os.fstat(proof)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != OWNER or stat.S_IMODE(info.st_mode) != 0o644
                    or info.st_size > limit):
                return None
            data = os.read(proof, limit + 1)
            return data if len(data) <= limit else None
        finally:
            os.close(proof)
    finally:
        os.close(folder)


def _verified(name=NAME) -> bool:
    match = LINE.fullmatch(read_proof(DIRECTORY, name, MAX_BYTES) or b"")
    if not match:
        return False
    age = int(time.time()) - int(match[1])
    own = int(match[2]) == os.stat(NAMESPACE).st_ino
    if name == NAME and int(match[3]) != start_ticks():
        return False
    return 0 <= age <= MAX_AGE and own == (name == NAME)
