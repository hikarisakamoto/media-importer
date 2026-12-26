# Upgrading and rolling back

The inbox keeps its queue in `/state/inbox.sqlite`. The schema has a number, `PRAGMA user_version`;
this release uses 7. The image and the database have to agree on that number, so an upgrade or a
rollback is safe only when you know both.

## The rule

- Every release states the schema number before and after the upgrade. A release that leaves the
  number unchanged says so too.
- Migrations only go up. When the inbox opens a database with a lower number, it upgrades it in one
  transaction, step by step, to its own number. It never lowers the number.
- An inbox that finds a higher number than its own leaves the schema and the number as they are: it
  refuses to start and exits with status 1. It prints one line naming both numbers, such as
  `media-inbox: database schema version 8 is not supported: this release opens versions 0 to 7`.
- So an image may be rolled back only to one with the same schema number. To go back past a schema
  change, restore a copy made before the upgrade (below) and start the older image on it. Jobs
  submitted after that copy was made are lost.

Stored formats are part of the schema: the owner password's hash, the token and session digests, the
encrypted direct links, and the names of the copy and marker files. A release that changes one of them
raises the schema number.

Programs outside the inbox that read the database follow their own, separately numbered agreement:
[the state read contract](contracts/state-read.md).

## Before an upgrade: check a copy

The inbox makes a verified copy every day at its backup slot, in `/state/backup/inbox-<date>.sqlite`.
Check the newest one before you upgrade:

```sh
docker compose exec inbox python -m media_inbox.backup --verify /state/backup/inbox-2027-01-15.sqlite
```

It opens the file read-only and prints the schema number when the copy is sound:

```text
backup: ok (schema version 7)
```

It exits 1 and prints a reason code instead when the copy fails a check: `backup: integrity` when the
integrity or foreign key check fails or the `jobs` table is missing, `backup: version` when the schema
number is 0.

To restore a copy, stop the inbox, move `inbox.sqlite` and any `inbox.sqlite-wal` and
`inbox.sqlite-shm` beside it out of the way, copy the backup file to `/state/inbox.sqlite`, and start
the inbox.

## From an earlier private build

The first public release opens a version-7 database from an earlier private build as it is: no
migration runs and nothing in the database changes. A test rebuilds such a database, written by that
earlier build with synthetic data, and checks that this release reads every job, decrypts the stored
links with the same key, and accepts the stored password, device tokens and sessions
(`inbox/tests/test_schema_v7.py`).

The configuration does need a look: some settings are new or now used as given. See
[Upgrading from an earlier private build](configuration.md#upgrading-from-an-earlier-private-build).

## Downloads the inbox paused itself

When a gate closes, the inbox pauses active downloads and later resumes them by itself (see
[architecture](architecture.md#the-queue)). It tells its own pauses apart by the code `paused-by-inbox`
together with a pending `resume` in `jobs.control`; nothing in the schema changes. A job that is already
`paused` when you upgrade has neither, so the inbox treats it as a pause a person asked for and leaves
it paused: press Resume for it as before.

Rolling back to `0.1.0-rc.1` keeps working on the same database. That release reads a job the inbox
paused itself as a paused job whose Resume is pending: it resumes it once the egress gate and the storage
are open, and answers Cancel and keep with `409` until the resume has run. Its page shows the code as it
is, and the code stays on the job after the resume; this release removes it at the job's next move.

## Devices allowed without a token

Release 0.2.0 leaves the schema at 7. What `DEVICE_APPROVAL` stores (held first items, the devices the
owner allowed and how each is recognised) are rows of `settings` whose keys start with `approval.`, and
an allowed device is an entry of `tokens` like any device.

Rolling back to 0.1.x keeps working on the same database. That release does not read the `approval.`
rows or the `DEVICE_APPROVAL` setting, so a device allowed without a token is unknown to it and gets
the sign-in form; such a device is still in the owner's device list and can be revoked there, and a
device revoked there stays revoked. When the newer image runs again, the other devices are known again
and an item that was held is still held, unless its 24 hours have passed.

Release 0.3.0 leaves the schema at 7 and adds no setting. To let the owner remove files from the page, mount
a playback report ([configuration.md](configuration.md#playback-reports)); without it nothing else changes. The
first time the owner opens the Watch Later list, files that were deleted from the library earlier are recorded
as removed. After a rollback those records stay, as if the inbox had removed the files itself.
