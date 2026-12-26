# Invariants

These ten rules are the reason the code is shaped as it is. A change that breaks one of them needs a
reason written down and a test that shows the new rule. Each entry gives the rule, why it exists, one
example, and the test that covers it. Paths are relative to the repository root.

## 1. One writer process, and no network call inside a transaction

**Rule.** Only one inbox process works on a state folder. Every write is a short `BEGIN IMMEDIATE`
transaction, and calls to the engine, a link's host or the provider happen between transactions.

**Why.** SQLite allows one writer at a time. A transaction held across a slow network call would block
every request and worker, and a crash in the middle could leave a half-made decision.

**Example.** `--serve` takes an exclusive lock on `/state/.worker.lock` before it opens the database; a
second container on the same folder stops at startup. A dispatch commits its intent, closes the
transaction, and only then calls the engine.

**Test.** `inbox/tests/test_db.py` (`test_concurrent_submission_and_lost_rpc_reply`) covers two writers
racing for the same submission. The process lock and the "no network call inside a transaction" rule have
no test yet.

## 2. A dispatch intent is committed before the RPC and reconciled before any new one

**Rule.** Before `addUri`, the job stores a random dispatch key (which is also the engine's transfer id) with
status `unknown`. No new dispatch is made for that job until the key has been looked up in the engine's
active, waiting and stopped lists. The download is added paused and started only once the engine shows the
reservation it was given (invariant 5).

**Why.** The reply to `addUri` can be lost after the engine has accepted it. Without the stored key a retry
would start a second writer into the same folder.

**Example.** The inbox crashes right after sending `addUri`. On restart, `pending()` returns the job with
`dispatch_status='unknown'`; the poll finds the key in the engine, still paused, checks its `expected-size`,
starts it and moves the job to `downloading` instead of sending it again. A download that does not show
the size is removed unstarted.

**Test.** `inbox/tests/test_db.py` (`test_concurrent_submission_and_lost_rpc_reply`) and
`inbox/tests/test_aria2.py` (`test_lost_reply_and_cadence`).

## 3. Every hop is parsed, resolved once and vetted; connections dial only vetted addresses

**Rule.** Each URL and each redirect target is parsed, checked against the scheme and port policy,
resolved once, and accepted only if every address is public. The connection then dials those addresses
and no other, while TLS still checks the original name. The engine gets only the final URL.

**Why.** A name that resolves to a public address during the check and to a private one at connect time
would reach the local network. Pinning closes that gap for the inbox's own requests.

**Example.** A link to `https://files.example.org/a.mkv` redirects to a name that resolves to `10.0.0.9`:
the hop is refused with the code `address` before any connection is made to it.

**Note.** The pin replaces a private method of the standard library's `http.client` connection
(`_create_connection`). A Python or base-image update could change it silently, so the test below must
pass on every update.

**Test.** `inbox/tests/test_security.py` (`test_dials_only_vetted_addresses`,
`test_dns_change_between_hops`). The one request for a pasted add-on link goes through the same parse,
lookup and pin: `inbox/tests/test_addon.py` (`test_one_request_to_the_vetted_host_and_nothing_followed`,
`test_a_private_or_unknown_host_is_refused_before_any_request`).

## 4. No URL or provider text in state, logs or replies; a normalised title for the owner alone

**Rule.** Errors and log lines carry fixed codes, never a link, a name or the provider's text. No reply
carries a link, and only the owner's replies carry names (below). A direct link is stored only
encrypted; a provider job stores its item and file numbers. A stream add-on's playback link is not
stored at all: it is read, in memory, into those two numbers, and neither it, the address its host
redirects to nor the torrent's hash is written anywhere. The only names stored in the clear are the
title typed at submission and, when `IMPORT_AUTO_ACCEPT=true`, the provider's file label written over it
(both `jobs.title_hint`), and the library paths of a job's planned or placed files (`files.final_path`,
and `temporary_files.relative` once placed).

A first item held for the owner (`DEVICE_APPROVAL`) is the one place where a link waits outside a job:
the link, which may be an add-on's playback link, the category and the typed title are stored together,
encrypted under the link key and bound to the held item, until the owner allows or denies it or 24 hours
pass; then the row is deleted. An add-on link is read into its two numbers at release, as for any
submission, and is not kept by the job. Stored in the clear beside it are the name the person gave the
device and the kind of device and browser from a fixed list; the device id is stored only as a SHA-256.
The owner alone sees the typed title of a held item, in the title alphabet; nobody is shown its link.

