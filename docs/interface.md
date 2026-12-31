# HTTP interface

Every route the inbox answers, read from `inbox/media_inbox/listener.py`, `server.py` and `auth.py`. The
examples use `https://media.example.test` as the inbox's public origin (`PUBLIC_ORIGIN`), reached through
the TLS gateway.

## Who can reach the listener

The inbox listens on port 8080 and decides by the peer's address alone, before reading anything:

- **The gateway** (`INBOX_GATEWAY`, one IPv4 address) is the only trusted peer and reaches every route.
- **`127.0.0.1`**, the container's own health check, may send `GET /livez` and `GET /healthz`. Any other
  request from it gets `403 {"error":"forbidden"}`.
- **Any other address** is closed at once, with no reply.

When eight requests from the gateway (or two from `127.0.0.1`) are already running, the next one gets
`503 {"error":"busy"}` with `Retry-After: 1`, without being read.

## Rules for every request

- One request per connection; every reply has `Connection: close`.
- Refused with `400 {"error":"bad-request"}`: a repeated header name, `Transfer-Encoding`,
  `Content-Encoding`, a `Content-Length` that is not plain decimal, a body that is not
  `application/json` (except `POST /share`), an `Authorization` header that is not `Bearer <token>`, more
  than one `__Host-inbox` cookie or more than one `__Host-inbox-request` cookie. JSON bodies must be one object with no repeated key and at most 64 KiB
  (`413` above that).
- A method the server does not implement (for example `HEAD`) gets `501 {"error":"bad-request"}`.
- `Forwarded` and `X-Forwarded-*` headers are accepted only from the gateway.
- Every reply carries `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`,
  `Referrer-Policy: no-referrer` and a `Content-Security-Policy` that allows only the inbox's own files.

## Who may call what

There is one **owner** and any number of **devices**.

- The owner signs in with the password and gets a session cookie, `__Host-inbox`.
- A device uses its token, either as `Authorization: Bearer <token>` on every request or by signing in with
  it to get a session cookie. A token is 43 URL-safe characters.
- With a session cookie, every request that changes something must carry `Origin: https://media.example.test`
  (exactly `PUBLIC_ORIGIN`). Requests with a bearer token need no `Origin`.
- Devices may: submit, list, see details, pause, resume, retry, cancel, ask for a second look at a held
  video (`recheck`), read the status. The owner may do
  all of that, and also fix and release reviewed jobs, change limits, hold imports, manage devices, use the
  removal routes (forgetting an imported job among them) and the provider routes.
