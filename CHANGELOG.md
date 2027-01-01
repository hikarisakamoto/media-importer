# Changelog

All notable changes to this project are listed here.

## 0.5.0 (2027-01-01)

### Changed

- With `IMPORT_AUTO_ACCEPT=true`, a provider file whose label reads clearly is placed under a short name:
  `Show/Season 01/Show S01E02` for an episode, `Title (Year)/Title (Year)` for a film, instead of the whole
  release name. A label in doubt (two years, no year, several episodes, an edition, a part, a trailer) keeps
  the long name, as before. Files already in the library keep their names.
- A second version of the same film or episode therefore meets an occupied name more often. It waits in review
  as `alternate-version`, where the owner can give it another title or delete it; nothing is replaced.

### Upgrading

- No schema change and no new setting. An earlier release reads the stored decisions, so the image can be
  rolled back.

## 0.4.0 (2026-12-31)

### Fixed

- A whole film is no longer held as damaged (`tail`) because its sound or subtitles run on for more than three
  seconds after the last picture. The end of the video is now measured against the video track's own length
  where the file states one, not against the longest track. A file that is cut short is held as before.
- A title no longer has to be given twice for a video that the video check had held: the snapshot of such a
  review now covers its files.

### Added

- **Check again** on a video the video check holds, for the owner and for every device:
  `POST /api/v1/jobs/<id>/recheck`. A file that passes goes on as a new download would. Files held by an earlier
  release can be checked again after the upgrade.
- **Add anyway** for the owner, when the length, the start or the end of a video is in doubt: `fix` takes
  `"anyway":"<review_reason>"` beside the title. It waives that one reason and no other check.
- Every held job says what the person looking at it can do, and has the button for it. On a device, where the
  page only said that the owner must act, it now offers **Sign in as owner**. The title form starts with the
  name the inbox would use.

### Upgrading

- No schema change and no new setting. The engine and the client are unchanged. An earlier release treats a
  pending second look as a plain scan, so the image can be rolled back.

## 0.3.1 (2026-12-29)

### Fixed

- A job that is already accepted no longer looks as if it waits for the owner. Between the decision (the
  owner's, or the inbox's own with `IMPORT_AUTO_ACCEPT`) and the move to the library the inbox reads the
  whole file again, minutes for a large one. Meanwhile the page said "Needs a check" and "The owner must
  confirm the suggested names", and offered Inspect, which the server refuses then. It now says "Accepted,
  checking the file" (or "Scanning again" for a quarantine the owner released) and offers no Inspect.

### Added

- Jobs have a field `decided` in `GET /api/v1/jobs` and `GET /api/v1/jobs/<id>`: `true` in that time, else
  `false`. An addition to version 1 of the interface; it tells that a decision exists, not what it is.

### Upgrading

- No schema change and no new setting. The engine and the client are unchanged.

## 0.3.0 (2026-12-26)

### Added

