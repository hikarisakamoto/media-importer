# media: command-line client for the media inbox

`media` is a Bash client for the media inbox HTTP API (`/api/v1`). It queues downloads, shows and controls
jobs, and changes the transfer limits and the import hold. It talks to one inbox, over https, with a device
token or, for owner-only actions, with the owner password.

`install.sh` installs it. `test_media.py` tests both offline, with stubs for `curl` and `jq`.

## Requirements

- Linux with bash, GNU coreutils (`realpath`, `stat -c`), `curl` and `jq`.
- Node.js, only for `mimport` and the local check `media add --stream -`. Both run the decoder `stream.js`
  (`inbox/media_inbox/stream.js` in this repository), the same file the inbox page uses.
- `column` is used for `media list` when it is there.

The client and `install.sh` were tested with bash 5.3 only.

## Install

From a checkout of the repository:

```bash
cli/install.sh                   # into ~/.local
PREFIX=/opt/media cli/install.sh # into another folder you can write to
```

It installs:

- `PREFIX/bin/media`, and the links `mimport`, `media-add`, `media-status`, `media-list`, `media-show`,
  `media-pause`, `media-resume`, `media-retry`, `media-cancel`, `media-fix`, `media-release`, `media-limits`
  and `media-imports` next to it. The name of the link picks the command: `media-add ...` is `media add ...`.
- `PREFIX/lib/media-inbox/stream.js`, the decoder.
- `PREFIX/lib/media-inbox/installed`, the list of what it installed and of the folders it created.

Run it again to update. It needs no network and no root. If a file it did not install is in the way, it stops
before changing anything; `--force` replaces such files.

To remove the client:

```bash
cli/install.sh --uninstall       # with the same PREFIX as the install
```

This removes only what the list names, and the folders it created if they are empty.

### Where the client finds stream.js

The first readable file wins:

1. `MEDIA_INBOX_STREAM_JS`, if set. If it is set and cannot be read, the client stops; it does not look further.
2. `../lib/media-inbox/stream.js`, from the folder of the real `media` file (links are followed). This is where
   `install.sh` puts it.
3. `stream.js` in the same folder as `media`.
4. `../inbox/media_inbox/stream.js`, which is where it is when you run `cli/media` from a checkout.

If none is found, or Node.js is missing, `mimport` and `media add --stream -` exit 2 and send nothing.

## Configuration

Each setting comes from the environment first, then from the config file. There is no default inbox URL.

| Environment | Config key | Default | Meaning |
|---|---|---|---|
| `MEDIA_INBOX_URL` | `url` | none: required | The inbox origin: `https://host[:port]`, no path. |
| `MEDIA_INBOX_TOKEN_FILE` | `token_file` | `~/.config/media-inbox/token` | The file that holds a device token. |
| `MEDIA_INBOX_CA` | `cacert` | the system store | A CA certificate file to trust for the inbox. |
| `MEDIA_INBOX_CONFIG` | | `~/.config/media-inbox/config` | Another config file. |
| `MEDIA_INBOX_STREAM_JS` | | see above | The decoder `stream.js`. |

With no inbox URL set, every command that talks to the inbox prints one line naming `MEDIA_INBOX_URL` and `url=`,
exits 2 and sends nothing.

Plain `http://` is accepted only for `127.0.0.1` and `[::1]`, for a local test server. Certificate checks are
never turned off.

The config file:

- holds `key=value` lines, without quotes. Blank lines and lines starting with `#` are skipped. Each key may
  appear once; an unknown key is an error.
- must be a regular file that you own and that no one else can write.
- may start `token_file` and `cacert` values with `~/` for your home folder.

```ini
# ~/.config/media-inbox/config
url=https://media.example.test
token_file=~/.config/media-inbox/token
```

The token file holds one device token on one line. It must be a regular file that you own, with mode 600 (or
400). Create a device on the inbox page, then save its token there:

```bash
install -d -m 700 ~/.config/media-inbox
(umask 077; cat > ~/.config/media-inbox/token)   # paste the token, press Enter, then Ctrl-D
```

The token reaches `curl` as a header on a file descriptor, never on a command line or in the environment.

### Owner actions

`fix`, `release`, changing `limits` and `imports` need the owner. Put `--owner` first:

```bash
media --owner limits -m 200
media-fix --owner 01JF3ZK8Q2M4N6P8R0S2T4V6W8 --confirm
```

The client asks for the owner password on the terminal without showing it (stdin must be a terminal), signs in
over https for this one call, and signs out when it ends, also after an error or Ctrl-C. It does not read the token file then. With a
device token, these actions get HTTP 403 (exit 4).

## Commands

`ID` is a job ID (26 characters, as `media list` shows them). Every example assumes `url=https://media.example.test`.

