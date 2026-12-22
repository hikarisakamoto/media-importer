"""Write the golden schema-7 database as an SQL dump, with the test values that unlock it.

    python -B make_golden_v7.py PACKAGE OUTPUT

PACKAGE is the folder of an inbox package that writes schema 7 (its folder name is imported as the
package, so `media_inbox` and an older build's differently named copy both work). OUTPUT is the folder
that receives `golden-v7.sql` and `golden-v7.json`. Needs the locked requirements and Linux (`/proc`).

The database is filled through the package's own methods, so it holds what that build stores, not
what a test thinks it stores. Every value is synthetic. Randomness and time are made deterministic:
`os.urandom` (and the copy the `random` module keeps, which `secrets` uses) returns a fixed stream,
and the queue gets a fixed clock, so the same package always gives the same dump. Two steps cannot
run for real here and are replaced at their edge only:

- Placement links real video files across folders. The generator writes the same two updates the
  importer writes around it (`published_device`, `published_inode`, then `state='placed'`), then
  registers the files and marks the job imported through the importer's own calls.
- The Watch Later register records a file's device, inode, size and times. `_identity` is replaced by
  a fixed synthetic identity per name, so the dump does not depend on the machine; the files it
  opens and removes are real empty files in a temporary folder.

The checked-in dump was made from the package of the earlier private build that created the
existing version-7 databases, so the tests prove that the current code opens what that build wrote.
"""

import hashlib
import importlib
import json
import os
import random
import sqlite3
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

START = 1_800_000_000.0          # 2027-01-15T08:00:00Z; every time in the database is after it
ORIGIN = "https://media.example.test"
PASSWORD = "synthetic-owner-password-v7"
SIGNING_KEY = "synthetic-session-signing-key-for-golden-v7"
LINK_KEY = "00112233445566778899aabbccddeeff" * 2
DIRECT_URL = "https://files.example.org/synthetic/golden-direct.mkv"
VOLATILE_URL = "https://files.example.net/synthetic/golden-volatile.mp4"
DEVICE = "synthetic-phone"
PROVIDER_KEY = "synthetic-provider-key-golden-v7"
PROVIDER_CREATED = 4242


class Clock:
    def __init__(self):
        self.now = START

    def __call__(self):
        return self.now

    def step(self, seconds=1.0):
        self.now += seconds


@contextmanager
def fixed_randomness(seed=b"golden-v7"):
    counter = 0

    def urandom(n):
        nonlocal counter
        out = b""
        while len(out) < n:
            counter += 1
            out += hashlib.sha256(seed + counter.to_bytes(8, "big")).digest()
        return out[:n]

    saved = os.urandom, random._urandom
    os.urandom = random._urandom = urandom
    try:
        yield
    finally:
        os.urandom, random._urandom = saved


def load(package_dir):
    package_dir = Path(package_dir).resolve()
    sys.path.insert(0, str(package_dir.parent))
    name = package_dir.name
    return SimpleNamespace(**{module: importlib.import_module(f"{name}.{module}") for module in (
        "db", "auth", "inputs", "cleanup", "imports", "limits", "health", "torbox")})


def cookie_value(header):
    return header.split(";", 1)[0].split("=", 1)[1]


