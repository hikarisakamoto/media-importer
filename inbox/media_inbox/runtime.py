"""Single writer process. Production assembly has no synthetic transport or gate overrides."""

import fcntl
import os
import re
import signal
import sqlite3
import sys
import threading
import time
from contextlib import ExitStack
from pathlib import Path

from . import egress, playback, providers, security
from .approval import Approval
from .aria2 import Driver
from .auth import Auth
from .backup import Backup
from .cleanup import Cleanup
from .db import Conflict, Queue, SchemaVersionError
from .direct import Direct, Held
from .health import Health
from .imports import Imports
from .inputs import Inputs, _cipher
from .library import Library
from .limits import Limits
from .listener import Listener
from .organise import Organiser
from .relay import BridgeRelay
from .rpc import Rpc, RpcError
from .server import Jobs
from .settings import LISTEN_PORT, ConfigError, address, flag
from .storage import Storage
from .torbox import TorBox


def _key(root, name):
    with (root / name).open("rb") as stream:
        value = stream.read(66).removesuffix(b"\n")
    if not re.fullmatch(rb"[0-9a-fA-F]{64}", value):
        raise ConfigError(name)
    return value.decode("ascii")


def _resolve(host, port):
    if not egress.enforced():
        raise Held
    return security.system_resolve(host, port)


def assemble(settings, root, state, *, api=None, relay=None):
    enabled_provider = settings.torbox_auth == "query"
    if (settings.torbox_auth not in ("disabled", "query")
            or enabled_provider != (api is not None) or enabled_provider != (relay is not None)):
        raise ConfigError("TORBOX_AUTH")
    accounts = providers.load(root / "providers")
    accepted = providers.Providers(accounts.require_torbox() if enabled_provider else None)
    signing = bytes.fromhex(_key(root, "inbox_secret_key"))
    rpc = Rpc(_key(root, "aria2_rpc_secret"), settings.rpc_host, settings.rpc_port)
    link = root / "inbox_link_key"
    _cipher(link)
    queue = Queue(state / "inbox.sqlite")
    auth = Auth(queue, settings.public_origin, signing)
    inputs = Inputs(queue, link, security.Policy(settings.allow_http, settings.allowed_ports))
    # Devices allowed without a token: off, by a cookie, or by the proxy's device id first.
    approval = (Approval(queue, inputs, header=settings.device_approval == "header")
                if settings.device_approval != "off" else None)
    auth.approval = approval
    storage = Storage(queue, settings)
    library = Library(queue, settings, state=state)
    library.refresh()
    # Without a fresh report of what is being played nothing is removed (playback.py).
    cleanup = Cleanup(auth, playback.status, present=library.present)
    organiser = Organiser(Imports(storage, library, cleanup), auto=settings.import_auto_accept)
    driver = Driver(queue, rpc, storage=storage)
    limits = Limits(queue, rpc)
    health = Health(queue, rpc, storage, egress=egress.enforced,
                    library=lambda: library.available, state=state,
                    backup_at=settings.backup_at, backup_grace=settings.backup_grace)
    provider = (TorBox(inputs, driver, settings, secret=root / "providers", api=api,
                       relay=relay, resolve=_resolve) if enabled_provider else None)
    jobs = Jobs(auth, inputs, accepted, settings, resolve=_resolve, torbox=provider,
                cleanup=cleanup, organiser=organiser, driver=driver, limits=limits, health=health,
                storage=storage, approval=approval)
    direct = Direct(inputs, driver)
    backup = Backup(queue, state, at=settings.backup_at, grace=settings.backup_grace)

    def process():
        # Placement and dispatch share the disk budget. Never admit new bytes
        # between a placement's free-space check and its final allocation.
        try:
            organiser.tick()
        except (Conflict, OSError, sqlite3.Error):
            pass
        # Reapply after an engine restart, including one between polls.
        limits.apply()
        # The two passes are independent: a dependency fault in one does not skip the other. The
        # first such fault is raised afterwards, as before; any other error stops the worker at once.
        fault = None
        for adapter in (direct, provider):
            if adapter is None:
                continue
            try:
                adapter.tick()
            except (Conflict, RpcError, OSError, sqlite3.Error) as error:
                fault = fault or error
        if fault is not None:
            raise fault

    return jobs, ((driver.poll, 1), (process, 5),
                  (backup.tick, 30), (health.check, 30))


def run(server, tasks, stop):
    failed = threading.Event()

    def periodic(work, interval):
        while not stop.is_set():
            try:
                work()
            except (Conflict, RpcError, OSError, sqlite3.Error):
                pass  # pending work survives; health probes report dependency outages
            except Exception:
                failed.set()
                stop.set()
                return
            stop.wait(interval)

    listener = threading.Thread(target=server.serve_forever, daemon=True)
    workers = [threading.Thread(target=periodic, args=task, daemon=True) for task in tasks]
    listener.start()
    try:
        for worker in workers:
            worker.start()
        while not stop.wait(1):
            if not listener.is_alive():
                failed.set()
                break
    finally:
        stop.set()
        server.shutdown()
        # Allow a full RPC or HTTP timeout and leave room for the listener's
        # five-second drain within Compose's 30-second stop grace period.
        deadline = time.monotonic() + 20
        for worker in workers:
            if worker.ident is not None:
                worker.join(max(0, deadline - time.monotonic()))
    if failed.is_set() or any(worker.is_alive() for worker in workers):
        print("media-inbox: worker stopped unexpectedly or timed out", file=sys.stderr)
        return 1
    return 0


def serve(settings, env, root, *, api=None):
    state = Path("/state")
    gateway = address(env, "INBOX_GATEWAY")
    setup = flag(env, "INBOX_SETUP")
    os.umask(0o077)
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    with (state / ".worker.lock").open("a") as lock, ExitStack() as stack:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if api is None and settings.torbox_auth == "query":
            from .torbox_http import Transport
            api = Transport(egress.enforced)
        relay = (stack.enter_context(BridgeRelay(time.time, settings.relay_bind, settings.relay_peer))
                 if api is not None else None)
        try:
            jobs, tasks = assemble(settings, root, state, api=api, relay=relay)
        except SchemaVersionError as error:
            # Usually a database written by a newer release; it is left as it was.
            print(f"media-inbox: {error}", file=sys.stderr)
            return 1
        with Listener(("0.0.0.0", LISTEN_PORT), jobs, gateway=gateway, setup=setup) as server:
            return run(server, tasks, stop)
