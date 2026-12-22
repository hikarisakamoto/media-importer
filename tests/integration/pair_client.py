#!/usr/bin/env python3
"""The inbox side of the pair test (pair_test.sh). Runs inside the inbox image, next to a running engine.

    python3 pair_client.py patched|stock

It uses the inbox's own code: the RPC client (`media_inbox.rpc`), the dispatch driver (`media_inbox.aria2`)
and the health check (`media_inbox.health`), against the engine at `engine-rpc:6800` and the source
`pair_fixture.py` at `fixture:8080`. The RPC secret is read from /run/secrets/aria2_rpc_secret. Each check
prints one "ok:" line; the first failure prints "FAIL:" and exits 1. Nothing it prints comes from the engine.
"""

import json
import secrets
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace

from media_inbox.aria2 import Driver, NotReady, Transfer
from media_inbox.db import Queue
from media_inbox.health import Health
from media_inbox.rpc import Rpc, RpcRefused, Unguarded
from media_inbox.security import Destination, Vetted

FIXTURE, PORT = "fixture", 8080
SIZE, ETAG = 1024 * 1024 + 123, '"pair-v1"'  # pair_fixture.py's object
RESERVATION_ERROR = "Response outside reservation"  # the patch's abort message
WAIT = 60  # seconds for a download to finish or fail


def fail(message):
    print(f"FAIL: {message}", flush=True)
    sys.exit(1)


def ok(message):
    print(f"ok: {message}", flush=True)


def counts():
    with urllib.request.urlopen(f"http://{FIXTURE}:{PORT}/_count", timeout=10) as reply:
        return json.load(reply)


def url(path):
    return Destination("http", FIXTURE, PORT, path).url


def settle(rpc, gid):
    """Wait until download `gid` stops; return its status, error code and error message."""
    deadline = time.monotonic() + WAIT
    while time.monotonic() < deadline:
        row = rpc.call("tellStatus", gid, ["status", "errorCode", "errorMessage"])
        if row["status"] in {"complete", "error", "removed"}:
            return row["status"], row.get("errorCode"), row.get("errorMessage")
        time.sleep(0.2)
    fail(f"download {gid} did not stop within {WAIT} s")


def add(rpc, path, **reservation):
    """Add a download the way the driver does (paused, then started once the reservation is proven)."""
    gid = secrets.token_hex(8)
    options = {"gid": gid, "dir": f"/downloads/{gid}", "out": "media.bin", "max-tries": "1", "pause": "true",
               "allow-overwrite": "false", "auto-file-renaming": "false", **reservation}
    if rpc.call("addUri", [url(path)], options) != gid:
        fail("addUri did not answer with the GID it was given")
    return gid, options


def setup(root):
    queue = Queue(root / "inbox.sqlite")
    rpc = Rpc(Path("/run/secrets/aria2_rpc_secret").read_text().strip(), "engine-rpc", 6800)
    storage = SimpleNamespace(maximum=1 << 40, admit=lambda *_: True, healthy=lambda: True)
    driver = Driver(queue, rpc, storage=storage, gate=lambda *_: True, incoming=root / "incoming")
    health = Health(queue, rpc, storage, egress=lambda: True, library=lambda: True, state=root / "state")
    return queue, rpc, driver, health


def job(queue):
    jid = queue.submit(secrets.token_hex(8), submitter="pair-test")
    queue.transition(jid, "resolving")
    return jid


def transfer(path="/media.bin"):
    source = Vetted(Destination("http", FIXTURE, PORT, path), ())
    return Transfer(source, "media.bin", SIZE, ETAG, True, etag=ETAG)