Names reach replies to the owner's own session (signed in with the password) alone: the held files of a
review (`inspect`), the files of a provider item (`torbox/files`), the placed Watch Later paths
(`cleanup/items`) and, on every job of the job list and the job detail, a `title`. A device, whether it
uses its token, a session made with it, or was allowed without a token, gets none of them; it never gets the `title` key, not even as
`null`. The title is the job's library name (the
file stem of its one video, or the top folder of several), else `title_hint`, else `null`; it is never
read from the link, its ciphertext, `input_redacted` or `resource_ref`. Before it leaves the server it
goes through `organise._label`: other brackets become parentheses, a colon ` -`, every control and
format character (bidirectional overrides included), path separator and other symbol a space, and the
result is cut to 120 characters at a word boundary. So `://`, `/`, `\` and control sequences cannot be
sent.

Still forbidden: a title or name in any log line or error, in any reply to a device, and in any column
or table beyond those above. The title is read from them for each reply and stored nowhere.

**Why.** Download links often carry credentials or signed tokens. Anything that echoes them would leak
them into the database, its backups, logs or another device's screen. A title is what the owner typed or
the library already shows, but provider labels are text from outside: the alphabet keeps markup, paths
and hidden direction changes out of the page, and the owner's session keeps them off other devices.

**Example.** A link whose host resolves to a private address fails with `last_error_code =
'unsafe-source'`; the check itself raises `DestinationError('address')`, never an error that quotes the URL. The HTTP handler's
default request log is switched off because it would print the request line. A stored label
`Example.Show.S01E05[group]` reaches the owner's list as `Example.Show.S01E05(group)`, and a phone
listing the same job gets no `title`.

**Test.** `inbox/tests/test_direct.py` (`test_nothing_secret_reaches_state_text_or_errors`) and
`inbox/tests/test_security.py` (`test_error_never_contains_the_url`). For an add-on link,
`inbox/tests/test_server.py` (`test_an_addon_link_is_queued_as_the_provider_item_it_plays`) and
`inbox/tests/test_torbox.py` (class `Locate`, which also checks that a lookup logs nothing). For the title,
`inbox/tests/test_server.py`: `test_titles_go_to_the_owner_session_alone`,
`test_hostile_stored_titles_come_out_normalised_and_capped`,
`test_a_job_without_a_title_shows_nothing_of_its_link` and
`test_a_title_comes_from_the_library_name_then_the_stored_hint`. For a held first item,
`inbox/tests/test_approval.py` (`test_nothing_is_resolved_looked_up_or_queued_before_the_owner_allows_it`
and `test_an_addon_link_is_read_at_release_and_then_forgotten`).

## 5. The engine enforces the size and the ETag

**Rule.** Every dispatch passes `expected-size`, and `expected-etag` when a strong ETag is known. With
`expected-size` set, the patched engine aborts the transfer on any response below 400 that is not a 200 or
206 (so it follows no redirect), whose entity length differs, that carries a `Link` header, a transfer or
content encoding, or (when `expected-etag` is set) a different ETag.

**Why.** The engine resolves names and follows the server itself, out of the inbox's sight. The size and
ETag stop a changed or substituted object from being written past what was reserved.

A provider download whose file server sends no ETag still gets an `expected-etag`: a tag the inbox makes
from the length and the `Last-Modified` date, which only the relay sends
([architecture.md](architecture.md#the-two-fetch-paths)).

A stock aria2 accepts both options in `addUri` without an error and ignores them, so the inbox asks for
proof. New work is held, like a closed gate, unless `aria2.getGlobalOption` lists `expected-size`. Each
download is added paused and started only after `aria2.getOption` for it shows the size, and the ETag when
one was sent; otherwise it is removed unstarted and counts as a failed attempt.

**Example.** The inbox probed 1000 bytes; at download time the server redirects to another host, or answers
with 5000 bytes. The engine aborts the transfer instead of following or writing it.

**Test.** `inbox/tests/test_direct.py` (`test_ranged_file_is_dispatched`) checks the options the inbox
sends, and `test_an_engine_without_the_guard_holds_every_job_and_refuses_none` that an unproven engine
holds jobs without refusing them. `inbox/tests/test_rpc.py` (`GuardTests`) and `inbox/tests/test_aria2.py`
(`EngineTests`) cover the proof against a fake engine. `engine/tests/test_image.sh` checks the built engine
and its health probe, with a stock aria2 as the negative control, and `tests/integration/pair_test.sh`
runs the inbox's code against both engines. The contract is in
[contracts/engine-options.md](contracts/engine-options.md).

## 6. Staging holds single-link regular files; publishing is an exclusive link, never a replacement

**Rule.** Every file in the staging folders must be a regular file with one link. A file reaches the
library only by an exclusive hard link (or an exclusive link of a verified copy); an existing name is
never replaced.

**Why.** A second link or a symbolic link would let a download alias a file outside its job. Replacing a
library file could destroy something the owner already has.

**Example.** The target `Example Film (2001)/Example Film (2001).mkv` already exists: placement raises
`FileExistsError`, nothing is touched, and the job goes back to review as `alternate-version`.

**Test.** `inbox/tests/test_placement.py` (`test_existing_destination_is_never_replaced`).

## 7. A review snapshot is checked again before placement

**Rule.** When a job enters review, the identities and digests of its files are recorded. The owner's
confirmation is carried out only if a new scan gives the same snapshot.

**Why.** Files can change between the moment the owner looked at them and the moment they are placed.

**Example.** A file of a job in review is replaced before the owner's title is carried out: the job stays
in `review` with the reason `changed` and nothing is placed.

A file that changes after the confirmation is refused by the placement itself ("source changed"). The job
waits and tries again every ten minutes; when the sixth try since the confirmation still ends that way
with nothing placed, the plan is dropped and the job returns to `review` as `placement-failed`, where the
owner can fix, confirm or discard it.

**Test.** `inbox/tests/test_organise.py` (`test_changed_review_needs_new_confirmation`) and
`inbox/tests/test_imports.py` (`test_a_source_that_changed_ends_in_review_and_can_be_discarded`).

## 8. `rpc.BOUND` is one more than the engine's `max-download-result`

**Rule.** `BOUND` in `inbox/media_inbox/rpc.py` is 1001, one more than `max-download-result=1000` in
`engine/aria2.conf`. A list that comes back with `BOUND` rows or more fails the whole snapshot.

**Why.** The inbox must see every transfer the engine knows. A full page means more may exist, and a
partial picture could hide a writer.

**Example.** If the engine were set to keep 5000 stopped results, `tellStopped` could return 1001 rows and
every snapshot would fail closed until `BOUND` was raised to match.

**Test.** `inbox/tests/test_rpc.py` covers the fail-closed rule for a full list.
`inbox/tests/test_engine_contract.py` ties `BOUND` to `max-download-result` in `engine/aria2.conf`.

## 9. Four relay streams

**Rule.** The relay serves at most four upstream streams at once, and the provider adapter lowers a
transfer's connection count so that all active and waiting engine transfers together stay within four.
The number appears in `inbox/media_inbox/relay.py` (`slots`), `inbox/media_inbox/torbox.py`
(`RELAY_STREAMS`), `inbox/media_inbox/settings.py` (the `TORBOX_SPLITS` limit) and `engine/aria2.conf`
(`max-connection-per-server`, `split`).

**Why.** The provider limits connections per link. Going over it fails downloads; the four places must
agree.

**Example.** With `TORBOX_SPLITS=3` and one transfer already active, the next transfer gets one
connection; with two active, it waits.

**Test.** `inbox/tests/test_torbox.py` (`test_relay_caps_connections_over_all_engine_rows`).
`inbox/tests/test_engine_contract.py` checks that the four places agree.

## 10. One folder, two names

**Rule.** The inbox sees a job's download folder at `/data/downloads/incoming/<job id>`; the engine sees
the same folder at `/downloads/<job id>`.

**Why.** The engine runs in its own container with only the incoming folder mounted. Both paths are part
of the images' interface; a deployment must mount them so that they are the same folder.

**Example.** For job `01JABCDEFGHJKMNPQRSTVWXYZ0`, the inbox sends `dir=/downloads/01JABCDEFGHJKMNPQRSTVWXYZ0`
and later reads `/data/downloads/incoming/01JABCDEFGHJKMNPQRSTVWXYZ0/media.mkv`.

**Test.** `inbox/tests/test_direct.py` (`test_ranged_file_is_dispatched`) checks the folder sent to the
engine. Nothing checks that a deployment mounts the two paths onto one folder.
