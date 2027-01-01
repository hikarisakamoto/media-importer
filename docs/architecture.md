# Architecture

This page describes how the two services work together: what runs, how a job moves through the queue,
how files are fetched and placed, and what is stored where. The rules that keep this design safe are in
[invariants.md](invariants.md); the HTTP routes are in [interface.md](interface.md); every setting is in
[configuration.md](configuration.md).

## The pieces

- **Inbox** (`inbox/`, Python package `media_inbox`): one process that serves the web page and the JSON
  API, keeps the queue in SQLite, decides what to fetch, tells the engine what to download, checks the
  finished files and places them in the media library folder.
- **Engine** (`engine/`): aria2 built from source with a small patch that adds two options,
  `expected-size` and `expected-etag`. The inbox controls it over JSON-RPC on a private network. The engine
  has no published port. See [contracts/engine-options.md](contracts/engine-options.md).
- **Clients**: the page served by the inbox, and the Bash client in `cli/`. Both talk to the same API.
- **Not in this repository**: the TLS gateway in front of the inbox, and the host component that writes
  the egress proofs (below). Both are needed for a working installation.

```text
  phone / browser / cli/media
            |  HTTPS
            v
  TLS gateway (one fixed IPv4 address, not included)
            |  HTTP to port 8080: the only trusted peer
            v
  +-------------------------------+   JSON-RPC, port 6800    +---------------------------+
  | inbox                         | -----------------------> | engine (patched aria2)    |
  |  listener, queue, workers     |                          |                           |
  |  relay, port 6801 (provider)  | <----------------------- |  fetches relay grants     |
  +-------------------------------+   HTTP GET, private path +---------------------------+
     |  probes and provider API                                  |  direct downloads
     v                                                           v
  internet, through the host's egress filter            internet, through the same filter

  Shared folder: the engine writes /downloads/<job id>, which the inbox sees as
  /data/downloads/incoming/<job id>. The inbox alone writes the library under /data/library.
```

## Processes and threads

The inbox runs as a single process (`python -m media_inbox --serve`). At start it takes an exclusive lock
on `/state/.worker.lock`, so a second copy on the same state folder fails instead of writing beside the
first. Inside that process:

| Thread | What it does | How often |
|---|---|---|
| Listener | Accepts connections on port 8080. Only the gateway's address and `127.0.0.1` are served; any other peer is closed before a byte is read. | always |
| Request threads | One per request: at most 8 from the gateway and 2 from `127.0.0.1` at once. One more gets `503 busy` without being read. | per request |
| Engine poll | Reads every download the engine knows (`Driver.poll`), records progress, applies pause, resume, cancel and keep, pauses transfers while a gate is closed and resumes the ones it paused that way, and notices finished or failed transfers. | every second, with a five-second minimum between engine reads unless a control is waiting |
| Processing | In order: the organiser (one finished or reviewed job per pass), the engine limits (sent again after an engine restart), the direct-link adapter, then the provider adapter. The two adapters run independently: an expected error in one does not skip the other. | every 5 seconds |
| Backup | Copies the database once per daily slot. | every 30 seconds |
| Health | Runs the six readiness checks, each in its own short-lived thread, and writes marker files. | every 30 seconds |
| Relay | Only when the provider is enabled: serves private download grants to the engine, at most four streams at once. | per request |

A worker that raises an expected error (a queue conflict, an engine RPC failure, a file system or SQLite
error) keeps its work for the next pass. Any other error stops the whole process with one line and exit
code 1. On `SIGTERM` the listener stops first and the workers get up to 20 seconds to finish.

Every database write is one short `BEGIN IMMEDIATE` transaction. Network calls (to the engine, to a link's
host, to the provider) happen between transactions, never inside one.

## The queue

A job is one row of the `jobs` table. Its identifier is a 26-character ULID. The table below is the
transition map `_NEXT` in `inbox/media_inbox/db.py`: `Queue.transition()` accepts only these moves.

| From | To (through `transition`) |
|---|---|
| `queued` | `resolving` |
| `resolving` | `waiting-space`, `pending-provider`, `pending-selection`, `review` |
| `pending-selection` | `resolving` |
| `pending-provider` | `resolving`, `pending-selection`, `waiting-space` |
| `waiting-space` | `resolving` |
| `downloading` | `link-expired`, `verifying`, `review` |
| `paused` | none |
| `link-expired` | `resolving` |
| `verifying` | `organising`, `review`, `quarantine` |
| `organising` | `imported`, `review`, `quarantine`, `waiting-library` |
| `waiting-library` | `organising` |
| `review` | `organising` |
| `quarantine` | `review` |
| `failed` | none |

