# State read contract, version 1

Some programs outside the inbox read its database directly. An example is a host tool that decides
when the service may be stopped, or that makes the nightly copy while the service is stopped. This
file says what such a program may rely on, and what it may not. The same content, in a form a program
can load, is [`state-read.v1.json`](state-read.v1.json). The test
[`inbox/tests/test_state_contract.py`](../../inbox/tests/test_state_contract.py) checks every entry
against the code, so a change that breaks the contract fails the build.

Version 1 applies to schema version 7 (`PRAGMA user_version` 7).

## The database

The database is `inbox.sqlite` in the inbox's state folder (`/state` inside the image). It runs in WAL
mode. The inbox opens a connection for each operation and closes it right after.

## How to read it

- Read only. Never write, never keep a transaction open, and close the connection after each read.
- **While the inbox runs** (a file `inbox.sqlite-wal` exists beside the database), open
  `file:<path>?mode=ro`. The reader sees the last committed state and does not block the inbox. It needs
  read access to the database and to its `-wal` and `-shm` files.
- **While the inbox is stopped** (no `-wal` file), open `file:<path>?mode=ro&immutable=1`. Note the
  database's inode, size and modification time before the read and compare them after it. If any of
  them changed, or a `-wal` file appeared, the inbox started during the read: throw the rows away.
- Do not use a plain `mode=ro` connection on a stopped database. SQLite can then create `-wal` and
  `-shm` files and leave them behind.
- If a reader's connection is the last one to close, SQLite leaves the `-wal` and `-shm` files in
  place. The inbox removes them the next time it opens and closes the database. Until then the database
  does not count as cleanly closed, so keep reads short.

## The two queries

Both are promised word for word: they keep working and keep their meaning for as long as this version
of the contract holds.

**Job counts.** How many jobs are in each state. A state with no job is not in the result.

```sql
SELECT state, count(*) FROM jobs GROUP BY state
```

**Watch Later files.** The paths, relative to the library's temporary folder, of the files the inbox
placed there for imported jobs and has not removed. The order is not promised.

```sql
SELECT t.relative FROM temporary_files t JOIN jobs j ON j.id = t.job_id WHERE t.removed IS NULL AND j.state = 'imported'
```

### Worked example

A small synthetic database: four jobs. One is `queued`, one `resolving`, two `imported`. The first
imported job has one file in the temporary folder; the second job's file was removed. The answers,
read with `immutable=1` after the inbox closed the database:

| Query | Columns | Rows |
|---|---|---|
| Job counts | `state`, `count(*)` | `('imported', 2)`, `('queued', 1)`, `('resolving', 1)` |
| Watch Later files | `relative` | `('Example Film (2001)/Example Film (2001).mkv',)` |

Afterwards the state folder held only `inbox.sqlite`.

## Job states and whether the service may stop

Each state has a class. **Idle**: the job waits for the owner or has ended; the inbox does no work for
it on its own, so the service may be stopped. **Active**: the inbox still works on the job by itself
(resolving, waiting to retry, transferring, checking or placing); the service should keep running.

| State | Class |
|---|---|
| `queued` | active |
| `resolving` | active |
| `pending-provider` | active |
| `waiting-space` | active |
| `downloading` | active |
| `link-expired` | active |
| `verifying` | active |
| `organising` | active |
| `waiting-library` | active |
| `pending-selection` | idle |
| `paused` | idle |
| `review` | idle |
| `quarantine` | idle |
| `failed` | idle |
| `cancelled` | idle |
| `imported` | idle |

The test checks that this list is exactly the set of states the code can store, and that a job is
active exactly when the worker's recovery pass picks it up by itself. A reader that finds a state not
in this list must treat it as active.

### What the job counts cannot show

The job count query sees only each job's state. Some rows are work the inbox does by itself whatever
their state, and version 1 does not promise to report them:

- a control the worker has not finished yet (`jobs.control` is not NULL), for example a cancel
  requested for a job in `review`;
