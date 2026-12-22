# Offline stream field viewer

`stream_fields.py` shows which known fields a copied Stremio stream link carries, without printing any of them.
It is the reference decoder: the shared decoder `inbox/media_inbox/stream.js` follows it and is tested against
the same vectors. It never opens a connection, resolves a name, writes a file, or prints the link or anything
decoded from it. It reads the link from **stdin only**: a link given as an argument is refused, so it never
reaches shell history or the process list.

A copied link can carry the owner's provider credentials. Do not paste one into a chat, an issue, a notes file or
a command line.

## Run it offline

From `tests/reference/`, cut the network first, then paste:

```bash
# Option 1: a user and network namespace without root (needs unprivileged user namespaces)
unshare --user --net python3 -I stream_fields.py

# Option 2: a throwaway container with no network; use the reviewed Python image digest
docker run --rm -i --network none -v "$PWD":/t:ro "$PYTHON_IMAGE" python -I /t/stream_fields.py
```

Paste the link, press Enter, then Ctrl-D. To read the clipboard instead of pasting:
`wl-paste --no-newline | unshare --user --net python3 -I stream_fields.py`. Afterwards clear the clipboard
(`wl-copy --clear`), and remove the entry from any clipboard history manager.

Never type `echo '<link>' | …`: that puts the link in shell history.

## Read the result

One JSON line, for example:

```json
{"error": null, "fields": {"credential": "present", "filename": "present", "hash": "present", "index": "present", "metadata_id": "present", "service_item": "absent", "size": "present"}, "inner": "aiostreams-playback", "public_instance": false, "selection": "hints", "shape": "stremio-player"}
```

- **`shape`** is the outer form: `stremio-player` (`web.stremio.com/#/player/…`), `inline-json`,
  `aiostreams-playback`, `torrentio-resolve`, `comet-playback`, `proxy`, `local-streaming-server`, `magnet`,
  `stremio-deeplink` or `unknown`. `inner` is the form of the URL inside a player link or inline JSON. Wrappers
  are read one level deep only.
- **`fields`**: each is `present`, `absent` or `invalid` (present but not the expected form, for example a hash
  that is not 40 hex or 32 base32 characters). `credential` means a path or query segment that carries an account
  secret. It is never decoded (Comet's configuration, for example, stays unread).
- **`public_instance`**: the host is a public addon instance (ElfHosted, Torrentio, Stremio). Such links are
  decoded offline only, never fetched: nothing here contacts a public addon instance.
- **`selection`**:
  - `hints`: a valid torrent hash plus a file index, or a provider item id. These are hints, not a guaranteed
    TorBox item and file pair: confirm the file in the TorBox list.
  - `manual`: pick the file in the TorBox list, or enter `torbox:<item>/<file>`. This covers opaque cache keys,
    proxy links, unknown URLs, and a hash without an index (a pack: never submit a hash alone for one episode).
  - `reject`: the input failed closed and nothing decoded was printed. `error` gives the reason:
    `empty`, `too-long` (over 8192 characters), `multiline`, `characters`, `encoding`, `scheme`, `url`, `shape`,
    `base64`, `zlib`, `oversize` (more than 16 KiB after decoding, or more than 256 JSON items), `depth` (JSON
    nested more than 8 levels), `json`, `nested` (a wrapper inside a wrapper) or `internal`.

The exit status is 0 for `hints` and `manual`, 1 for `reject`, and 2 for wrong usage.

An opaque playback URL with a trailing filename still counts as `manual`.
The inbox page can compare a digest of that filename locally with the names it already has.
The CLI report never prints the filename or digest.

## Test vectors

`tests/vectors/stream_vectors.json` holds 34 synthetic vectors, every value invented. Each has `id`, `description`, `input`,
`expect` (the expected result keys and field states) and `forbidden` (substrings, always including the raw input,
that must never appear in any output). The tests of `stream.js` (Node.js, the browser test and the command-line
client) read the same file.

```bash
python3 -I stream_fields.py --check ../vectors/stream_vectors.json   # prints only counts and failed ids
python3 -B -m unittest test_stream_fields -v                         # from tests/reference
```

The tests replace every network entry point with a counter that must stay at zero. They also check that the
module imports nothing that can reach a network, run the command line over stdin in an empty folder (no files
appear), refuse a link given as an argument, and fuzz 600 mutated inputs for crashes or leaks.

## Limits

- The shapes come from reading client and addon source code, not from real links. A real link may have a shape
  these vectors do not cover.
- Hints never submit anything. Sending a confirmed identifier to the inbox is the client's job
  (`media-add torbox:ITEM/FILE`).