`cancelled` and `imported` are end states and have no entry in the map. The other moves are made by named
methods, each of which checks the job's current state itself:

| Move | Method | When |
|---|---|---|
| `resolving`, `pending-provider` or `waiting-space` to `downloading` | `Queue.reconcile` | the engine confirmed the transfer |
| the same three to `waiting-space` | `Queue.prepare_dispatch` | the staging budget refused the reservation |
| `resolving` to `failed` | `Queue.reject_source` | a source failed with a fixed code (for example `object-missing`, `unsafe-source`) |
| `resolving` to `review` | `Queue.review_dispatch` | the dispatch of this one job met a conflict of its own (an unsafe staging folder, a transfer still in the engine); reason `dispatch-refused`, and the pass goes on with the next job |
| `resolving`, `pending-provider`, `waiting-space` or `downloading` to `queued` or `failed` | `Queue.fail_attempt` | a transient failure; back-off from one minute to one hour with jitter, the eighth failure is `failed` with `retry-exhausted` |
| `resolving` to `pending-provider` | `Queue.wait_provider` | the provider has not finished the item yet |
| `downloading` to `link-expired` | `Queue.recheck_direct` | a direct download failed in a way that needs a fresh probe |
| `organising` to `waiting-library` | `Queue.wait_library` | the library gate is closed; tried again after ten minutes |
| `downloading` to `paused` and back | `pause`, `resume` controls | a person asked, or the engine reports the transfer paused |
| `downloading` to `paused` | `Queue.hold` | the engine poll paused the transfer itself because a gate closed; the job keeps a resume of the inbox's own pending and the code `paused-by-inbox` (below) |
| `failed` to `queued` | `retry` control | a person asked |
| `downloading`, `paused`, `link-expired` or `failed` to `review` | `keep` control | cancel while keeping the partial file |
| any state of the map except `organising` to `cancelled` | `cancel` control | a person asked; refused while the job is `verifying`, is held for the owner's check (a review or quarantine with a snapshot), or has a library plan (`waiting-library`) |
| `pending-selection` to `resolving` | `torbox.TorBox.select` | the owner chose a file of a provider item |
| `verifying`, `review`, `quarantine` to `review` or `quarantine` | `organise.Organiser` | after the inventory and validation of a finished download |
| `review` to `organising`, or back to `review` | `imports.Imports.confirm` | the owner confirmed the plan, or it collides with an existing file |
| `organising` to `imported`, `review` or `waiting-library` | `imports.Imports.run` | placement finished, met another version (`alternate-version`), or could not proceed and waits ten minutes (`placement-held`); the sixth try since the owner's confirmation that ends in a conflict with nothing placed drops the plan and returns to review (`placement-failed`), while a storage fault keeps retrying |
| `review` or `quarantine` to `cancelled` | `organise.Organiser.held` | the owner discarded the last held file |

A control (pause, resume, retry, cancel, keep) is first stored in the job's `control` column and then
carried out by the engine poll, which proves the engine state before the job moves. Every move is also
written to the `events` table (job, time, from, to), and the API shows the last 100 events of a job.

When the egress proof lapses or the staging storage stops being healthy, the engine poll pauses every
active transfer. When the engine then shows a transfer paused, and its lengths are still the reserved
ones, the poll records the job with `Queue.hold`: it is `paused`, its `control` is `resume` and its
`last_error_code` is `paused-by-inbox`. That resume is carried out like a person's, by the same code,
once the egress gate and the storage are open and the engine is ready for new work (it proves the
reservation guard and holds no transfer that no job owns, as `Driver.gate` asks). It removes the paused
transfer, and the job moves to `downloading`, then `link-expired`, and is resolved and sent again. A
person's control on such a job replaces the inbox's resume: Pause keeps the job paused as theirs;
Resume, Cancel and keep then work as on any paused job. A job paused any other way, including every job
already `paused` in an existing database, is resumed only by a person. The code goes when the job
leaves `paused`.

## The import pipeline