def patched(root):
    queue, rpc, driver, health = setup(root)
    rpc.ensure_guard()
    ok("probe: the patched engine lists expected-size (ensure_guard passes)")
    if health.check()["aria2"] is not True:
        fail("health check aria2 is false on the patched engine")
    ok("health check aria2 is true")

    jid = job(queue)
    gid = driver.dispatch(jid, transfer())
    if gid is None or queue.get(jid)["state"] != "downloading":
        fail("the driver did not dispatch to the patched engine")
    held = rpc.call("getOption", gid)
    if (held.get("expected-size"), held.get("expected-etag")) != (str(SIZE), ETAG):
        fail("the dispatched download does not carry the reservation")
    status, code, _ = settle(rpc, gid)
    if status != "complete":
        fail(f"a download matching size and ETag ended {status} (error code {code})")
    ok("driver dispatch with matching size and ETag completes")

    for name, path, reservation in (
            ("size one byte larger", "/media.bin", {"expected-size": str(SIZE + 1)}),
            ("size one byte smaller", "/media.bin", {"expected-size": str(SIZE - 1)}),
            ("different ETag", "/media.bin", {"expected-size": str(SIZE), "expected-etag": '"pair-v2"'}),
            ("ETag without its quotes", "/media.bin", {"expected-size": str(SIZE), "expected-etag": "pair-v1"}),
            ("a redirect to the right object", "/moved", {"expected-size": str(SIZE), "expected-etag": ETAG})):
        before = counts()
        gid, options = add(rpc, path, **reservation)
        rpc.start_guarded(gid, options)
        status, code, message = settle(rpc, gid)
        if (status, code, message) != ("error", "1", RESERVATION_ERROR):
            fail(f"{name}: ended {status}, error code {code}, not the reservation error")
        after = counts()
        if path == "/moved" and (after["/moved"] - before["/moved"], after["/media.bin"] - before["/media.bin"]) != (1, 0):
            fail(f"{name}: the redirect was followed ({after} after {before})")
        ok(f"{name}: refused with error code 1, \"{RESERVATION_ERROR}\"")

    try:
        add(rpc, "/media.bin", **{"expected-size": "-1"})
    except RpcRefused:
        ok("an addUri the engine refuses (expected-size -1) is told apart from a missing answer (RpcRefused)")
    else:
        fail("the engine took expected-size -1, or its refusal was not recognised")


def stock(root):
    queue, rpc, driver, health = setup(root)
    try:
        rpc.ensure_guard()
    except Unguarded:
        ok("probe: the stock engine does not list expected-size (ensure_guard raises Unguarded)")
    else:
        fail("ensure_guard passed on a stock engine")
    if health.check()["aria2"] is not False:
        fail("health check aria2 is true on the stock engine")
    ok("health check aria2 is false")

    before = counts()
    jid = job(queue)
    if driver.gate(jid, 0) is not False:
        fail("the driver's gate is open on a stock engine")
    ok("the driver's gate is closed, so the fetchers start nothing")
    try:
        driver.dispatch(jid, transfer())
    except NotReady:
        pass
    else:
        fail("the driver dispatched to a stock engine")
    row = queue.get(jid)
    if (row["state"], row["dispatch_key"]) != ("resolving", None):
        fail("a held dispatch changed the job")
    ok("driver holds the dispatch (NotReady): no addUri, the job stays pending")

    # What the probe protects against: the stock engine takes the options without an error.
    gid, options = add(rpc, "/media.bin", **{"expected-size": str(SIZE + 1), "expected-etag": '"pair-v2"'})
    ok("stock engine accepts addUri with expected-size and expected-etag silently")
    try:
        rpc.start_guarded(gid, options)
    except Unguarded:
        rpc.call("forceRemove", gid)
        ok("start_guarded refuses the stock engine's download; it was removed unstarted")
    else:
        fail("start_guarded started a download on a stock engine")
    if gid in rpc.snapshot():
        fail("a paused download removed by forceRemove left a result in the engine")
    ok("removing the paused download leaves no result in the engine's lists")
    if counts() != before:
        fail(f"the source was contacted ({counts()} after {before})")
    ok("the source saw no request from the stock engine")


if __name__ == "__main__":
    if sys.argv[1:] not in (["patched"], ["stock"]):
        fail("usage: pair_client.py patched|stock")
    with tempfile.TemporaryDirectory() as folder:
        {"patched": patched, "stock": stock}[sys.argv[1]](Path(folder))
    print(f"pair client: all {sys.argv[1]} engine checks passed", flush=True)
