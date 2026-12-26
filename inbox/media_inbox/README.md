# media_inbox

The inbox's Python package. Importing it performs no I/O; `python -m media_inbox` starts it
(`__main__.py`).

Where to start reading:

| Module | Role |
|---|---|
| `runtime.py` | Assembles the service and runs the listener and the periodic workers. |
| `settings.py` | Reads the environment; errors name the key, never the value. |
| `db.py` | The SQLite queue, its schema and the state transitions. |
| `listener.py`, `server.py`, `auth.py` | The HTTP listener, the routes, sign-in and permissions. |
| `approval.py` | Devices the owner allows without a token: the held first item, and how a trusted device is recognised. |
| `security.py` | Destination parsing, vetting and pinned connections. |
| `direct.py`, `torbox.py`, `torbox_http.py`, `relay.py` | The two fetch paths. |
| `addon.py` | Reads which torrent a pasted add-on playback link plays. |
| `aria2.py`, `rpc.py`, `limits.py` | Dispatch to the engine and its JSON-RPC client. |
| `egress.py` | The egress proof check. |
| `playback.py` | Reads the host's report of what is being played, needed before a file is removed. |
| `organise.py`, `inventory.py`, `validation.py`, `naming.py` | Checking finished downloads and proposing names. |
| `imports.py`, `placement.py`, `library.py`, `storage.py` | Placing files in the library and the disk budgets. |
| `health.py`, `backup.py` | Readiness checks, marker files and the daily database copy. |
| `index.html`, `inbox.js`, `inbox.css`, `stream.js` | The web page; `stream.js` is also used by the Bash client. |

The design and its rules are in [../../docs/architecture.md](../../docs/architecture.md) and
[../../docs/invariants.md](../../docs/invariants.md).