0. **A device the inbox does not know** (only where `DEVICE_APPROVAL` is not `off`) sends one link with
   no sign-in. Only the link's text is checked. The item is held, encrypted, outside the queue: no name
   is resolved, the provider is not asked, the queue is not compared, and the device is told nothing
   but that it waits. When the owner allows it, the item goes through step 1 as that device's
   submission, and the device is trusted from then on; a held item never becomes two jobs, because the
   item is dropped in the transaction that trusts the device, after the job exists, and a repeat meets
   the job as a duplicate.
1. **Submit.** A signed-in person sends a link, or a provider reference (an item number and optionally a
   file number). Direct links are parsed, checked against the scheme and port policy, and their host's
   addresses are vetted before the job is created (this lookup also waits for the egress proof). The
   canonical link is stored only encrypted (below). The same source is refused while an earlier job for
   it exists, unless that job was cancelled, or was imported and then forgotten by the owner
   (`POST /api/v1/jobs/<id>/forget`, which sets the job's `cleared` mark and touches no file) or had its
   files removed, through the inbox or by other means. Before it refuses a duplicate, the inbox checks for
   placed files that are gone and records them as removed; it does so only while the library's marker is in
   place, so an unmounted library makes nothing look deleted. When the source comes back, the forgotten job's placed file counts as
   a copy already in the library only while it is still at its path (step 7).
2. **Resolve.** The processing worker probes the source (two fetch paths, below) and learns the exact
   size, and a strong ETag when the server gives one.
3. **Reserve and dispatch.** Inside one transaction the staging budget admits the size and the job
   stores a dispatch intent (a random key that is also the engine's transfer id). Then the engine gets one
   `addUri` with the URL, the folder `/downloads/<job id>`, the file name `media.<extension>`,
   `expected-size` and, when known, `expected-etag`. The download is added paused and started only after
   the engine shows those values for it. None of this happens unless the engine has proven that it
   enforces them ([contracts/engine-options.md](contracts/engine-options.md)); until then jobs wait.
4. **Download.** The engine writes into the job's folder. The poll records progress. A finished transfer
   moves to `verifying` only if the engine's lengths, the file's size and the absence of the `.aria2`
   control file all agree.
5. **Inventory and validate.** The organiser walks the job folder by descriptor without following links.
   Executables, links, special files and spoofed names send the job to `quarantine`; archives, unknown
   files, no video and similar send it to `review`. Each video is hashed and checked with `ffprobe`, reading
   only from an open file descriptor. The last picture must come within three seconds of the end of the video
   track, by the track's own length where the file states one of at least nine tenths of the whole: sound and
   subtitles often run on after it. Names are proposed with the `guessit` parser for the owner to confirm.
6. **Review.** The job waits in `review` with a snapshot of the files' identities and digests. The owner
   confirms the proposed names or gives a title (and year, or season and episode). A video held by the video
   check can be checked again by anyone who may add downloads, and the owner may add one whose length, start
   or end is in doubt all the same. With
   `IMPORT_AUTO_ACCEPT=true`, one validated video that was not submitted as a series is accepted without the
   form. Its name comes from the provider's file label, brought into the title alphabet (other brackets
   become parentheses, a colon ` -`, other symbols and control characters spaces) and cut to 120 characters
   at a word boundary. A label that reads clearly gives the short name: `Show/Season 01/Show S01E02`, or
   `Title (Year)/Title (Year)`. The title is then all the text before the only `SxxEyy` or the only year, and
   `guessit` must read the same numbers. A label in doubt (two years, no year, several episodes, an edition,
   a part, a trailer, an episode submitted as a movie) stays the title as it is. When nothing usable is left,
   and for direct links, the title is `Watch Later` and the last eight characters of the job's id.
7. **Place.** The confirmed plan is written to the `files` table first. Each file is then published under
   `/data/library/temporary/` by an exclusive hard link, or by a verified copy when the library is on
   another file system. An existing file is never replaced. The job ends `imported`. Before the plan is
   written, it is compared with the files other jobs placed and the inbox did not remove: the same content
   sends the job back to review as `duplicate`, the same name as `alternate-version`. A placed file of a
   forgotten job is left out of that comparison when nothing, or another file, is at its path; when the
   new job is then placed at that same path, the forgotten job's record of it is marked removed.

## The two fetch paths

**Direct links.** The inbox sends `HEAD` and then a one-byte ranged `GET` itself. Every hop, including each
redirect (at most five), is parsed and vetted again, and the connection dials only the vetted addresses,
with the original name kept for TLS. A redirect from HTTPS to HTTP is refused. Only the final URL goes to
the engine, which fetches it with its own DNS lookup. The host's egress filter and the engine's
reservation cover that gap: with `expected-size` set, the patched engine follows no redirect and aborts on
a length or ETag other than the one probed.

**The provider, through the relay.** Enabled with `TORBOX_AUTH=query`. The inbox reads the item through
the provider's API (a fixed host and four fixed paths: three reads with numeric item and file numbers, and
the one write described under "A pasted add-on link" below), asks for a download
link for one file, and probes it like a direct link (redirects are refused here). The provider's signed link never
reaches the engine. Instead the inbox issues a grant: a random path on its relay, which listens on
`RELAY_BIND`, port 6801, and answers only `RELAY_PEER`, the engine's address. The engine downloads
`http://<RELAY_BIND>:6801/<random path>`; the relay fetches the provider's link over a pinned
connection, checks the status, length and validator of every reply, and stops streaming when the grant
expires or the egress proof lapses. At most four relay streams run at once.