- Sessions last 30 days from sign-in. A `401` reply to a request that sent a cookie also clears the cookie.
- Where `DEVICE_APPROVAL` is `cookie` or `header`, a **device allowed without a token** is a device like
  any other, with the same rights. The caller of a request is decided in this order: a bearer token; a
  session cookie; with `header`, the device the proxy's `X-Device-Id` header names. A session comes before
  the device id so that the owner can sign in on a trusted device. A request that changes something needs
  the `Origin` header whenever it carries no bearer token, however its caller was recognised. See
  [First items](#first-items-of-unknown-devices).

In the examples, `$TOKEN` holds a device token and `cookies.txt` holds an owner session made with
`POST /api/v1/login`. Keep tokens out of shell history; the client in `cli/` does this for you.

## Errors

Routes under `/api/v1/` other than the account routes answer errors as JSON:

| Status | Body | Meaning |
|---|---|---|
| 400 | `{"error":"bad-request"}` | malformed request or body |
| 401 | `{"error":"unauthorized"}` | no valid token or session |
| 403 | `{"error":"forbidden"}` | wrong origin, or not allowed for this caller |
| 404 | `{"error":"not-found"}` | no such route or job |
| 409 | `{"error":"invalid-state"}` | not allowed in the job's current state |
| 409 | `{"duplicate_of":"<job id>"}` | the same source is already queued |
| 413 | `{"error":"body-too-large"}` | body over 64 KiB |
| other 4xx | `{"error":"denied"}` | a refusal with no more specific word; no route answers this today |
| 422 | `{"error":"unsupported","reason":"<code>"}` | the input or a value is not accepted; a refused submission names one of the [refusal reasons](#refusal-reasons), anything else says `invalid-input` |
| 422 | `{"error":"<code>"}` | the provider refused, for example `object-missing` |
| 429 | `{"error":"rate-limit"}` or `{"error":"queue-full"}` | admission limits |
| 429 | `{"error":"requests-full"}` | eight first items already wait for the owner, or twenty were stored in the last hour |
| 403 | `{"error":"not-accepted"}` | the owner denied this device within the last day |
| 429 | `{"error":"provider-backoff","retry_after":<seconds>}` | the provider asked to wait |
| 503 | `{"error":"unavailable"}` | a dependency is not ready (egress proof, engine, disk, database) |

The account routes (`/api/v1/session`, `/login`, `/setup`, `/logout`, `/devices…`) answer any refusal as
`{"error":"account-request-denied"}` with the status that applies (400, 401, 403, 404, 409 or 429).

## Refusal reasons

A refused `POST /api/v1/jobs` (or `POST /api/v1/imports/canary`) answers
`422 {"error":"unsupported","reason":"<code>"}`. The code is a fixed word chosen by the inbox; it never
carries any part of the link. One plain sentence per code, for a page or a client to show:

| Code | Sentence |
|---|---|
| `invalid-input` | The request is not one the inbox accepts: check the link, the category and the title. |
| `characters` | The link contains spaces, control characters or characters that are not plain ASCII. |
| `scheme` | The link must start with `https://` (or `http://`, where the inbox allows it). |
| `credentials` | The link carries a user name or password before the host name. |
| `host` | The host name is not a public name or address. |
| `port` | The link uses a port the inbox does not allow. |
| `addon` | The link belongs to a streaming add-on or is a playback or resolve address, not a file. |
| `dns` | The host name could not be looked up. Check it, or try again later. |
| `address` | The host name leads to a private or reserved address. |
| `unsupported-source` | The link is a stream, a playlist, a provider page or has a `#` part, not a plain file link. |
| `invalid-selection` | The provider item or file number is out of range. |
| `provider-disabled` | Provider items are not accepted because the provider is not enabled on this inbox. |
| `link-unreadable` | The inbox could not read which torrent this add-on link plays: neither the link nor the address its host redirects to names one. |
| `link-unreachable` | The add-on link's host did not answer. Try again later. |
| `not-cached` | The torrent is not among the newest items of the provider account and the provider does not hold it, so nothing was added. |

## Health

### `GET /livez`

No authentication. Always `200 {"live":true}` while the process serves requests. It does not mean that
downloads work.

```sh
curl -s https://media.example.test/livez
```

### `GET /healthz` and `GET /api/v1/healthz`

No authentication. `200` when every check passes, `503` otherwise. `/api/v1/healthz` is not served to
`127.0.0.1`.

```json
{"ready": false, "reasons": ["egress"],
 "checks": {"database": true, "aria2": true, "egress": false, "library": true, "storage": true, "backup": true}}
```

```sh
curl -s https://media.example.test/api/v1/healthz
```

## Page and share target

### `GET /`, `/inbox.js`, `/stream.js`, `/inbox.css`, `/manifest.webmanifest`, `/icon.svg`

No authentication, no body. The web page and its files, from a fixed list.

```sh
curl -s -o index.html https://media.example.test/
```

### `POST /share`

No authentication. The Android share target. Body `application/x-www-form-urlencoded` with the fields
`url`, `text` and `title` (at most 8192 bytes). If the body holds exactly one ordinary HTTPS link, the reply
is the page with that link filled in for the person to confirm; it creates no job and opens no connection.
Anything else is `400`. See [share-targets.md](share-targets.md).

```sh
curl -s https://media.example.test/share --data-urlencode 'url=https://files.example.org/a.mkv'
```

## Account

### `POST /api/v1/setup`

Creates the owner. Accepted only while the inbox runs with `INBOX_SETUP=true`, only from the gateway, and
only once (`409` after). Body `{"password":"…"}`, 12 to 1024 characters. Needs the `Origin` header. Reply
`201 {"created":true}`. A refused setup counts towards the sign-in limit below; a successful one does
not.

```sh
read -rs PASSWORD; jq -n --arg password "$PASSWORD" '{password: $password}' |
  curl -s https://media.example.test/api/v1/setup -H 'Content-Type: application/json' \
    -H 'Origin: https://media.example.test' --data-binary @-
```

### `POST /api/v1/login`

Body `{"password":"…"}` (owner) or `{"token":"…"}` (device). Needs the `Origin` header and no other
credentials. Reply `200 {"signed_in":true}` with `Set-Cookie: __Host-inbox=…; Secure; HttpOnly;
SameSite=Strict`. After ten refused attempts in five minutes, counted for all callers together, every
sign-in is answered `429` until the oldest refusal is five minutes old. Successful sign-ins are not
counted. The limit is not kept per client: every request reaches the inbox from the gateway's address
and carries no client identity the inbox could trust, so it cannot tell one device from another. A
caller who keeps sending wrong passwords therefore blocks everyone's sign-in, though sessions already
open keep working.

```sh
read -rs PASSWORD; jq -n --arg password "$PASSWORD" '{password: $password}' |
  curl -s -c cookies.txt https://media.example.test/api/v1/login -H 'Content-Type: application/json' \
    -H 'Origin: https://media.example.test' --data-binary @-
```

### `POST /api/v1/logout`

Session cookie only, no body, needs the `Origin` header. Reply `204` and a cookie that expires at once.

```sh
curl -s -b cookies.txt -X POST https://media.example.test/api/v1/logout -H 'Origin: https://media.example.test'
```

### `GET /api/v1/session`

Any signed-in caller. Reply `200 {"name":"<device name or owner>"}`. When the provider is enabled the reply
also has `"match":true`, and for the owner `"catalogue":true`. A device allowed without a token gets
`"approved":true`, and a `Set-Cookie` with a session when it has none (it was recognised by its device id
or by its request cookie) or when its session is past half its life; the old session then ends. This is
the only route that accepts the request cookie of an allowed device.

```sh
curl -s https://media.example.test/api/v1/session -H "Authorization: Bearer $TOKEN"
```

### `GET /api/v1/devices`

Owner. Reply `200 {"devices":[{"name","created_at","last_used_at","revoked_at"}]}`; times are Unix seconds.
A device allowed without a token also has `"approved":true`, `"label"` (the name typed with its first
item, or `""`) and `"family"` (its kind of device and browser, from a fixed list).

```sh
curl -s -b cookies.txt https://media.example.test/api/v1/devices
```

### `POST /api/v1/devices`

Owner. Body `{"name":"phone"}`: lowercase letters, digits, `_` and `-`, up to 63 characters, not `owner`.
Reply `201 {"token":"…"}`; the token is shown only here. `409` if the name exists.

```sh
curl -s -b cookies.txt https://media.example.test/api/v1/devices -H 'Content-Type: application/json' \
  -H 'Origin: https://media.example.test' -d '{"name":"phone"}'
```

### `POST /api/v1/devices/<name>/rotate`

Owner, no body. Replaces the device's token and ends its sessions. Reply `200 {"token":"…"}`. `409` for
a device allowed without a token: it has none.

```sh
curl -s -b cookies.txt -X POST https://media.example.test/api/v1/devices/phone/rotate \
  -H 'Origin: https://media.example.test'
```

### `DELETE /api/v1/devices/<name>`

Owner, no body. Revokes the token and ends its sessions. Reply `204`. A device allowed without a token
is unknown again afterwards, by its device id and by its cookies.

```sh
curl -s -b cookies.txt -X DELETE https://media.example.test/api/v1/devices/phone \
  -H 'Origin: https://media.example.test'
```

## First items of unknown devices

These routes exist only where `DEVICE_APPROVAL` is `cookie` or `header`; elsewhere they answer `404`.

### `POST /api/v1/requests`

No sign-in. Needs the `Origin` header; a bearer token is refused (`400`), and a caller the inbox knows
gets `409` (it uses `POST /api/v1/jobs`). Body `{"url":"…"}` with optional `"category"`, `"title"` (as
for a job) and `"label"`, a name for the device of at most 40 characters. The link is checked from its
text alone (`422` with a [refusal reason](#refusal-reasons) that needs no lookup: `characters`, `scheme`,
`credentials`, `host`, `port`, `addon`, `unsupported-source`, `invalid-input`); it is not resolved, not
looked up at the provider and not compared with the queue. The item is stored encrypted and bound to the
caller's device id (with `header`) and to a `__Host-inbox-request` cookie, which the reply sets when the
caller had none.

Reply `202 {"waiting":true}`, the same whatever the queue holds. A caller whose item already waits gets
the same reply and nothing more is stored. `429 {"error":"requests-full"}` and
`403 {"error":"not-accepted"}` as in [Errors](#errors).

```sh
curl -s https://media.example.test/api/v1/requests -H 'Content-Type: application/json' \
  -H 'Origin: https://media.example.test' -c request.txt \
  -d '{"url":"https://example.org/video.mkv","label":"Kitchen tablet"}'
```

### `GET /api/v1/request`

No sign-in. Reply `200 {"state":"waiting"}` while the caller's item waits, `{"state":"denied"}` for a day
after the owner denied it, else `{"state":"none"}`: also once the item was allowed (the caller is then
signed in by `GET /api/v1/session`) and once it expired after 24 hours. Nothing else is told: no job, no
count, no reason.

### `GET /api/v1/requests`

Owner. Reply `200 {"requests":[{"id","at","label","family","category","title","network"}],"limit":8}`,
oldest first. `title` is what was typed, in the title alphabet, or `null`; `family` is the kind of device
and browser from a fixed list, never the `User-Agent` text; `network` says whether the device will be
known by a device id (`true`) or by its cookie alone. The link is never shown.

### `POST /api/v1/requests/<id>/allow`

Owner, no body. Queues the held item by the same path as `POST /api/v1/jobs`, with the new device as its
submitter, then trusts the device and drops the item. Reply `200 {"device":"<name>","job":"<job id>"}`.
When the item is refused for a reason that stands, the device is trusted all the same and the reply is
`200 {"device":"<name>","refused":"<code>"}`, with `"duplicate_of"` beside the code `duplicate`. When it
is refused for a reason that may pass (`422` with `dns` or `link-unreachable`, `429 provider-backoff`,
`503`), nothing changes and the item can be allowed again. `404` when the item is gone: allowed, denied
or expired. A held item never becomes two jobs.

### `POST /api/v1/requests/<id>/deny`

Owner, no body. Drops the item and refuses its device, by its device id and by its cookie, for a day.
Reply `204`.

## Jobs

A job is shown with these fields: `id`, `state`, `created_at`, `updated_at`, `category_hint`, `provider`,
`expected_size`, `bytes_done`, `attempts`, `last_error_code`, `next_attempt_at`, `review_reason`, and
`forgotten`: `true` once the job no longer holds its source, because the owner forgot it
(`POST /api/v1/jobs/<id>/forget`) or all its files were removed (see
[Removing placed files](#removing-placed-files)), otherwise
`false`. `decided` is `true` while a job in `review` or `quarantine` has a recorded decision that the
organiser has not carried out yet: the owner's `fix` or `release`, a `recheck`, or the inbox's own where
`IMPORT_AUTO_ACCEPT` is on. Nobody has to act on such a job, whatever its `review_reason` says; the files
are read in full again first, which takes minutes for a large one. The states are listed in [architecture.md](architecture.md#the-queue).

For the owner's own session alone, a job also has `title`: its name in the library once it has a plan
or a placed file (the file name without extension for one video, the top folder for several), else the
title given at submission or the provider's file label stored in its place, else `null`. It is brought
into the title alphabet (letters, digits, spaces and `_'(),&+.-`; anything else becomes a space or, for
brackets and colons, a parenthesis or ` -`) and cut to 120 characters. A device, by token or session,
never gets the field. See [invariants.md](invariants.md), rule 4.

### `POST /api/v1/jobs`

Any signed-in caller. Queues one source. The body is one of:

- `{"url":"https://…"}`: a direct link. It is parsed and its host's addresses vetted now, which needs a
  valid egress proof (`503` without one).
- `{"source":{"type":"torbox","item":<n>,"file":<n>}}`: a provider item, with or without `file`. A `url`
  of the form `torbox:<item>/<file>` or the provider's dashboard link to an item is read the same way.
  Accepted only when the provider is enabled (`422` otherwise). Only torrent items are accepted: the
  source may carry `"kind":"torrent"`, and any other `kind` is refused with `422`.
- `{"url":"https://…"}` that is a stream add-on's playback link, when the provider is enabled: the inbox
  reads which torrent the link plays, finds that torrent in the provider account or adds it there if the
  provider already holds it, and queues the provider item, with the file when the link settles it
  ([architecture.md](architecture.md#the-two-fetch-paths), "A pasted add-on link"). The link is not
  stored. Without the provider such a link is refused as `addon`.
- `{"source":{"type":"torbox","hash":"<40 hex digits>"}}`: the same, for a client that read the link
  itself and sends the torrent's info hash instead of the link. Optional beside `hash`: `name`, the
  SHA-256 (64 lower-case hex digits) of the file's name, and `season` (0 to 99) with `episode` (1 to
  999), always both. Nothing else may accompany `hash`.

The last two forms ask the provider, and the first of them may ask the link's host, before they answer.
Besides the replies below they can answer `422 {"error":"<code>"}` with a provider code
(`provider-denied`, `invalid-response`, `object-missing`, `provider-unavailable`),
`429 {"error":"provider-backoff","retry_after":<seconds>}`, `429 {"error":"rate-limit"}` when the hourly
number of such requests is used up (`SUBMISSIONS_PER_HOUR`, over all callers), and `503` without a valid
egress proof. A job queued without a file waits in `pending-selection` for the owner
(`POST /api/v1/torbox/files`, then `select`).

Optional fields: `category` (`movie`, `series`, `anime`, `documentary`, `video` or `auto`, the default) and
`title` (up to 200 printable characters, no `://`). Any other field, `auth_profile` included, is refused
with `422`.

Reply `201 {"id":"<job id>","state":"queued"}`. Also `409 {"duplicate_of":…}` while an earlier job for
the same source exists that is not cancelled and not `forgotten` (an imported job counts until the owner
forgets it), `429` for the hourly
limit per caller (`SUBMISSIONS_PER_HOUR`) or a full queue (`MAX_QUEUE`), `422` for anything not accepted,
with one of the [refusal reasons](#refusal-reasons) as `reason`.

```sh
curl -s https://media.example.test/api/v1/jobs -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"url":"https://files.example.org/a.mkv","category":"movie"}'
```

### `GET /api/v1/jobs`

Any signed-in caller. Newest first. Query `state=<state>` and `limit=<1..100>` (default 50); any other
parameter is `422`. Reply `200 {"jobs":[…]}`.

```sh
curl -s 'https://media.example.test/api/v1/jobs?state=review&limit=20' -H "Authorization: Bearer $TOKEN"
```

### `GET /api/v1/jobs/<id>`

Any signed-in caller. Reply `200` with the job's fields and `"events":[{"at","from_state","to_state"}]`,
the last 100 moves, oldest first.

```sh
curl -s https://media.example.test/api/v1/jobs/01JABCDEFGHJKMNPQRSTVWXYZ0 -H "Authorization: Bearer $TOKEN"
```

### `POST /api/v1/jobs/<id>/pause`, `/resume`, `/retry`, `/cancel`

Any signed-in caller, no body. `cancel?keep=1` cancels the transfer but keeps the partial file and moves
the job to `review`. The request is stored first and carried out by the engine poll. Reply
`202 {"id":"…","control":"<action>"}`; `409` when the action does not apply to the job's state or a
different control is pending. The same action sent again while it is still pending is answered `202` and
stores nothing new, so a client may safely repeat a request whose reply it did not get. Once the request
is stored the reply is `202`, even when the immediate engine check fails; the action then happens on a
later poll.

A download the inbox paused itself because a gate closed (the egress proof lapsed or the staging storage
stopped being healthy) is shown as `paused` with `last_error_code` `paused-by-inbox`. The inbox resumes it
by itself once the gates are open again. On such a job `pause` is accepted too: the job stays paused and
the inbox no longer resumes it. `resume`, `cancel` and `cancel?keep=1` work as on any paused job, and
`409` is never the answer because of the inbox's own pending resume. A job a person paused is never
resumed by the inbox.

```sh
curl -s -X POST https://media.example.test/api/v1/jobs/01JABCDEFGHJKMNPQRSTVWXYZ0/pause \
  -H "Authorization: Bearer $TOKEN"
```

### `GET /api/v1/status`

Any signed-in caller. Reply `200 {"counts":{"<state>":<n>},"imports":{…},"limits":{…},"storage":{…},
"max_queue":<n>,"submissions_per_hour":<n>}`. `imports` is the import hold described under
`/api/v1/imports/pause`. Where `DEVICE_APPROVAL` is not `off`, the owner's reply also has `"requests":<n>`,
the number of first items that wait; a device's reply never has the key.

`storage` is the space of the downloads filesystem (`/data/downloads`), the one the page shows above the
queue: `{"available_bytes":<n>,"total_bytes":<n>}`, whole bytes with `0 ≤ available_bytes ≤ total_bytes`.
`available_bytes` is what an unprivileged process may still write there, so it leaves out any blocks the
filesystem keeps for root; `total_bytes` is the filesystem's size. Neither is the staging cap
(`MEDIA_DOWNLOADS_MAX_GIB`) nor the free-space floor (`MEDIA_MIN_FREE_GIB`), and reservations are not
subtracted. When the folder cannot be read (missing, a symbolic link, an error, figures that make no
sense) `storage` is `null` and the rest of the reply is unchanged. Only the downloads root is read, never
the library, so the request wakes no library disk; no path or error text is ever sent.

```sh
curl -s https://media.example.test/api/v1/status -H "Authorization: Bearer $TOKEN"
```

## Review

All routes but `recheck` are for the owner. `<id>` is a job in `review` or `quarantine`.

### `POST /api/v1/jobs/<id>/inspect`

No body. Lists the held files: `200 {"items":[{"name","role","size","confirm"}]}`. `confirm` is present
for each file that may be removed, and is valid for 60 seconds. `409` while the job is `decided`.

```sh
curl -s -b cookies.txt -X POST https://media.example.test/api/v1/jobs/01JABCDEFGHJKMNPQRSTVWXYZ0/inspect \
  -H 'Origin: https://media.example.test'
```

### `POST /api/v1/jobs/<id>/discard`

Body `{"confirm":"<value from inspect>"}`. Removes that one file. Reply `200 {"state":"…"}`: `cancelled`
when it was the job's last file, otherwise the job stays where it was.

```sh
curl -s -b cookies.txt https://media.example.test/api/v1/jobs/01JABCDEFGHJKMNPQRSTVWXYZ0/discard \
  -H 'Content-Type: application/json' -H 'Origin: https://media.example.test' -d '{"confirm":"<value>"}'
```

### `POST /api/v1/jobs/<id>/fix`

Confirms the proposed names with `{"confirm":true}`, or names the item: `{"title":"…"}`,
`{"title":"…","year":2001}` or `{"title":"…","season":1,"episode":2}`. A title is 1 to 120 characters of
letters, digits, spaces and `_'(),&+.-`, without `..`. A job in the `series` category needs season and
episode; a `movie` must not have them. Reply `202 {"id":"…","state":"review"}`; the organiser carries it
out on its next pass. With a title, `"anyway":"<review_reason>"` adds a video that the video check holds as
`duration`, `head` or `tail`; it must be the reason the job is held for (`409` otherwise), and it waives that
reason alone: the size, the file types and the unchanged content are checked as ever. A job already `organising` or `waiting-library` answers `202` with that state, an
`imported` one `200`.

```sh
curl -s -b cookies.txt https://media.example.test/api/v1/jobs/01JABCDEFGHJKMNPQRSTVWXYZ0/fix \
  -H 'Content-Type: application/json' -H 'Origin: https://media.example.test' \
  -d '{"title":"Example Film","year":2001}'
```

### `POST /api/v1/jobs/<id>/recheck`

Owner or device. No body, or `{}`. For a job in `review` whose `review_reason` is `probe`, `stream`,
`duration`, `head`, `tail` or `timeout`, `409` for any other: the organiser checks the files again on its next
pass, as it did when the download finished. A file that passes goes on as a new download would: into the
library where `IMPORT_AUTO_ACCEPT` accepts it, else it waits for the owner's title. Reply
`202 {"id":"…","state":"review"}`.

```sh
curl -s -X POST https://media.example.test/api/v1/jobs/01JABCDEFGHJKMNPQRSTVWXYZ0/recheck \
  -H "Authorization: Bearer $TOKEN"
```

### `POST /api/v1/jobs/<id>/release`

No body, or `{}`. For a job in `quarantine`: the organiser scans it again on its next pass and moves it
to `review` only if nothing in it still calls for quarantine. Reply `202 {"id":"…","state":"quarantine"}`.

```sh
curl -s -b cookies.txt -X POST https://media.example.test/api/v1/jobs/01JABCDEFGHJKMNPQRSTVWXYZ0/release \
  -H 'Origin: https://media.example.test'
```

## Owner settings

### `PUT /api/v1/settings/limits`

Owner. Body `{"max_concurrent":<1..10>,"max_download_mbps":<0..10000>}`, both whole numbers (0 means no
bandwidth limit). The values are saved, then sent to the engine. Reply `200` with the values in force;
`503` if the engine did not take them (they stay saved and are sent again).

```sh
curl -s -b cookies.txt -X PUT https://media.example.test/api/v1/settings/limits \
  -H 'Content-Type: application/json' -H 'Origin: https://media.example.test' \
  -d '{"max_concurrent":2,"max_download_mbps":100}'
```

### `POST /api/v1/imports/pause`

Owner. Holds new imports into the library. Optional body `{"migration":true}` also closes submissions
except one canary job. Reply `200` (or `202` while an import is still running) with
`{"paused":true,"migration":…,"canary":…,"active":…}`.

```sh
curl -s -b cookies.txt -X POST https://media.example.test/api/v1/imports/pause -H 'Origin: https://media.example.test'
```

### `POST /api/v1/imports/resume`

Owner, no body. Ends the hold. Reply `200` with the same object.

```sh
curl -s -b cookies.txt -X POST https://media.example.test/api/v1/imports/resume -H 'Origin: https://media.example.test'
```

### `POST /api/v1/imports/canary`

Owner. Only while a migration hold is on: submits one job with the same body as `POST /api/v1/jobs`; that
job alone may be imported. Reply `201`; `409` when no migration hold is on or a canary already exists.

```sh
curl -s -b cookies.txt https://media.example.test/api/v1/imports/canary -H 'Content-Type: application/json' \
  -H 'Origin: https://media.example.test' -d '{"url":"https://files.example.org/a.mkv"}'
```

## Removing placed files

### `POST /api/v1/cleanup/items`

Owner, no body. Lists placed files that the inbox may remove:
`200 {"items":[{"job_id","source","relative","active","played"}]}`. `active` is `true` while the file is
being played or paused, `false` when it is not, and `null` when the inbox has no fresh
[playback report](configuration.md#playback-reports). `played` is `null`: the report does not say.
A file that was deleted by other means, for example in the media server, is recorded as removed first and
is not listed.

```sh
curl -s -b cookies.txt -X POST https://media.example.test/api/v1/cleanup/items -H 'Origin: https://media.example.test'
```

### `POST /api/v1/cleanup/select` and `POST /api/v1/cleanup/confirm`

Owner. `select` takes `{"job_id","source"}` and replies `200 {"relative","confirm"}`; the value is good once
and for 60 seconds. `confirm` takes `{"confirm"}`, deletes that one file and the folders it leaves empty,
and replies `200 {"removed":true}`. Both answer `409 {"error":"invalid-state"}` unless `active` is `false`
at that moment, and when the file is no longer the one that was imported. Once a job has no file left, its
source may be submitted again.

```sh
curl -s -b cookies.txt https://media.example.test/api/v1/cleanup/select -H 'Content-Type: application/json' \
  -H 'Origin: https://media.example.test' -d '{"job_id":"01JABCDEFGHJKMNPQRSTVWXYZ0","source":"media.mkv"}'
```

### `POST /api/v1/jobs/<id>/forget`

Owner, no body, needs the `Origin` header; a device, with a token or a session, gets `403`. For a job in
`imported` whose file the owner removed from the library by other means: the same source may then be
submitted again. It is seldom needed: the inbox looks for deleted files itself when the owner opens the
list above, when a submission is refused as a duplicate and before an import. Only the job's `forgotten` mark is set. No file is touched, and the job stays `imported`
and listed. Reply `200 {"id":"…","state":"imported","forgotten":true}`, also when the job was already
forgotten, which stores nothing new. Any other state is `409 {"error":"invalid-state"}`, an unknown job
`404`.

When the same source is imported again, the forgotten job's file still counts as a copy already in the
library while it is at the path where it was placed: the new job then waits in `review` as `duplicate`
(same content) or `alternate-version` (same name). Once the file is gone from that path it no longer
counts, and the new job is placed like any other.

```sh
curl -s -b cookies.txt -X POST https://media.example.test/api/v1/jobs/01JABCDEFGHJKMNPQRSTVWXYZ0/forget \
  -H 'Origin: https://media.example.test'
```

## Provider

These routes exist only when the provider is enabled (`TORBOX_AUTH=query`); otherwise they answer `404`
(or `400` with a body). They need a valid egress proof (`503` without one). When the provider answers 429
or a server error the reply is `429 {"error":"provider-backoff","retry_after":<seconds>}`; after a 429 the
inbox waits at least a minute, and these routes answer `503` meanwhile.

### `POST /api/v1/torbox/matches`

Any signed-in caller, no body. The video files of up to 50 items of the provider account (one list
request with `limit=50`), as `200 {"files":[{"item","file","size","digest"}],"limited":<bool>}`. `limited`
is true when the list was full. `digest` is the SHA-256 of the file's name; names themselves are not
returned. The clients compare these digests with what they decoded locally. One provider listing answers
every request to this route and to `catalogue` for 30 seconds, whoever asks, so an item added at the
provider can take that long to appear; a refused or failed listing is not kept.

```sh
curl -s -X POST https://media.example.test/api/v1/torbox/matches -H "Authorization: Bearer $TOKEN"
```

### `POST /api/v1/torbox/catalogue`

Owner, no body. The same reply as `matches`.

```sh
curl -s -b cookies.txt -X POST https://media.example.test/api/v1/torbox/catalogue -H 'Origin: https://media.example.test'
```

### `POST /api/v1/torbox/files`

Owner. Body `{"job_id":"…"}` for a job in `pending-selection`. Reply
`200 {"type":"torbox","kind":"torrent","item":<n>,"files":[{"file","name","size"}]}`.

```sh
curl -s -b cookies.txt https://media.example.test/api/v1/torbox/files -H 'Content-Type: application/json' \
  -H 'Origin: https://media.example.test' -d '{"job_id":"01JABCDEFGHJKMNPQRSTVWXYZ0"}'
```

### `POST /api/v1/torbox/select`

Owner. Body `{"job_id":"…","source":{"type":"torbox","kind":"torrent","item":<n>,"file":<n>}}`, one of the
files listed by `files`. Reply `202 {"id":"…"}`.

```sh
curl -s -b cookies.txt https://media.example.test/api/v1/torbox/select -H 'Content-Type: application/json' \
  -H 'Origin: https://media.example.test' \
  -d '{"job_id":"01JABCDEFGHJKMNPQRSTVWXYZ0","source":{"type":"torbox","kind":"torrent","item":17,"file":3}}'
```