- a dispatch not yet confirmed (`jobs.dispatch_status = 'unknown'`);
- a job in `review` or `quarantine` with a recorded decision the worker has not applied yet
  (`jobs.review_action` is not NULL), including one set automatically when `IMPORT_AUTO_ACCEPT` is on.

The worker normally acts on these at its next pass, but a reader that stops the service on the counts
alone can delay them until the next start.

## What a clean close leaves on disk

When the inbox's last connection closes, SQLite writes the WAL back into the database and deletes the
`-wal` and `-shm` files. There is no separate shutdown step. The state folder then holds
`inbox.sqlite` and no `inbox.sqlite-wal`, `inbox.sqlite-shm` or `inbox.sqlite-journal` (besides the
lock file and the `backup/` and `markers/` folders).

If the process ends while a connection is open, the `-wal` and `-shm` files stay. That happens when a
worker is still busy after the 20-second drain that follows SIGTERM, or when the process is killed. The
next start recovers them. A reader must then treat the database as not cleanly closed.

## The nightly copy

- **Name.** `backup/inbox-<date>.sqlite`, where `<date>` is the UTC date (`YYYY-MM-DD`) of the slot
  the copy serves, not of the moment it was written. Pattern: `inbox-(\d{4}-\d{2}-\d{2})\.sqlite`.
- **Slot.** The daily time `BACKUP_SLOT_UTC` (UTC, `HH:MM`, default `03:30`). The current slot is the
  latest moment at or before now with that time of day. A reader must use the value the deployment
  sets, not the default.
- **Today's copy.** The file for the current slot's date. The health check accepts it when it is a
  regular, non-empty file; a symbolic link does not count. Until the grace (`BACKUP_GRACE_SECONDS`,
  default 600) has passed after the slot, the previous slot's copy is accepted as well. The inbox
  calls a copy late when its modification time is later than the slot plus the grace.
- **The copy itself.** A standalone SQLite file in DELETE journal mode (no `-wal` or `-shm`), mode
  0600, modification time set to the moment it was made, `user_version` equal to the database's.
  `python -m media_inbox.backup --verify FILE` checks it: `integrity_check` is ok, `foreign_key_check`
  is empty, a `jobs` table exists and `user_version` is not 0.
- **Pruning.** After each copy it makes, the inbox keeps the seven newest dates among the files whose
  names match the pattern and deletes the others, whoever wrote them.
- **Leftovers.** Before each copy the inbox deletes every name in `backup/` that matches
  `.inbox-*.tmp*`. These are its own temporary files.

### Publishing the copy from outside

When the inbox is stopped and `backup/` has no copy for the current slot, an outside program may
publish it. The inbox then treats it as its own: the health check accepts it, the inbox does not make
another one for that slot, and pruning counts it. The program must:

- read the source as described for a stopped inbox, and only when no `-wal`, `-shm` or `-journal`
  file is beside it;
- write the copy under a temporary name in `backup/` that starts with `.external-`. The inbox never
  creates, sweeps or prunes such a name. Any name that matches `.inbox-*.tmp*` or the copy pattern may
  be deleted by the inbox while it is being written;
- make the same file the inbox makes (above) and check it the way `--verify` does;
- publish it with an atomic rename onto `backup/inbox-<date>.sqlite`, then fsync the folder, and
  remove the temporary file and its `-journal` when the copy is not published;
- throw the copy away if the source changed during the copy.

## What is not promised

- Any other table, column or query. The schema may change in any release that says so (see
  [upgrading](../upgrading.md)); only the two queries above are kept working.
- The order of rows, the number of rows per state, or how quickly a job moves between states.
- The marker files in `markers/`. They are described in [configuration](../configuration.md).
- A database path. Where the state folder lives is the deployment's choice.

## How this contract changes

The version number goes up when a release changes anything promised here: a query stops working or
changes its meaning, a state is added, removed, renamed or moves to the other class, or the copy's
name, slot rule, pruning, leftover sweep or reserved prefix changes. Such a release names the new
contract version and ships `state-read.v<n>.json` beside this file. A schema change that keeps every
promise keeps version 1 and updates `schema_version` in the JSON file. A reader should check `version` and
`schema_version` in the JSON file of the release it runs against.