The probe must find a validator for the file, or nothing is fetched:

- **A strong ETag.** The relay asks with `If-Match`, requires that ETag on every reply and passes it on, and
  the engine checks it as `expected-etag`.
- **A `Last-Modified` date**, when the file server sends no ETag: one well-formed date that `HEAD` and
  `GET` agree on. The relay requires exactly that date on every reply. The engine is given a tag the inbox
  makes from the length and the date (`"lm-<40 hex digits>"`), which the relay sends as the `ETag` of its
  own replies, so the engine's check stays in force and the engine options do not change.

A reply of the file server must carry the object's own bytes: one with a `Transfer-Encoding` or a
`Content-Encoding` is refused, by the probe and by the relay. The one exception is a single
`Content-Encoding: identity`, which names no coding and which one of the provider's file hosts sends. The
engine never sees it, because the relay writes its own reply headers. A direct link gets no such exception:
the engine fetches it itself and refuses the field whatever it says.

A date says when an object last changed, not what it holds. So before a dated download starts, the inbox
reads the first and the last 64 KiB of the object and compares them with the OpenSubtitles hash the
provider lists for that file (the length plus two 64-bit sums over those windows). If they differ the job
goes to `review`, the log says `media-inbox: job <id> needs review (provider content differs)` and
nothing is downloaded. The comparison is skipped when the provider lists no well-formed hash or the file
is shorter than 128 KiB, and it says nothing about the bytes between the two windows.

When a reply on this path is refused, the job shows only `invalid-response`. The log names the step, never
a value: `media-inbox: job <id> provider reply refused (<step>)`, where the step is `item` (the item's
description), `link` (the download link), `probe` (the file server's replies), `validator` (no ETag and no
usable date, or no range support), `content` (a window could not be read as asked) or `grant` (the relay
refused the link).

**A pasted add-on link.** With the provider enabled, a stream add-on's playback link (a link the direct
path refuses as `addon`) is read down to the provider item it plays, at submission, by `addon.py` and
`torbox.TorBox.locate`:

1. The torrent's info hash is the one path segment of 40 hex digits in the link. A link that holds none,
   and is an https link with a `playback` path segment, is sent one `GET`: the destination is parsed and
   vetted like any other, the connection dials only the vetted addresses, and the answer must be a redirect.
   Its `Location` is read the same way and **never requested**: that address belongs to the add-on that
   plays the stream, and a request to it is a request to play.
2. The hash is looked up among the 50 newest items of the account (the listing `torbox/matches` uses,
   kept for 30 seconds). A torrent that is not there is added with `POST /v1/api/torrents/createtorrent`,
   a form of exactly two fields: the magnet of that hash and `add_only_if_cached=true`. The provider adds
   it only if it already holds the torrent; otherwise the submission is refused as `not-cached`.
3. The file is, in this order: the one video whose name's SHA-256 equals the name the link carries; the
   one video whose name holds the link's season and episode; the item's only video. With none of these
   the job is queued for the item alone and waits in `pending-selection` for the owner.