- The owner can remove Watch Later files from the page. A removal needs a fresh report of what is being
  played, which a program on the host writes to `/run/media-playback/playing.json`
  ([docs/configuration.md](docs/configuration.md#playback-reports)). Without the report every removal is
  refused, as before.
- Files deleted by other means, for example in the media server, are noticed: they leave the Watch Later
  list and their source can be submitted again without `forget`. The inbox looks when the owner opens the
  list, when a submission is refused as a duplicate and before an import, never on a timer.

### Changed

- Removing a file also removes the folders it leaves empty.

### Upgrading

- No schema change and no new setting. The mount is optional.

## 0.2.0 (2026-12-26)

### Added

- Devices can be allowed without a token (`DEVICE_APPROVAL`, default `off`). A device the inbox does
  not know sends one link from the page with no sign-in. The link is held encrypted, outside the queue,
  and nothing is done with it until the owner presses Allow or Deny in Settings. Allow queues it and
  trusts the device; Deny drops it and refuses the device for a day. With `DEVICE_APPROVAL=header` a
  trusted device is recognised by the reverse proxy's `X-Device-Id` request header first, so every
  browser on it is known with nothing stored on it, and by a cookie second; with `cookie`, by the
  cookie alone. A trusted device has a device's rights and never the owner's.
  [docs/configuration.md](docs/configuration.md#devices-without-a-token-device_approval) says when
  `header` is safe to use.
- Routes, all additions to version 1 of the interface: `POST /api/v1/requests`, `GET /api/v1/request`,
  `GET /api/v1/requests`, `POST /api/v1/requests/<id>/allow` and `/deny`. `GET /api/v1/session` may say
  `"approved":true`, the device list gains `approved`, `label` and `family` for such devices, and the
  owner's status reply gains `requests`.

### Changed

- A device's `last_used_at` is now also updated when it uses a session, not only its token.

### Upgrading

- No schema change: the database stays at version 7. Held items and trusted devices are rows of
  `settings` whose keys start with `approval.`, and a trusted device is an entry of `tokens` like any
  device. An earlier release ignores those rows, so the image can be rolled back; devices allowed
  without a token are then unknown until the newer image runs again.

## 0.1.1 (2026-12-25)

### Fixed

- Provider downloads work when the provider's file server sends `Content-Encoding: identity`. Every such
  job failed with `invalid-response` and the log line `provider reply refused (probe)`, because any
  `Content-Encoding` header was refused. `identity` names no coding, so a single one is now accepted on
  the provider path: by the probe, by the read of the two 64 KiB windows and by the relay. Any other
  coding, and the field sent twice, is refused as before. The engine still sees no `Content-Encoding`,
  since the relay writes its own reply headers, so the engine options and their contract are unchanged.
  Direct links are unchanged too: the engine fetches them itself and refuses the field.

## 0.1.0 (2026-12-25)

First public import of the inbox, the engine and the command-line client, which so far ran privately.
Five release candidates came before it (`v0.1.0-rc.1` to `v0.1.0-rc.5`); the changes below are measured
against the private build.

### Changed

- The Python package is named `media_inbox` (run it with `python -m media_inbox`).
- The disk limits `MEDIA_MIN_FREE_GIB`, `MEDIA_DOWNLOADS_MAX_GIB`, `MAX_JOB_GIB` and
  `MEDIA_LIBRARY_SOFT_GIB` are honoured as given. Before, the free-space floor was never below 200 GiB,
  the staging cap never above 150 GiB and a single job never above 120 GiB, whatever the settings said.
- The relay's listening address and its one allowed client are settings: `RELAY_BIND` and `RELAY_PEER`,
  both IPv4 addresses, required when the provider is enabled. The relay port stays 6801.
- The engine's RPC address is configurable: `ARIA2_RPC_HOST` (default `engine-rpc`) and `ARIA2_RPC_PORT`
  (default `6800`).
- The daily database copy's slot and the grace period the health check allows for it are settings:
  `BACKUP_SLOT_UTC` (default `03:30`) and `BACKUP_GRACE_SECONDS` (default `600`).
- The command-line client has no default inbox URL: set `MEDIA_INBOX_URL`. `MEDIA_INBOX_STREAM_JS` tells it
  where to find `stream.js`.
- `inbox/Dockerfile` has a default, digest-pinned `PYTHON_IMAGE`, so `docker build inbox/` works with no
  arguments. That build runs the unit tests in the `test` stage, which alone sets
  `MEDIA_INBOX_IMAGE_TESTS=1`. The image carries OCI labels; `version`, `revision`, `source` and
  `licenses` come from build arguments.
- The inbox sends a download only to an engine that lists `expected-size` in `aria2.getGlobalOption`: a stock
  aria2 accepts the reservation options over RPC without a word and ignores them. With the wrong engine image
  nothing is fetched, every job stays pending, the health check `aria2` fails (`/healthz` answers `503`, the
  marker `inbox-aria2` appears) and the log says `media-inbox: dispatch held (engine-unguarded)` once an hour.
  The engine image's `aria2-health` asks the same and fails on such an engine.
- Each download is added to the engine paused and started only once `aria2.getOption` shows the size and
  ETag that were sent. A download without them is removed unstarted and counts as a failed attempt
  (`media-inbox: dispatch failed (download-unguarded)`).
- The RPC client tells an error answer from aria2 (`RpcRefused`) from no answer, keeping neither its code
  nor its message. It accepts aria2's error replies with status 400, 404 and 500.
- A refused submission says why. `POST /api/v1/jobs` still answers `422` with `"error":"unsupported"`,
  and `reason` now names a fixed code such as `dns`, `address`, `addon` or `unsupported-source` instead
  of always `invalid-input`; a provider item sent while the provider is disabled is `provider-disabled`.
  The codes and one sentence each are in `docs/interface.md` under "Refusal reasons", and the
  command-line client prints that sentence.
- Only refused sign-ins count towards the limit of ten in five minutes (`POST /api/v1/login` and
  `/setup`). Successful ones no longer do, so a household signing in normally cannot lock everyone out.
  The limit is still shared by all callers. The `login_attempts` table keeps its shape.
- A database with a schema number this release cannot open, such as one written by a newer release,
  stops `--serve` with one line that names both numbers, `media-inbox: database schema version 8 is not
  supported: this release opens versions 0 to 7`, instead of `media-inbox: service unavailable`. The
  exit status stays 1 and the database is left as it was.

### Removed

- `TORBOX_AUTH=bearer`. No transport existed for it, so the service refused to start with it. It is now
  refused when the settings are read, and `--check-config` names it. Use `query` or `disabled`.
- `JELLYFIN_NOTIFY`. Only `false` let the service start, and nothing read it. The key is now ignored like
  any other variable the inbox does not read, so an env file that still sets it keeps working; delete
  the line when convenient.
- The provider's web downloads: the "TorBox web download" choice on the page and `"kind":"webdl"` in a
  submission. The provider transport fetches torrent items only, so every such job failed. A submission
  that asks for one is now refused with `422`. Web-download jobs already in a database stay listed and can
  be cancelled; a retry fails them again without asking the provider.
- Credential profiles. The service never loaded any, so they could only be refused. The client's
  `-a`/`--auth-profile` option is gone, and a submission that carries an `auth_profile` field, even an
  empty one, is refused with `422` like any other unexpected field. The `auth_profiles` and `tmdb`
  sections of the providers file are ignored whatever they hold, so an existing file keeps loading;
  delete them when convenient. The database column `jobs.auth_profile` stays and is no longer written
  or read by the worker.
- The routes `POST /api/v1/torbox/lookup` and `POST /api/v1/torbox/create`. They always answered `503`:
  the service never creates or looks up items at the provider. They now answer `400` like any other
  unknown provider route. The tables `provider_creates` and `provider_consent` stay in the schema, unused.

### Added

- A stream add-on's playback link can be pasted as it is, with or without a file name in it. With the
  provider enabled, `POST /api/v1/jobs` reads which torrent such a link plays (from the link, or from the
  address its host redirects to: one request, never followed), finds the torrent among the newest 50 items
  of the provider account or adds it there **only if the provider already holds it**, and queues the
  provider item. The file is the one the link names, else the one with its season and episode, else the
  item's only video; otherwise the owner picks it (`pending-selection`). The link is never stored or
  logged. Before, such a link was always refused as `addon`, and the clients could match only links that
  carry a file name. New refusal reasons: `link-unreadable`, `link-unreachable` and `not-cached`.
  Details in `docs/architecture.md` under "A pasted add-on link".
- `POST /api/v1/jobs` accepts `{"source":{"type":"torbox","hash":…}}`, with optional `name` (a digest) and
  `season` with `episode`, for a client that read the link itself.
- `mimport` reads the torrent on the person's own machine and sends the inbox only its hash and what the
  link says about the file: it asks the link's host once with `curl` (no token, nothing followed) when the
  link holds no hash. `stream.js` has the reader, `streamTorrent`, and `streamPlayback`;
  `tests/vectors/torrent_link_vectors.json` holds the cases it shares with the inbox's reader.
- The inbox page sends a pasted playback link to the inbox when it cannot match it by file name on the
  device.
- The provider transport has one write beside its three reads: the form that adds a torrent by its info
  hash with `add_only_if_cached=true`. No other form or field can be posted.

- Documentation: architecture, invariants, HTTP interface, configuration, share targets and contracts in
  `docs/`, and a Compose example in `examples/compose/`.
- Continuous integration for public copies of the repository: unit and client tests, both image builds
  and a check of the tracked files. Its steps run with `pipefail`, so a failing test fails its step.
- The state read contract, version 1 (`docs/contracts/state-read.md` and `state-read.v1.json`), for
  programs that read the inbox's database or publish its nightly copy while it is stopped. It reserves the
  temporary-name prefix `.external-` for such writers. `inbox/tests/test_state_contract.py` checks it
  against the code.
- `docs/upgrading.md`, and a test that this code opens a schema-7 database written by the earlier build
  without changing it (`inbox/tests/test_schema_v7.py`, from an SQL dump of synthetic data).
- A release workflow: a pushed tag `vX.Y.Z` (or `vX.Y.Z-rc.N`, a pre-release) builds both images for
  linux/amd64, pushes them to the GitHub container registry under the exact version with a build
  provenance attestation and a bill of materials each, and creates a release with the image digests, the
  client archive, the engine's corresponding source, the contracts and the database schema. See
  `docs/releasing.md`. Its first run made the release candidate `v0.1.0-rc.1`.
- Weekly Dependabot updates for the workflows' GitHub Actions.
- The owner can forget an imported job (`POST /api/v1/jobs/<id>/forget`, and Forget on the page's
  imported cards) after removing its file from the library by other means. The same link can then be
  added again; before, it was refused as already queued for ever. Nothing on disk changes and the job
  stays imported. Jobs in the list and detail carry `"forgotten"`. A forgotten job's file counts as a
  copy in the library only while it is still at the path where it was placed.
- Queue cards show the owner a title, so downloads can be told apart: the job's library name, else the
  title given at submission or the provider's file label. The job list and detail carry `"title"` for
  the owner's own session only, normalised to the title alphabet and cut to 120 characters; devices
  never get the field. Invariant 4 in `docs/invariants.md` states the exception.
- The queue on the page shows the download disk's space, for the owner and for devices: "Download disk:
  75.5 GiB available of 1863 GiB", always in GiB, or "space unavailable" when it cannot be read.
  `GET /api/v1/status` carries `"storage":{"available_bytes":<n>,"total_bytes":<n>}`, or `null`: the
  downloads filesystem's own figures (space an unprivileged process may still use, and its size), not the
  staging cap or the free-space floor. Only the downloads root is read, never the library, and the reply
  carries no path.

### Fixed

- `media add` refuses a stream link with a sentence that names `mimport`, which queues such a link since
  the last candidate. It named only `media add --stream -`, which checks a link locally and sends nothing.
- Provider downloads work again when the provider's file server sends no ETag. Every such job failed with
  `invalid-response`, because a strong ETag was the only validator the inbox accepted. One well-formed
  `Last-Modified` date that `HEAD` and `GET` agree on now stands in for it: the relay requires that date
  on every upstream reply and gives the engine a tag made from the length and the date, so the engine
  options and their contract are unchanged. Before such a download starts, the inbox compares the first
  and last 64 KiB of the object with the OpenSubtitles hash the provider lists for the file, when it lists
  one; a difference sends the job to `review` and nothing is downloaded. Direct links are unchanged: a
  date is no validator for them. Details in `docs/architecture.md` under "The two fetch paths".
- A provider reply refused as `invalid-response` is named in the log by its step, never by a value:
  `media-inbox: job <id> provider reply refused (<step>)`, with `item`, `link`, `probe`, `validator`,
  `content` or `grant`. Before, nothing told which of them had failed.
- One provider item is read with `/v1/api/torrents/myitem?id=<n>`. The provider deprecated the `id`
  parameter of `/v1/api/torrents/mylist`, which the transport now accepts with `limit=50` only.
- The page shows sizes in bytes, KiB, MiB, GiB or TiB by magnitude ("40.0 GiB", not "40960.0 MiB"), and a
  dash when a size is unknown.
- The page names job states and reasons in plain words ("Waiting for the library", "Eight attempts failed.
  Retry later, or check the link.") instead of the raw codes, and keeps each code in small text a person
  can quote. A refusal the server names in its reply ("reason", else "error") gets its own sentence, with
  the code after it. `inbox/tests/test_page.py` fails when the server gains a state or code the page has
  no words for.
- The page offers Cancel in every state where the server accepts it: also `resolving`, `link-expired`, and
  a `review` that was set aside before its files were checked (no reason). Such a review no longer offers
  Inspect, which the server always refused for it. `inbox/tests/test_page.py` compares the page's
  controls with what the server accepts in each state.
- "Review Watch Later" says once, in plain words, that files cannot be removed while the inbox cannot tell
  whether someone is watching them, instead of a removal notice under every file. "First setup" leaves the
  sign-in choices for the rest of the visit once an owner exists: after a setup, after the server refuses
  one (with a sentence saying why), or after any sign-in.
- The page names failing health checks in plain words, each with its code ("network filter (egress)").
- A download's progress bar has an accessible name ("Downloaded"); screen readers announced it without one.
- Tests tying `rpc.BOUND` to the engine's `max-download-result`, and the four relay streams to the engine's
  `max-connection-per-server` and `split` (`inbox/tests/test_engine_contract.py`).
- A pair test on real images (`tests/integration/pair_test.sh`, its own CI job): the inbox's client, driver
  and health check against the engine image and a stock aria2, with a local source, on a Docker network
  with no route out.
- Each aria2 source file the engine's patch changes now carries a one-line notice saying so, with the year.
- An `addUri` the engine answers with an error counts as a failed attempt; the job ends `failed` with
  `retry-exhausted` after the usual eight attempts (`media-inbox: dispatch failed (engine-refused)`) instead
  of being tried again every pass without counting.
- A control (pause, resume, keep, cancel, retry) that was stored is no longer answered with an error when the
  engine poll that follows it fails; the next poll applies it.
- A transfer in the engine that no job owns now always holds new downloads, fails the health check `aria2`
  and is logged when the count changes (`media-inbox: unowned transfers=<n> (engine-orphans)`). Before, it
  stopped dispatch only when the processing pass happened to run the poll itself, and showed nowhere.
- A refusal raised inside a job route with a status the route wrapper had no word for would have closed
  the connection without a reply. It now answers that status with `{"error":"denied"}`. No route
  raises such a refusal today.
- Sending the same pause, resume, retry or cancel again while it is still pending is answered `202` and
  stores nothing new. Before, the repeat was refused with `409 invalid-state`, although the first request
  was stored and still carried out. A different control over a pending one is still `409`.
- One job whose dispatch meets a conflict of its own, such as a staging folder that is a symbolic link
  or a transfer still in the engine, no longer stops the processing pass for every later job and for
  the provider adapter. That job goes to `review` with the reason `dispatch-refused`, one line
  `media-inbox: job <id> needs review (dispatch-refused)` is logged, and the pass goes on. The direct
  and provider passes now run independently, so an engine, disk or database fault in one does not skip
  the other.
- A placement that keeps failing with a conflict, such as a file that changed after the owner confirmed
  it, no longer bounces between `organising` and `waiting-library` for ever. When the sixth try since the
  confirmation ends that way with nothing placed, the plan is dropped and the job returns to `review` with
  the reason `placement-failed`, where it can be fixed, confirmed again or discarded. Storage faults
  still retry for as long as they last. The tries are counted from the job's events; nothing new is
  stored.
- With `IMPORT_AUTO_ACCEPT=true`, a provider file whose label has brackets, a colon, an exclamation mark
  or more than 120 characters keeps a recognisable title. The label is brought into the title alphabet
  (other brackets become parentheses, a colon ` -`, other symbols spaces) and cut at a word boundary,
  instead of being replaced by `Watch Later` and eight characters of the job id; that name is now used
  only when nothing usable is left.
- The page has words for the new codes: `dispatch-refused` and `placement-failed` on a job,
  `provider-disabled` and `denied` in a reply. A review set aside as `dispatch-refused` offers Cancel, the
  one control the server accepts for it, instead of Inspect, which it refuses. The page's sentences for
  refused links now agree with the table in `docs/interface.md`.
- Every request for the provider's file list (`POST /api/v1/torbox/matches` and `catalogue`) called the
  provider, so a page left open or a script could use up the provider's rate limit, which holds all
  provider downloads for at least a minute. One listing now answers every request for 30 seconds.
- A download the inbox paused itself because a gate closed (the egress proof lapsed, or the staging
  storage stopped being healthy) now starts again by itself once the egress gate, the storage and the
  engine's readiness are all open again. Before, the next poll recorded it as `paused` like a pause a
  person asked for, and it waited for someone to press Resume. Such a job is `paused` with the code
  `paused-by-inbox` and a resume of the inbox's own pending in `jobs.control`; that resume takes the
  path of a person's Resume. A person's Pause on it keeps it paused; Resume, Cancel and keep work as on
  any paused job. A pause a person asked for, and every job already `paused` in an existing database, is
  never resumed by the inbox. The page says "The inbox paused it because downloads could not run. It
  resumes by itself." and offers Pause beside Resume and Cancel. The log says
  `media-inbox: download paused (paused-by-inbox)` and `media-inbox: download resumed (paused-by-inbox)`.
  The schema is unchanged. An image rolled back to `0.1.0-rc.1` treats such a job as a paused job whose
  Resume is pending: it resumes it when the egress gate and the storage are open, and refuses Cancel
  and keep with `409` until then.
