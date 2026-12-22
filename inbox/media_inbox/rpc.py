"""Private JSON-RPC transport to aria2. Standard library only.

`Rpc(secret).call("addUri", [url], options)` sends `aria2.addUri` with the RPC token as its first
parameter and returns aria2's result. `snapshot()` reads the active, waiting and stopped lists in
one `system.multicall` and returns `{gid: row}`. A row holds exactly `KEYS`, as aria2's own
strings (`errorCode` is None when aria2 sends none): file lists, URLs and error messages are
neither requested nor kept. The snapshot fails closed when a list comes back full (`BOUND` rows,
so more may exist), when a GID appears twice and when any row is malformed.

Every failure raises `RpcError` or one of its two subclasses, each with one fixed message and no
chained exception. `RpcRefused` means aria2 answered the call with an error object: the request
was read and refused. Plain `RpcError` means there was no usable answer: a refused connection, a
timeout, an oversized or malformed HTTP reply, a bad argument. aria2's error text can quote the
URL it was given, so none of it is kept, not even its code. After a plain `RpcError` the request
may still have been carried out: reconcile with `snapshot()` before sending it again.

The engine's reservation options (`expected-size`, `expected-etag`) are a patch that a stock aria2
lacks, and a stock aria2 accepts them in `addUri` without a word and ignores them. Two calls prove
them instead: `ensure_guard()` returns only when `aria2.getGlobalOption` lists `expected-size`,
and `start_guarded(gid, options)` starts a download that was added paused only when
`aria2.getOption` shows it carries the reservation that was sent. Both raise `Unguarded` when the
engine answers without the option.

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
GUARD = ("expected-size", "expected-etag")  # the reservation options the engine's patch adds
# A positive answer from getGlobalOption is reused for this long, so a dispatch does not pay a
# round trip for it while the health check (every 30 seconds) keeps it fresh. A swapped engine is
# still caught at the next dispatch: every download is added paused and started only after
# `start_guarded` has seen the reservation on it. A negative or failed answer is never reused.
PROVEN_FOR = 60.0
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
# aria2 answers a call it refuses with 400 (the method failed), 404 (unknown method) or 500.
STATUS = re.compile(r"HTTP/1\.[01] (200|400|404|500)( [ -~]*)?")


class RpcError(Exception):
    """An exchange with aria2 failed. It carries no detail, by design."""

    text = "aria2 rpc failed"

    def __init__(self):
        super().__init__(self.text)


class RpcRefused(RpcError):
    """aria2 answered the call with an error object. Neither its code nor its message is kept."""

    text = "aria2 rpc refused"


class Unguarded(RpcError):
    """aria2 answered, but without the reservation options: it would not enforce them."""

    text = "aria2 reservation unproven"


class Rpc:
    __slots__ = ("_token", "_host", "_port", "_clock", "_proven")

    def __init__(self, secret: str, host: str = HOST, port: int = PORT, *, clock=time.monotonic):
        if not (type(secret) is str and secret and secret.isascii() and secret.isprintable()
                and " " not in secret and type(host) is str and NAME.fullmatch(host)
                and type(port) is int and 1 <= port <= 65535):
            raise RpcError
        self._token = f"token:{secret}"
        self._host = host
        self._port = port
        self._clock = clock
        self._proven = None  # clock time until which the last positive ensure_guard() holds

    def call(self, method: str, *args):
        """Call `aria2.<method>` with the token and `args`; return its result."""
        return _guarded(self._call, method, args)

    def snapshot(self) -> dict[str, dict[str, str | None]]:
        """Every download aria2 knows, by GID, or `RpcError` if the picture may be incomplete."""
        return _guarded(self._snapshot)

    def ensure_guard(self, *, fresh: bool = False) -> None:
        """Return only when the engine lists `expected-size` among its global options.

        Raises `Unguarded` when it answers without it, and `RpcError` or `RpcRefused` when it does
        not answer. A positive answer is reused for `PROVEN_FOR` seconds unless `fresh` is set.
        """
        now = self._clock()
        if not fresh and self._proven is not None and now < self._proven:
            return
        self._proven = None
        options = _guarded(self._call, "getGlobalOption", ())
        value = options.get(GUARD[0]) if type(options) is dict else None
        if type(value) is not str or not NUMBER.fullmatch(value):
            raise Unguarded
        self._proven = now + PROVEN_FOR

    def start_guarded(self, gid: str, options: dict) -> None:
        """Unpause download `gid` only if the engine holds the reservation `options` asked for.

        `options` are those the download was added with: `expected-size` must be a decimal string
        above 0 and come back unchanged from `aria2.getOption`, and so must `expected-etag` when it
        was sent. Otherwise this raises `Unguarded` and the download stays paused. A number instead
        of a string leaves the patched engine's guard off, so it fails here too.
        """
        size = options.get(GUARD[0]) if type(options) is dict else None
        if type(gid) is not str or not GID.fullmatch(gid):
            raise RpcError
        held = _guarded(self._call, "getOption", (gid,))
        if (type(size) is not str or not NUMBER.fullmatch(size) or int(size) == 0 or type(held) is not dict
                or any(key in options and (type(options[key]) is not str or held.get(key) != options[key])
                       for key in GUARD)):
            self._proven = None
            raise Unguarded
        if _guarded(self._call, "unpause", (gid,)) != gid:
            raise RpcError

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
        status, data = _post(self._host, self._port, body)
        reply = json.loads(data.decode("utf-8"))
        if type(reply) is not dict or reply.get("id") != ident:
            raise RpcError
        error = reply.get("error")
        if "result" not in reply and type(error) is dict and type(error.get("code")) is int:
            raise RpcRefused  # an answer: the call was read and refused
        if status != 200 or "error" in reply or "result" not in reply:
            raise RpcError
        return reply["result"]


def _guarded(work, *args):
    try:
        result = work(*args)
        failed = None
    except RpcError as error:
        failed = type(error)
    except Exception:
        failed = RpcError
    if failed is not None:  # raised outside the handler: nothing is chained to the error
        raise failed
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


def _length(head: str) -> tuple[int, int]:
    """The status and body length a reply head announces, after checking the head is one we accept."""
    status, *lines = head.split("\r\n")
    fields = [(name.lower(), value.strip(" \t")) for name, _, value in (line.partition(":") for line in lines)]
    names = [name for name, _ in fields]
    lengths = [value for name, value in fields if name == "content-length"]
    code = STATUS.fullmatch(status)
    if (not code or len(lengths) != 1 or not NUMBER.fullmatch(lengths[0])
            or int(lengths[0]) > MAX_REPLY or "transfer-encoding" in names or "content-encoding" in names):
        raise RpcError
    return int(code[1]), int(lengths[0])


def _post(host: str, port: int, body: bytes) -> tuple[int, bytes]:
    deadline = time.monotonic() + TIMEOUT
    head = (f"POST /jsonrpc HTTP/1.1\r\nHost: {host}:{port}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode("ascii")
    with socket.create_connection((host, port), timeout=TIMEOUT) as sock:
        sock.settimeout(_left(deadline))
        sock.sendall(head + body)
        data, total, end, code = bytearray(), None, -1, None
        while total is None or len(data) < total:
            sock.settimeout(_left(deadline))
            chunk = sock.recv(65536)
            if not chunk:  # closed before the announced length arrived
                raise RpcError
            data += chunk
            if total is None:
                end = data.find(b"\r\n\r\n", 0, MAX_HEAD + 4)
                if end >= 0:
                    code, length = _length(data[:end].decode("ascii"))
                    total = end + 4 + length
                elif len(data) > MAX_HEAD:
                    raise RpcError
    if len(data) != total:  # bytes after the announced body
        raise RpcError
    return code, bytes(data[end + 4:])