def build(pkg, work):
    clock = Clock()
    db_path = work / "inbox.sqlite"
    q = pkg.db.Queue(db_path, clock=clock, jitter=lambda: 0.0)
    key_file = work / "inbox_link_key"
    key_file.write_text(LINK_KEY + "\n")
    inputs = pkg.inputs.Inputs(q, key_file)
    auth = pkg.auth.Auth(q, ORIGIN, SIGNING_KEY.encode())
    jobs = {}

    def job(label, jid):
        jobs[label] = jid
        clock.step()
        return jid

    def torbox(label, item, *, admission=None):
        return job(label, inputs.torbox(item, 0, submitter="owner", admission=admission))

    def move(jid, *targets):
        for target in targets:
            clock.step()
            q.transition(jid, target)

    def download(jid, size=1_000_000, name="media.mkv"):
        move(jid, "resolving")
        key = q.prepare_dispatch(jid, size, name=name, identity=f"synthetic-etag-{jid[-4:]}")
        clock.step()
        q.reconcile(jid, key, found=True)

    def control(jid, action, *, finish=True):
        clock.step()
        q.request_control(jid, action)
        if finish:
            clock.step()
            q.finish_control(jid, action)

    # The owner, one device, a session for each.
    auth.setup(pkg.auth.Request(origin=ORIGIN, restricted_setup=True), PASSWORD)
    clock.step()
    owner = cookie_value(auth.login(pkg.auth.Request(origin=ORIGIN), password=PASSWORD))
    clock.step()
    token = auth.issue(pkg.auth.Request(origin=ORIGIN, cookie=owner), DEVICE)
    clock.step()
    device = cookie_value(auth.login(pkg.auth.Request(origin=ORIGIN), token=token))

    # One job in every state, through the queue's own transitions.
    admission = pkg.db.Admission(max_queue=100, per_hour=60, category="movie",
                                 title="Synthetic Golden Title", profile=None)
    direct = job("queued", inputs.direct(DIRECT_URL, submitter="owner", admission=admission))
    move(torbox("resolving", 101), "resolving")
    move(torbox("pending-selection", 102), "resolving", "pending-selection")
    jid = torbox("pending-provider", 103)
    move(jid, "resolving")
    q.wait_provider(jid)
    jid = torbox("waiting-space", 104)
    move(jid, "resolving")
    q.prepare_dispatch(jid, 5_000_000, name="media.mkv", identity=None,
                       storage=SimpleNamespace(admit=lambda *_: False))
    download(torbox("downloading", 105))
    jid = torbox("paused", 106)
    download(jid)
    control(jid, "pause")
    jid = job("link-expired", inputs.direct(VOLATILE_URL, submitter=DEVICE, volatile=True))
    download(jid, name="media.mp4")
    q.recheck_direct(jid)
    jid = torbox("verifying", 107)
    download(jid)
    move(jid, "verifying")
    jid = torbox("quarantine", 108)
    download(jid)
    move(jid, "verifying", "quarantine")
    jid = torbox("failed", 109)
    move(jid, "resolving")
    q.reject_source(jid, "object-missing")
    jid = torbox("cancelled", 110)
    download(jid)
    control(jid, "cancel")
    # Two more shapes the code stores: a retry waiting for its delay, a dispatch never confirmed.
    jid = torbox("queued-after-attempt", 111)
    move(jid, "resolving")
    q.fail_attempt(jid, retry_after=120)
    jid = torbox("resolving-unknown-dispatch", 112)
    move(jid, "resolving")
    q.prepare_dispatch(jid, 2_000_000, name="media.mkv", identity=None)
    jid = torbox("resolving-absent-dispatch", 113)
    move(jid, "resolving")
    key = q.prepare_dispatch(jid, 2_000_000, name="media.mkv", identity=None)
    clock.step()
    q.reconcile(jid, key, found=False)

    # The Watch Later journal: confirm a reviewed plan, place it, register it, import it.
    library = work / "library"
    (library / "temporary").mkdir(parents=True)
    cleanup = pkg.cleanup.Cleanup(auth, lambda _: {"active": False, "played": True}, root=library / "temporary")
    importer = pkg.imports.Imports(SimpleNamespace(queue=q), SimpleNamespace(root=library), cleanup)
    identities = {}

    def identity(parent, name):
        return identities[name]

    pkg.cleanup._identity = identity

    def reviewed(label, item, title):
        jid = torbox(label, item)
        download(jid)
        move(jid, "verifying", "review")
        video = f"{title}/{title}.mkv"
        files = [pkg.imports.File("media.mkv", video, "video", 1_000_000,
                                  hashlib.sha256(f"partial {title}".encode()).hexdigest(),
                                  hashlib.sha256(f"full {title}".encode()).hexdigest(), 64769, item * 10),
                 pkg.imports.File("media.en.srt", f"{title}/{title}.en.srt", "subtitle", 2_000,
                                  hashlib.sha256(f"partial {title} srt".encode()).hexdigest(),
                                  hashlib.sha256(f"full {title} srt".encode()).hexdigest(), 64769, item * 10 + 1)]
        clock.step()
        importer.confirm(jid, files)
        return jid, files

    def place(jid, files):
        for number, f in enumerate(files):
            folder = library / "temporary" / f.target.rpartition("/")[0]
            folder.mkdir(parents=True, exist_ok=True)
            (library / "temporary" / f.target).touch()
            name = f.target.rpartition("/")[2]
            identities[name] = (64770, 9000 + len(identities), f.size,
                                int(clock() * 1e9), int(clock() * 1e9))
            with q._write() as db:
                db.execute("""UPDATE files SET published_device=?,published_inode=?,state='linking'
                    WHERE job_id=? AND path_in_job=?""", (*identities[name][:2], jid, f.source))
                db.execute("UPDATE files SET state='placed' WHERE job_id=? AND path_in_job=?", (jid, f.source))
            clock.step()
        with q._write() as db:
            for f in files:
                cleanup.register(db, jid, f.source, f.target)
            q._move(db, q._get(db, jid), "imported", review_reason=None)

    jid, files = reviewed("waiting-library", 120, "Synthetic Waiting Film (2001)")
    clock.step()
    q.wait_library(jid)
    clock.step(700)
    kept, files = reviewed("imported", 121, "Synthetic Kept Film (2002)")
    place(kept, files)
    removed, files = reviewed("imported-and-removed", 122, "Synthetic Removed Film (2003)")
    place(removed, files)
    request = pkg.auth.Request(origin=ORIGIN, cookie=owner)
    for f in files:
        chosen = cleanup.select(request, removed, f.source)
        clock.step()
        cleanup.confirm(request, chosen["confirm"])
    jid = torbox("review", 123)
    download(jid)
    move(jid, "verifying", "review")
    control(jid, "cancel", finish=False)          # a control the worker has not finished yet
    reviewed("organising", 124, "Synthetic Organising Film (2004)")

    # Saved settings: limits, the provider's back-off, the health stamp, then the import hold
    # last (a held queue refuses the moves above).
    clock.step()
    pkg.limits.Limits(q, SimpleNamespace(call=lambda *_: "OK")).set(3, 40)
    secret = work / "providers"
    secret.write_text(f'[torbox]\napi_key="{PROVIDER_KEY}"\n')
    secret.chmod(0o600)
    provider = pkg.torbox.TorBox(inputs, SimpleNamespace(gate=lambda *_: True),
                                 SimpleNamespace(torbox_auth="bearer"), secret=secret,
                                 api=lambda target, headers: (429, "120", b""),
                                 remote=lambda action, kind, value, headers:
                                     PROVIDER_CREATED if action == "create" else None)
    clock.step()
    provider.prepare_remote("a" * 40)                                  # consent row, never confirmed
    clock.step()
    challenge = provider.prepare_remote("b" * 40)["confirm"]
    clock.step()
    provider.prepare_remote("b" * 40, confirm=challenge)               # create row with its item
    clock.step()
    try:
        provider._call(None, provider._account(), "mylist", {"id": 1})
    except pkg.torbox.Retry:
        pass
    clock.step()
    pkg.health.Health(q, None, SimpleNamespace(healthy=lambda: True), egress=lambda: True,
                      library=lambda: True, state=work, clock=clock)._database()
    clock.step()
    q.maintenance("pause")

    with q._connection() as db:
        states = {row["id"]: row["state"] for row in db.execute("SELECT id, state FROM jobs")}
        retry = float(db.execute("SELECT value FROM settings WHERE key='torbox.retry'").fetchone()[0])
        watch_later = [row[0] for row in db.execute(
            "SELECT relative FROM temporary_files WHERE removed IS NULL ORDER BY relative")]
    values = {
        "about": "Test values for golden-v7.sql. Every value is synthetic; see make_golden_v7.py.",
        "schema_version": 7,
        "clock": clock(),
        "origin": ORIGIN,
        "owner_password": PASSWORD,
        "session_signing_key": SIGNING_KEY,
        "link_key_hex": LINK_KEY,
        "direct_link": {"job": direct, "url": DIRECT_URL},
        "device": {"name": DEVICE, "token": token},
        "sessions": {"owner": owner, "device": device},
        "limits": {"max_concurrent": 3, "max_download_mbps": 40},
        "imports_hold": "pause",
        "provider_retry_until": retry,
        "watch_later": watch_later,
        "jobs": [{"label": label, "id": jid, "state": states[jid]} for label, jid in jobs.items()],
    }
    return db_path, values


def main(argv):
    if len(argv) != 3:
        print(__doc__.strip().splitlines()[2].strip(), file=sys.stderr)
        return 2
    pkg = load(argv[1])
    output = Path(argv[2])
    with tempfile.TemporaryDirectory() as tmp, fixed_randomness():
        db_path, values = build(pkg, Path(tmp))
        db = sqlite3.connect(db_path)
        try:
            assert db.execute("PRAGMA user_version").fetchone()[0] == 7
            lines = list(db.iterdump())
        finally:
            db.close()
    header = ["-- Golden inbox database, schema version 7. Synthetic data only.",
              "-- Made by make_golden_v7.py; rebuild with sqlite3.Connection.executescript.",
              "PRAGMA user_version=7;"]
    (output / "golden-v7.sql").write_text("\n".join(header + lines) + "\n")
    (output / "golden-v7.json").write_text(json.dumps(values, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
