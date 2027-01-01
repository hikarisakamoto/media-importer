# Configuration of the inbox container

The inbox reads its settings from environment variables (with Compose, an `env_file`), its secrets
from files under `/run/secrets`, and its data from fixed paths inside the container.
[`examples/compose/inbox.env.example`](../examples/compose/inbox.env.example) lists every setting
with its default; the inbox's tests validate that file.

To check a configuration without starting the service, run the image (its entrypoint is
`python -m media_inbox`) with the argument `--check-config` and the same environment and mounts.
It prints `media-inbox: settings and mounts OK`, or the name of the first setting or secret file
that is missing or invalid, never its value, and then exits with status 1. `INBOX_GATEWAY` and
`INBOX_SETUP` are read only by `--serve`, so `--check-config` does not check them.

## Settings

| Name | Meaning | Default | Required when |
|---|---|---|---|
| `LIBRARY_ID` | UUID of the library. Imports wait until `/data/library/.media-library` holds exactly one `library_id=<uuid>` line with this value. | none | always |
| `PUBLIC_ORIGIN` | The origin browsers use for the inbox: `https://` and a host, optionally a port, nothing else. | none | always |
| `INBOX_GATEWAY` | IPv4 address of the reverse proxy, the only trusted peer of the HTTP listener. Not `0.0.0.0`, not multicast, no prefix length. | none | always (`--serve`) |
| `INBOX_SETUP` | `true` lets the gateway create the first account; `false` lets nobody. | `false` | never |
| `MEDIA_MIN_FREE_GIB` | Free space, in GiB, that must remain on the staging disk after every reservation and on the library disk after every placement. Used as given. | `200` | never |
| `MEDIA_DOWNLOADS_MAX_GIB` | Most space, in GiB, that staging (`incoming`, `review`, `quarantine`) may use, reservations included. Used as given. | `150` | never |
| `MAX_JOB_GIB` | Largest single download, in GiB. At most `MEDIA_DOWNLOADS_MAX_GIB`. Used as given. | `120` | never |
| `MEDIA_LIBRARY_SOFT_GIB` | Library size, in GiB, above which the marker `/state/markers/library-soft` is written while the library shares its parent's filesystem. Never blocks an import. | `350` | never |
| `MAX_QUEUE` | Most jobs that are not cancelled, imported or failed. | `100` | never |
| `SUBMISSIONS_PER_HOUR` | Most jobs one submitter (the owner account or one device) may submit in an hour. | `60` | never |
| `ALLOW_HTTP` | `true` also accepts `http://` links; `false` accepts only `https://`. | `false` | never |
| `ALLOWED_PORTS` | Comma-separated ports a submitted link or a redirect may use. | `80,443,8443` | never |
| `IMPORT_AUTO_ACCEPT` | `true` imports a validated single-video job without waiting for confirmation, under a short name read from the provider's file label where that is clear ([architecture.md](architecture.md), step 6). | `false` | never |
| `DEVICE_APPROVAL` | Whether a device may be allowed without a token (below). `off`: no. `cookie`: yes, known afterwards by a cookie. `header`: yes, known by the reverse proxy's `X-Device-Id` header first and by a cookie second. | `off` | never |
| `ARIA2_RPC_HOST` | Host name or address of the download engine's JSON-RPC endpoint (letters, digits, `.` and `-`). | `engine-rpc` | never |
| `ARIA2_RPC_PORT` | Port of that endpoint, 1 to 65535. | `6800` | never |
| `BACKUP_SLOT_UTC` | Daily time, `HH:MM` in UTC, of the database copy in `/state/backup`. | `03:30` | never |
| `BACKUP_GRACE_SECONDS` | Seconds after the slot within which the copy counts as on time, 1 to 86400. Until then the health check still accepts the previous day's copy. | `600` | never |
| `TORBOX_AUTH` | `disabled` turns the TorBox provider off. `query` turns it on, with its API transport and the relay. No other value is accepted. | `disabled` | never |
| `TORBOX_LIFETIME_SECONDS` | How long, in seconds, a TorBox download granted through the relay stays valid, 1 to 86400. | none | the provider is enabled |
| `TORBOX_SPLITS` | Connections per TorBox download, 1 to 4. The relay serves at most four streams in all. | `1` | never |
| `RELAY_BIND` | IPv4 address the relay listens on (port 6801): the inbox's address on the network it shares with the engine. Same rules as `INBOX_GATEWAY`. | none | the provider is enabled |
| `RELAY_PEER` | IPv4 address of the engine, the relay's only allowed client. Same rules as `INBOX_GATEWAY`. | none | the provider is enabled |

Numbers are plain decimal integers of at least 1. Flags are `true` or `false`, in any letter case.
Variables that are not in this table are ignored, so a key that a later version no longer reads
does not stop the service.

## Devices without a token (`DEVICE_APPROVAL`)

With `off`, a person's device needs a token the owner issued, typed once into the page or kept by the
client. With `cookie` or `header`, the page of a device the inbox does not know shows one form: a link, a
category and an optional name for the device. The item it sends is held, encrypted, outside the queue. The
inbox does nothing with it, and tells the device nothing about the queue, until the owner presses Allow or
Deny in the page's Settings. Allow queues the item and makes the device a trusted device with a device's
rights; Deny drops the item and refuses that device for a day. At most eight items wait at once, each for
24 hours, and at most twenty are stored in an hour over all callers. A trusted device not seen for 90 days
is dropped. The owner revokes one like any device.

How a trusted device is recognised afterwards:

- **`cookie`.** By a cookie in the browser that sent the item. A private window, another browser or
  cleared site data is an unknown device again.