The job that results is an ordinary provider job: it stores the item and file numbers. The link, the
redirect and the hash are held in memory for the length of the request and are not stored or logged. All
callers together get `SUBMISSIONS_PER_HOUR` such requests an hour (to a link's host, or to add a torrent);
a torrent that is already listed costs none. The clients can do step 1 themselves and send only the hash
and what the link says about the file (`cli/media`, `mimport`); `tests/vectors/torrent_link_vectors.json`
holds the cases both readers must decide alike.

Both paths wait for the **egress proof**. The host's egress filter writes one file per fetcher,
`/run/media-egress/inbox` and `/run/media-egress/aria2`, each holding
`<ten-digit epoch> <network namespace inode> <start ticks>`. A proof counts while it is at most 30 seconds
old and names the reader's own network namespace and container start. The inbox also checks that a
connection to its own listener on `127.0.0.1` succeeds and one to `127.0.0.2` is dropped. Without a valid
proof the inbox makes no outbound request, and the engine waits up to 60 seconds for its own proof and
then exits without starting aria2. The component that writes these
proofs is not part of this repository yet.

## What is stored where

| Path (inside the inbox container) | What | Notes |
|---|---|---|
| `/state/inbox.sqlite` | The queue: jobs, events, files, device tokens, sessions, settings | SQLite in WAL mode, `PRAGMA user_version` 7 |
| `/state/backup/inbox-<date>.sqlite` | One verified copy per daily slot (`BACKUP_SLOT_UTC`), seven kept | written by temporary name and rename |
| `/state/markers/` | `inbox-<check>` while a health check fails, `inbox-backup`, `library-soft` | one line each, for a host monitor |
| `/state/.worker.lock` | The single-process lock | |
| `/data/downloads/incoming/<job id>/` | The engine's output (the engine's `/downloads/<job id>`) | |
| `/data/downloads/review/<job id>/`, `/data/downloads/quarantine/<job id>/` | Finished downloads held for the owner | moved with `renameat2` and no replacement |
| `/data/library/.media-library` | Marker with one `library_id=<uuid>` line equal to `LIBRARY_ID` | no placement without it |
| `/data/library/temporary/` | Placed files | the only library folder the inbox writes |
| `/data/library/.importing/` | Copies in progress when the library is on another file system | |
| `/run/secrets/` | `aria2_rpc_secret`, `providers`, `inbox_secret_key`, `inbox_link_key` | Compose secrets, read-only |
| `/run/media-egress/` | The egress proofs | root-owned, mounted read-only |
| `/run/media-playback/` | Optional: the report of what is being played | root-owned, mounted read-only |

What the database holds, and what it does not:

- A direct link is stored only as AES-GCM ciphertext under the link key, bound to the job id and the
  link's SHA-256. The ciphertext is deleted when the job is cancelled or imported. Duplicate detection uses
  the SHA-256 alone.
- A provider job stores only numeric item and file numbers, and, when `IMPORT_AUTO_ACCEPT=true`, the
  provider's file label (without its extension) as the job's title in place of a typed one.
- The job list and detail show the owner, and nobody else, a title read from the stored names (the
  library path of the job's files, else its typed title or provider label) and brought into the title
  alphabet ([invariants.md](invariants.md), rule 4). The title itself is not stored.
- Device tokens and session values are stored as SHA-256 digests. The owner password is stored as a salt
  and a PBKDF2-SHA256 verifier (600,000 iterations).
- Where devices may be allowed without a token (`DEVICE_APPROVAL`), their state is rows of `settings`
  whose keys start with `approval.`: a held first item with its link, category and title encrypted under
  the link key; for a trusted device its label, its kind, and SHA-256 digests of the device id and of the
  request cookie it is known by. A trusted device is also an entry of `tokens` whose token nobody holds.
  The schema is unchanged, and an earlier release ignores these rows.
- Errors are fixed codes such as `object-missing` or `retry-exhausted`. No URL, provider reply text or
  exception text is stored or logged.
- Some columns are never written or read: `jobs.kind`, `jobs.last_error_text`, `jobs.target_path`,
  `files.parsed`, `files.tmdb` and `events.detail`. `jobs.auth_profile` may hold a name in an older
  database and is no longer read. The tables `provider_creates` and `provider_consent` are unused: an
  item the inbox adds at the provider is recorded nowhere but in the job that asked for it. All of these
  stay, so that the schema does not change.

Kept in memory only, and lost on restart by design: relay grants, the short-lived confirmation tokens for
removing files, and the key that signs those tokens.
