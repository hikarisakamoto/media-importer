"""Private JSON-RPC transport to aria2. Standard library only.

`Rpc(secret).call("addUri", [url], options)` sends `aria2.addUri` with the RPC token as its first
parameter and returns aria2's result. `snapshot()` reads the active, waiting and stopped lists in
one `system.multicall` and returns `{gid: row}`. A row holds exactly `KEYS`, as aria2's own
strings (`errorCode` is None when aria2 sends none): file lists, URLs and error messages are
neither requested nor kept. The snapshot fails closed when a list comes back full (`BOUND` rows,
so more may exist), when a GID appears twice and when any row is malformed.

Every failure raises `RpcError` with one fixed message and no chained exception: a refused
connection, a timeout, an oversized or malformed HTTP reply, an aria2 error object, a bad
argument. aria2's error text can quote the URL it was given, so none of it is surfaced. After an
`RpcError` the request may still have been carried out: reconcile with `snapshot()` before
sending it again.

The socket is used directly, so no proxy is taken from the environment and no redirect is
followed. Each call opens one connection, has `TIMEOUT` seconds for the whole exchange and
accepts at most `MAX_REPLY` body bytes.
"""

import json
import re
import secrets
import socket
import time

HOST = "engine-rpc"
PORT = 6800
TIMEOUT = 10.0  # seconds from connect to the last reply byte
MAX_HEAD = 16 * 1024
MAX_REPLY = 4 * 1024 * 1024
BOUND = 1001  # one more than max-download-result in engine/aria2.conf
KEYS = ("gid", "status", "completedLength", "totalLength", "errorCode", "dir")
LISTS = (  # method, paging window, the statuses that list may hold
    ("tellActive", (), frozenset({"active"})),
    ("tellWaiting", (0, BOUND), frozenset({"waiting", "paused"})),
    ("tellStopped", (0, BOUND), frozenset({"complete", "error", "removed"})),
)

METHOD = re.compile(r"[A-Za-z]{1,64}")
NAME = re.compile(r"[A-Za-z0-9.-]{1,253}")
GID = re.compile(r"[0-9a-f]{16}")
NUMBER = re.compile(r"[0-9]{1,19}")
STATUS = re.compile(r"HTTP/1\.[01] 200( [ -~]*)?")


class RpcError(Exception):
    """An exchange with aria2 failed. It carries no detail, by design."""

    def __init__(self):
        super().__init__("aria2 rpc failed")


class Rpc:
    __slots__ = ("_token", "_host", "_port")

    def __init__(self, secret: str, host: str = HOST, port: int = PORT):
        if not (type(secret) is str and secret and secret.isascii() and secret.isprintable()
                and " " not in secret and type(host) is str and NAME.fullmatch(host)
                and type(port) is int and 1 <= port <= 65535):
            raise RpcError
        self._token = f"token:{secret}"
        self._host = host
        self._port = port

    def call(self, method: str, *args):
        """Call `aria2.<method>` with the token and `args`; return its result."""
        return _guarded(self._call, method, args)

    def snapshot(self) -> dict[str, dict[str, str | None]]:
        """Every download aria2 knows, by GID, or `RpcError` if the picture may be incomplete."""
        return _guarded(self._snapshot)

    def _call(self, method, args):
        if type(method) is not str or not METHOD.fullmatch(method):
            raise RpcError
        return self._send(f"aria2.{method}", [self._token, *args])

    def _snapshot(self):
        calls = [{"methodName": f"aria2.{name}", "params": [self._token, *window, list(KEYS)]}
                 for name, window, _ in LISTS]
        replies = self._send("system.multicall", [calls])
        if type(replies) is not list or len(replies) != len(LISTS):
            raise RpcError
        rows = {}
        for (_, _, statuses), reply in zip(LISTS, replies):
            # A result arrives wrapped in a one-item list; a failed call is an error object.
            if type(reply) is not list or len(reply) != 1 or type(reply[0]) is not list or len(reply[0]) >= BOUND:
                raise RpcError
            for item in reply[0]:
                row = _row(item, statuses)
                if row["gid"] in rows:
                    raise RpcError
                rows[row["gid"]] = row
        return rows

    def _send(self, method, params):
        ident = secrets.token_hex(8)
        body = json.dumps({"jsonrpc": "2.0", "id": ident, "method": method, "params": params}).encode("ascii")
        reply = json.loads(_post(self._host, self._port, body).decode("utf-8"))
        if type(reply) is not dict or reply.get("id") != ident or "error" in reply or "result" not in reply:
            raise RpcError
        return reply["result"]


def _guarded(work, *args):
    try:
        result = work(*args)
        failed = False
    except Exception:
        failed = True
    if failed:  # raised outside the handler: nothing is chained to the error
        raise RpcError
    return result


def _row(item, statuses) -> dict[str, str | None]:
    if type(item) is not dict:
        raise RpcError
    gid, status, done, total, code, folder = (item.get(key) for key in KEYS)
    if not (type(gid) is str and GID.fullmatch(gid)
            and type(status) is str and status in statuses
            and type(done) is str and NUMBER.fullmatch(done)
            and type(total) is str and NUMBER.fullmatch(total)
            and (code is None or type(code) is str and NUMBER.fullmatch(code))
            and type(folder) is str and len(folder) <= 4096):
        raise RpcError
    return dict(zip(KEYS, (gid, status, done, total, code, folder)))


def _left(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise RpcError
    return left


def _length(head: str) -> int:
    """The body length a reply head announces, after checking the head is one we accept."""
    status, *lines = head.split("\r\n")
    fields = [(name.lower(), value.strip(" \t")) for name, _, value in (line.partition(":") for line in lines)]
    names = [name for name, _ in fields]
    lengths = [value for name, value in fields if name == "content-length"]
    if (not STATUS.fullmatch(status) or len(lengths) != 1 or not NUMBER.fullmatch(lengths[0])
            or int(lengths[0]) > MAX_REPLY or "transfer-encoding" in names or "content-encoding" in names):
        raise RpcError
    return int(lengths[0])


def _post(host: str, port: int, body: bytes) -> bytes:
    deadline = time.monotonic() + TIMEOUT
    head = (f"POST /jsonrpc HTTP/1.1\r\nHost: {host}:{port}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode("ascii")
    with socket.create_connection((host, port), timeout=TIMEOUT) as sock:
        sock.settimeout(_left(deadline))
        sock.sendall(head + body)
        data, total, end = bytearray(), None, -1
        while total is None or len(data) < total:
            sock.settimeout(_left(deadline))
            chunk = sock.recv(65536)
            if not chunk:  # closed before the announced length arrived
                raise RpcError
            data += chunk
            if total is None:
                end = data.find(b"\r\n\r\n", 0, MAX_HEAD + 4)
                if end >= 0:
                    total = end + 4 + _length(data[:end].decode("ascii"))
                elif len(data) > MAX_HEAD:
                    raise RpcError
    if len(data) != total:  # bytes after the announced body
        raise RpcError
    return bytes(data[end + 4:])