- **`header`.** First by its device id: the value of the `X-Device-Id` request header, 16 to 128
  characters of `A-Z a-z 0-9 _ -`, which the reverse proxy sets. Every browser and app on the device is
  then known with nothing stored on it. A cookie is the second way: it keeps a browser known when the
  proxy sends no id or a new one, and the new id is then added to the device.

Use `header` only when both of these hold, or anyone who can reach the inbox can name themselves as a
trusted device:

1. The reverse proxy removes `X-Device-Id` from every request it receives and sets it itself, or leaves it
   out.
2. The value it sets identifies the device as well as you need. An id derived from a network address (for
   example a keyed digest of the hardware address behind the client's IP address on a home network)
   can be presented by any machine on that network that copies the address. Such an id is as strong as
   access to the network, and no stronger.

The inbox stores only a SHA-256 of the id. Requests that change something still need the inbox's own
`Origin`, so a page from another site that is open on a trusted device cannot act for it. The owner's
routes are never reached this way: they need the owner's password session.

## Fixed paths and ports in the container

| Path or port | What the inbox does with it |
|---|---|
| `/state` | Its own state: the database `inbox.sqlite`, the lock `.worker.lock`, the copies in `backup/` and the marker files in `markers/`. The folder must exist and be writable; the inbox creates `backup/` and `markers/`. |
| `/run/secrets` | Four non-empty files: `aria2_rpc_secret`, `inbox_secret_key` and `inbox_link_key` (each 64 hexadecimal characters) and `providers` (TOML; group write and any access for others are refused). `providers` may hold one table, `[torbox]` with `api_key`, needed when the provider is enabled. The sections `tmdb` and `auth_profiles` are accepted and ignored, whatever they hold; any other section is refused. |
| `/data/downloads` | Staging. It must hold the folders `incoming`, `review` and `quarantine`, all on one filesystem. The engine writes each job to `/downloads/<job id>` in its own container, so mount this `incoming` folder there. |
| `/data/library` | The library. It must hold the marker `.media-library` on the same mount; the inbox creates `temporary/` and the folders below it. |
| `/run/media-egress` | Read-only proof files, `inbox` and `aria2`, written by an egress filter on the host. Without a fresh proof the inbox makes no outbound request. |
| `/run/media-playback` | Optional. A read-only report of what is being played, `playing.json`, written by a program on the host ([below](#playback-reports)). Without a fresh one the inbox removes no placed file. |
| port 8080 | The HTTP listener, on all addresses. The gateway reaches every route; `127.0.0.1` gets only `/livez` and `/healthz`. |
| port 6801 | The TorBox relay, on `RELAY_BIND` only, when the provider is enabled. |

## Playback reports

The owner can remove a Watch Later file from the page, but only while the inbox knows that nobody is
watching it. The inbox never asks the media server, whose keys usually give full access. A program on the
host that may ask writes the answer to `playing.json`, in a folder mounted read-only at
`/run/media-playback`:

```json
{"version": 1, "at": 1700000000, "active": ["North Wind (2012)/North Wind (2012).mkv"]}
```

- `at` is when the media server was asked, in seconds since the epoch. The report counts for 120 seconds, so
  write it at least once a minute.
- `active` lists the files being played or paused, relative to `/data/library/temporary`. An empty list says
  that nothing is, for example because the media server is stopped.
- When the program cannot tell, it removes the file.
- The folder and the file must be owned by root and writable by nobody else, the file with mode 0644 and at
  most 64 KiB. Write it under another name and rename it into place.

A playback that starts after the report is not seen until the next one. The owner confirms each removal.

A file may also be deleted in the media server itself, if it can write to the library. The inbox notices and
lets the same source be submitted again.

## Before the first start

The inbox does not create these; make them before the first start, writable by the user the
container runs as:

- `/data/downloads/incoming`, `/data/downloads/review` and `/data/downloads/quarantine`. Without
  them no download is admitted and the `storage` health check fails.
- `/data/library/.media-library`, a regular file with the line `library_id=<uuid>` equal to
  `LIBRARY_ID`. Without it nothing is placed in the library and the `library` health check fails.
- `/state`, writable.
- The four files in `/run/secrets`.

## Upgrading from an earlier private build

- `MEDIA_MIN_FREE_GIB`, `MEDIA_DOWNLOADS_MAX_GIB` and `MAX_JOB_GIB` are now used as given. Earlier
  builds kept the free-space floor at 200 GiB or more, the staging cap at 150 GiB or less and one
  job at 120 GiB or less, whatever the settings said. Check your values before upgrading.
- With the TorBox provider enabled, `RELAY_BIND` and `RELAY_PEER` are now required. Earlier builds
  used fixed addresses; set them to the inbox's and the engine's addresses on their shared network.
- `ARIA2_RPC_HOST`, `ARIA2_RPC_PORT`, `BACKUP_SLOT_UTC` and `BACKUP_GRACE_SECONDS` are new. Their
  defaults are the values earlier builds used, so nothing changes if they are left out.
- `TORBOX_AUTH=bearer` is refused when the settings are read, so `--check-config` names it. Earlier
  builds accepted it there and refused it only at `--serve`. Use `query` or `disabled`.
- `JELLYFIN_NOTIFY` is no longer read. The inbox never notified Jellyfin, and earlier builds refused
  `true`; a leftover `JELLYFIN_NOTIFY=false` is ignored and can be deleted.
- The `auth_profiles` and `tmdb` sections of `providers` are no longer read. A file that still has them
  loads as before, and they can be deleted. Submissions no longer take an `auth_profile` field.
- Backup file names (`inbox-<date>.sqlite`), marker file names and the marker lines are unchanged.
