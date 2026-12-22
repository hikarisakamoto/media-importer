# Engine options contract, version 1

The inbox and the engine image are released separately, so they need a fixed agreement on the two aria2
options that the engine's patch adds. This file is that agreement. Everything below was read from
[`engine/expected-size-etag-guard.patch`](../../engine/expected-size-etag-guard.patch) against aria2 1.37.0 or
measured on the built image; a stock aria2 1.37.0 (Alpine's package) was used for comparison.

## The options

| Option | Value | Default | Where it can be set |
|---|---|---|---|
| `expected-size` | Decimal integer, 0 or more, as a JSON string. The exact length in bytes of the object to download. | `"0"` (guard off) | Command line, configuration file, and the options of `aria2.addUri` (a per-download option) |
| `expected-etag` | Any string, as a JSON string. Compared byte for byte with the response's `ETag` field value, quotes and any `W/` prefix included. | empty (no ETag check) | Same as `expected-size` |

Both carry the `#http` tag. The patch does not mark them changeable, so aria2 skips them in
`aria2.changeOption` and `aria2.changeGlobalOption` without an error. Measured: `changeGlobalOption` with
`{"expected-size": "5"}` answers `"OK"` and the global value stays `"0"`.

Values must be JSON strings. Measured on the patched engine: `addUri` with `"expected-size": 1048576` (a JSON
number) succeeds and the download's option stays `"0"`, so the guard is silently off. `"expected-size": "-1"`
is refused with error code 1, message `We encountered a problem while processing the option '--expected-size'.`

## What the engine checks

The check runs on every HTTP response aria2 receives for the download (read from the code: it sits in
aria2's HTTP response handler, so each connection of a split download and each retry is checked), after
aria2's own status validation and before the body is read.

When `expected-size` is 0, nothing is checked and aria2 behaves as upstream.

When `expected-size` is not 0 and the status is below 400, the response is accepted only if all of these hold:

- the status is 200 or 206 (so every redirect, and 304, is refused);
- there is no `Link` header;
- there is exactly one `Content-Length` header;
- there is exactly one `Content-Range` header on a 206, and none on a 200;
- the entity length equals `expected-size` (from `Content-Range` when present, otherwise `Content-Length`);
- there is no `Transfer-Encoding` and no `Content-Encoding` header;
- when `expected-etag` is not empty: there is exactly one `ETag` header and its value equals `expected-etag`.

Responses with status 400 or more are not checked by the patch; aria2's usual error handling applies.

On a mismatch aria2 aborts the download through that URI with the message `Response outside reservation`.
Over RPC, `aria2.tellStopped` then lists the download with `"status": "error"`, `"errorCode": "1"` and
`"errorMessage": "Response outside reservation"` (measured with a 5-byte response and `expected-size` `"6"`).

While the guard is on, cookies from the response are not stored.

Measured with canned responses and `aria2c` on the command line (`--max-tries=1 --split=1`): size equal,
download completes; size different, refused; ETag equal (`"abc"` against `"abc"`), completes; ETag different,
refused; ETag given without its quotes (`abc` against `"abc"`), refused; a 302 redirect, refused;
`expected-size` 0 with a mismatching ETag, completes.

## Proving that an engine supports the options

Call `aria2.getGlobalOption` (read-only) and look for the key `expected-size` in the result.

| Engine | `expected-size` in `getGlobalOption` | `expected-etag` in `getGlobalOption` |
|---|---|---|
| Patched, started by the image's entrypoint (which passes `--expected-size=0 --expected-etag=`) | `"0"` | `""` |
| Patched, started without the options on the command line | `"0"` | absent |
| Stock aria2 1.37.0 | absent | absent |

`expected-etag` has no default value, and aria2 only lists options that have a default or were set, so the
presence of `expected-size` is the test. `aria2.getVersion` cannot tell the two apart: both report version
`1.37.0`; only the list of enabled features differs, and that reflects build options, not the patch.

A client can also confirm a single download after adding it: `aria2.getOption` with its GID returns the
`expected-size` and `expected-etag` that were set on the patched engine, and neither key on a stock one.

The engine image's own health probe, `aria2-health`, asks `aria2.getGlobalOption` and passes only when
`expected-size` is listed; `engine/tests/test_image.sh` runs it against the built image and, as a negative
control that must fail, against a running stock aria2.

## What a stock engine does

A stock aria2 refuses the options on the command line: `aria2c --expected-size=1 --version` exits with code
28 and prints `unrecognized option`. The image's entrypoint relies on that, so a stock binary in the image does
not start.

Over JSON-RPC a stock aria2 accepts them silently. Measured: `aria2.addUri` with
`{"expected-size": "1048576", "expected-etag": "\"test-etag\"", "pause": "true"}` returns a GID with no error,
the download is created, and `aria2.getOption` for it lists neither option. Even `"expected-size": "-1"` is
accepted. The guard is then simply absent. A client must therefore check for support before it relies on the
guard, as described above; the answer to `addUri` proves nothing.

## How the inbox relies on it

The inbox (`inbox/media_inbox/rpc.py` and `aria2.py`) checks the engine at three points:

- **Before any work towards a new download**, `aria2.getGlobalOption` must list `expected-size`. A positive
  answer is reused for 60 seconds, so a dispatch does not pay a round trip for it while the health check keeps
  it fresh; a negative or failed answer is never reused. While the answer is negative the driver holds new
  work like a closed egress gate: the source is not probed, no `addUri` is sent, every job stays pending, and
  the log gets `media-inbox: dispatch held (engine-unguarded)` once, then at most once an hour while it lasts.
- **In the health check `aria2`**, the same call, asked afresh every time (the check runs every 30 seconds),
  after `aria2.getVersion`. A negative answer fails the check, so `/healthz` answers `503` with the reason
  `aria2` and the marker `inbox-aria2` appears.
- **For each download.** Every option value is sent as a JSON string, with `"pause": "true"`, so the download
  is created paused. `aria2.getOption` must then return the same `expected-size` (a decimal byte count above 0)
  and, when one was sent, the same `expected-etag`; only then is the download started with `aria2.unpause`.
  Otherwise it is removed unstarted with `aria2.forceRemove` (and `aria2.removeDownloadResult` should a result
  remain), the attempt counts as failed, and the log gets `media-inbox: dispatch failed (download-unguarded)`.
  If the reply to `addUri` or to the start is lost, the next poll finds the download paused under the job's
  dispatch key, checks its `expected-size` again and starts or removes it the same way.

An error answer to `addUri` also counts as a failed attempt, logged as
`media-inbox: dispatch failed (engine-refused)`; after the usual eight attempts the job is `failed` with
`retry-exhausted`. aria2 sends such an answer with HTTP status 400 and a JSON-RPC error object (read from
aria2's `HttpServerBodyCommand.cc`; measured with `expected-size` `"-1"`). The inbox keeps neither its code
nor its message. No answer at all is not counted: the dispatch key is looked up in the engine first, as
before.

Measured on a stock aria2 1.37.0: `aria2.forceRemove` on a paused download that never started removes it from
every list at once, leaving no result to remove.

`tests/integration/pair_test.sh` runs the inbox's own client, driver and health check against the built
engine and against a stock aria2 on a Docker network with no route out. On the patched engine the probe
passes, a download whose size and ETag match completes, and a size one byte off, a different ETag, an ETag
without its quotes and a redirect to the right object are each refused with error code 1 and
`Response outside reservation`. On the stock engine the probe fails, the health check is false, the driver
sends no `addUri`, and the source sees no request.

## Versioning

This is version 1. A change to an option's name, value format or checks gets a new version number here and in
the engine's release notes.
