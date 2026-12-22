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

## What a stock engine does

A stock aria2 refuses the options on the command line: `aria2c --expected-size=1 --version` exits with code
28 and prints `unrecognized option`. The image's entrypoint relies on that, so a stock binary in the image does
not start.

Over JSON-RPC a stock aria2 accepts them silently. Measured: `aria2.addUri` with
`{"expected-size": "1048576", "expected-etag": "\"test-etag\"", "pause": "true"}` returns a GID with no error,
the download is created, and `aria2.getOption` for it lists neither option. Even `"expected-size": "-1"` is
accepted. The guard is then simply absent. A client must therefore check for support before it relies on the
guard, as described above; the answer to `addUri` proves nothing.

## Versioning

This is version 1. A change to an option's name, value format or checks gets a new version number here and in
the engine's release notes.
