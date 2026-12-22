"""Runtime download limits, set through `PUT /api/v1/settings/limits`.

`max_concurrent` is how many transfers aria2 runs at once (default 2) and `max_download_mbps`
its overall download rate in Mbit/s (default 0, unlimited). Both are plain integers within
`BOUNDS`: booleans, floats and numeric strings are refused with `LimitError(<key>)`.

The settings table is the source of truth. `set` commits both values, then sends them to aria2
with `changeGlobalOption` as decimal strings (Mbit/s × 125000 = bytes/s). If that call fails the
`RpcError` passes through and the new values stay saved: the engine may or may not have taken
them, and `apply()` sends the saved values again. aria2 keeps these options only in memory, so
call `apply()` on every start of the inbox and after every restart of the engine. A stored value
that is not a canonical in-range integer fails closed instead of falling back to a default.
"""

import re
import threading

from .rpc import RpcError

DEFAULTS = {"max_concurrent": 2, "max_download_mbps": 0}
BOUNDS = {"max_concurrent": (1, 10), "max_download_mbps": (0, 10_000)}
BYTES_PER_MBIT = 125_000
STORED = re.compile(r"0|[1-9][0-9]{0,4}")


class LimitError(ValueError):
    """A limit is not an integer in range. The message is its key, never the value."""


def _check(key: str, value) -> int:
    low, high = BOUNDS[key]
    if type(value) is not int or not low <= value <= high:
        raise LimitError(key)
    return value


class Limits:
    def __init__(self, queue, rpc):
        self.queue, self.rpc = queue, rpc
        self._lock = threading.Lock()  # one save-and-send at a time, so aria2 ends on the saved values

    def get(self) -> dict[str, int]:
        """The saved limits, with the default for a key never set. No RPC."""
        with self.queue._connection() as db:
            stored = {row["key"]: row["value"] for row in db.execute("SELECT key, value FROM settings")}
        limits = dict(DEFAULTS)
        for key in DEFAULTS:
            if key in stored:
                text = stored[key]
                if type(text) is not str or not STORED.fullmatch(text):
                    raise LimitError(key)
                limits[key] = _check(key, int(text))
        return limits

    def set(self, max_concurrent: int, max_download_mbps: int) -> dict[str, int]:
        """Save both limits, then apply them to aria2. Returns what is now in force."""
        limits = {"max_concurrent": _check("max_concurrent", max_concurrent),
                  "max_download_mbps": _check("max_download_mbps", max_download_mbps)}
        with self._lock:
            with self.queue._write() as db:
                db.executemany("INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)",
                               [(key, str(value)) for key, value in limits.items()])
            self._send(limits)
        return limits

    def apply(self) -> dict[str, int]:
        """Send the saved limits to aria2 again: on startup and after an engine restart."""
        with self._lock:
            limits = self.get()
            self._send(limits)
        return limits

    def _send(self, limits):
        options = {"max-concurrent-downloads": str(limits["max_concurrent"]),
                   "max-overall-download-limit": str(limits["max_download_mbps"] * BYTES_PER_MBIT)}
        if self.rpc.call("changeGlobalOption", options) != "OK":
            raise RpcError