`media add [-c CATEGORY] [-t TITLE] URL | torbox:ITEM[/FILE] | -` queues one download. `CATEGORY` is
`movie`, `series`, `anime`, `documentary`, `video` or `auto` (the default). `-t` gives a title hint. With `-`,
the URL is read from stdin or a hidden prompt, so a link with a key in it stays out of the shell history and
the process list. A stream link is refused here: one on a
Stremio or ElfHosted host (`stremio.com`, `strem.fun`, `elfhosted.com`), or with a path segment such as
`playback`, `resolve`, `stream` or `play`. Use `--stream` or `mimport` for those.

```bash
media-add -c movie https://example.org/files/film.mkv
```

`mimport [LINK | -]` takes one playback link copied in Stremio ("Copy video download link" or "Copy stream
link") and queues the file it plays. The link never leaves this machine; what the inbox gets is numbers and
digests. Without an argument it asks with a hidden prompt, or reads stdin. It works in this order:

1. A link of the form `https://aiostreams.elfhosted.com/playback/.../elfmagic/<filename>` carries a file
   name. `mimport` computes the SHA-256 of that name locally (Node.js), asks the inbox for the files of the
   latest 50 TorBox items, and queues the one file whose name matches.
2. Otherwise it reads the torrent the link plays: its info hash, from the link itself or, for an https link
   with a `playback` path segment that holds none, from the address the link's host redirects to. That
   host is asked **once, by this machine**, with `curl`: no token, no cookie, and the redirect is read, not
   followed. The inbox then gets the hash, with the digest of the file name and the season and episode
   when the redirect names them, finds the torrent in the TorBox account (or adds it there if TorBox
   already holds it) and queues it. When the link does not settle which file of a pack is meant, the job
   waits for the owner to choose the file on the inbox page.

If the link names no torrent, nothing is sent to the inbox.

```bash
mimport                          # paste at the hidden prompt
wl-paste --no-newline | mimport  # or pipe it from the clipboard
```

`media add --stream -` reads a stream link from stdin or a hidden prompt and prints what it can tell locally:
`item`, `index` and `size` numbers, or nothing. Nothing is sent. To queue the file, look up its numeric item and
file IDs in TorBox and run `media add torbox:ITEM/FILE`; an index is not a file ID.

```bash
media add --stream -
media-add torbox:12345/3
```

`media status` shows the job counts, the import hold, the transfer limits and the admission limits.

```bash
media-status
```

`media list [STATE | --state STATE] [-n 1..100]` lists jobs (50 by default): ID, state, category, provider,
progress and the reason for review or the last error.

```bash
media-list review
```

`media show ID` prints one job with its events as JSON.

```bash
media-show 01JF3ZK8Q2M4N6P8R0S2T4V6W8
```

`media pause|resume|retry ID` and `media cancel [-k] ID` control a job. `cancel --keep` leaves the partial file
in review.

```bash
media-cancel --keep 01JF3ZK8Q2M4N6P8R0S2T4V6W8
```

`media fix ID --confirm`, or `media fix ID --movie TITLE [--year Y]`, or
`media fix ID --series TITLE --season S --episode E` accepts the proposed names or gives the right ones (owner).
Short forms: `-n TITLE -y YEAR -s SEASON -e EPISODE -T TYPE`.

```bash
media --owner fix 01JF3ZK8Q2M4N6P8R0S2T4V6W8 --movie "Tears of Steel" --year 2012
```

`media release ID` moves a quarantined job to review, after you have inspected it (owner).

```bash
media --owner release 01JF3ZK8Q2M4N6P8R0S2T4V6W8
```

`media limits [-j 1..10] [-m 0..10000]` shows the limits, or sets the number of transfers at once and the
download rate in Mbit/s (0 is unlimited). A value not given keeps its saved value. Showing works with a device
token; changing needs the owner.

```bash
media --owner limits -j 2 -m 200
```

`media imports pause [--migration] | resume | status` holds or resumes imports into the library (owner, except
`status`). After `pause`, repeat it until no active job is shown.

```bash
media --owner imports pause
```

`media help` prints the usage.

## Exit status

| Code | Meaning |
|---|---|
| 0 | Done. |
| 2 | Usage or configuration error; nothing was sent. |
| 3 | No HTTP answer (DNS, connection, TLS, timeout). |
| 4 | HTTP 401 or 403. |
| 5 | HTTP 409. |
| 6 | HTTP 400, 413 or 422. |
| 7 | Any other answer. |

On an HTTP error the server's JSON object is printed on stdout as one ASCII line, and one summary line goes to
stderr.

## Tests

```bash
python3 -B cli/test_media.py
```

They need bash and jq; the stream and install tests also need Node.js. Nothing opens a connection.
