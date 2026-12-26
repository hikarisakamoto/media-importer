# media-importer

A small self-hosted service that takes download links from the people in a household, fetches the files
through a guarded download engine, checks them, and places them in a media library folder.

## What it does

- **Queues links a person submits**, from the web page it serves, from a phone's share menu, or from the
  Bash client in `cli/`. Each person or device signs in, or the owner allows a device once and it needs
  no token after that; one owner manages the rest.
- **Fetches them through a guarded aria2.** The inbox vets every destination itself, then hands the
  engine (aria2 with a small patch) the exact size and ETag it may accept. Files held at a cloud download
  provider can be fetched as well, by item and file number, through a private relay.
- **Validates and names the files.** Finished downloads are inventoried without following links, videos
  are checked with `ffprobe`, and names are proposed for the owner to confirm (or accepted automatically
  for a single video, if enabled).
- **Places them in the library folder** by an exclusive link or a verified copy, never replacing an
  existing file. A media server can then read that folder.

## What it does not do

It does not search, scrape, crawl or index anything. It fetches only what a signed-in person submitted.
It reads a stream add-on's playback link for one thing only, the torrent it plays: at most one request
to the link's own host, whose answer is read and never followed, and the link is neither stored nor
logged. It adds nothing to the provider account that the provider does not already hold: the torrent of
such a link is added only when the provider has it cached. It reads no playlists, and does not transcode
or serve media.

## Status

Version 0.1.0 was the first release: the first public import of a service that ran privately before. Each
release publishes the two images, the client archive and the files named in
[docs/releasing.md](docs/releasing.md); [CHANGELOG.md](CHANGELOG.md) lists what changed.

**Outbound fetching needs an egress proof that this repository cannot produce yet.** Both services fetch
nothing until a host component that filters their outbound traffic writes a fresh proof file for each of
them ([how it works](docs/architecture.md#the-two-fetch-paths)). That component is not part of this
repository. Until it is published, a fresh installation starts, serves the page and the API, and reports
`egress` as not ready, but it will not download anything.

## What it needs

- A Linux host with Docker and Docker Compose. The inbox uses Linux-only calls (`renameat2`, `/proc`).
- A TLS reverse proxy in front of the inbox at one fixed IPv4 address; the inbox serves no other peer.
- The host egress-proof writer described above (not yet available).
- A folder for downloads and the library (one file system is best: placement is then a link, not a copy),
  a private state folder, and four secret files.

The [Compose example](examples/compose/README.md) shows both services with their folders, users, networks
and secrets, and lists what it leaves out.

For development: Python 3.14 with the locked requirements and `ffmpeg`; Node.js, `bash`, `curl` and `jq`
for the client and decoder tests; `openssl` for the integration stub's tests.

## Repository layout

| Path | What |
|---|---|
| `inbox/` | The inbox image: the Python package `media_inbox`, its unit tests, `Dockerfile`, locked requirements. |
| `engine/` | The engine image: aria2 built from source with `expected-size-etag-guard.patch`, entry point, health probe, configuration. |
| `cli/` | The Bash client `media` and its tests. |
| `examples/compose/` | A Compose file for the two services, and an example settings file. |
| `docs/` | Architecture, configuration, HTTP interface, invariants, share targets, contracts, upgrading, releasing. |
| `tests/` | Decoder tests and vectors (`js/`, `vectors/`, `reference/`), the browser smoke test (`browser/`), and the stub provider (`integration/`). |
| `scripts/` | The release helper `release.py` and its tests. |
| `.github/` | Continuous integration, the release workflow and Dependabot's configuration. |

## Tests

From the repository root. None of them needs a network connection or a credential.

```sh
# Inbox unit tests (Python 3.14 with inbox/requirements.txt and inbox/requirements-test.txt, and ffmpeg)
(cd inbox && PYTHONDONTWRITEBYTECODE=1 python -m pytest -p no:cacheprovider -q -rs tests)
(cd inbox && python3 -B -m media_inbox --smoke)

# Bash client (bash, curl, jq; Node.js for the stream checks)
python3 -B cli/test_media.py

# Stream decoder, its reference and the stub provider
node tests/js/test-stream.mjs
(cd tests/reference && python3 -B -m unittest test_stream_fields)
(cd tests/integration && python3 -B -m unittest test_stub_provider)

# Release helper
python3 -B -m unittest discover -s scripts
```

`node tests/browser/inbox-browser.mjs` is a phone-width smoke test of the page; it needs a Chromium
binary (`CHROMIUM_BIN` names one) and is not run in CI.

A green run should report no skipped tests outside the image. Inside the inbox image only the tests
that read two files outside `inbox/` skip, each with that reason.

## Build the images

```sh
docker build -t media-inbox inbox/      # runs the inbox unit tests in its test stage first
docker build -t media-engine engine/
engine/tests/test_image.sh media-engine # checks that the built engine accepts its two options
```

The inbox Dockerfile pins its Python base image by digest and takes `VERSION`, `REVISION`, `SOURCE` and
`LICENSES` build arguments for its OCI labels. The engine's build arguments are described in
[engine/README.md](engine/README.md).

## Security model

- **One trusted peer.** The listener serves only the gateway's address; `127.0.0.1` gets the two health
  routes; every other peer is closed before a byte is read.
- **Owner and devices.** The owner signs in with a password; devices use revocable tokens. Cookie sessions
  must send the exact public origin on every change. Tokens and sessions are stored as digests only.
  Optionally (`DEVICE_APPROVAL`) a device needs no token: its first link is held until the owner allows
  it once, and the device is known from then on, with a device's rights and never the owner's.
- **Destination vetting.** Every link and every redirect is parsed, resolved once and accepted only if all
  its addresses are public; the inbox then dials only those addresses.
- **The engine's reservation.** The engine gets the exact size and, when known, the ETag, and aborts a
  transfer that redirects or differs. Provider links never reach it: it fetches a private relay path.
- **No URLs in logs or state.** Direct links are stored encrypted; errors and logs carry fixed codes only.
- **Egress proof.** No outbound request without a fresh proof that the host's filter covers the container.
- **Files.** Downloads are checked without following links; library files are never replaced.

Details: [docs/invariants.md](docs/invariants.md) and [SECURITY.md](SECURITY.md) for reporting a problem.

## Documentation

- [docs/architecture.md](docs/architecture.md): processes, the queue and its states, the pipeline,
  storage.
- [docs/configuration.md](docs/configuration.md): every setting.
- [docs/interface.md](docs/interface.md): every HTTP route, with examples.
- [docs/invariants.md](docs/invariants.md): the rules the code keeps, and their tests.
- [docs/share-targets.md](docs/share-targets.md): sharing links from a phone or a browser.
- [docs/contracts/engine-options.md](docs/contracts/engine-options.md): the engine's two options.
- [docs/contracts/state-read.md](docs/contracts/state-read.md): what a program that reads the inbox's
  database, or publishes its nightly copy while it is stopped, may rely on.
- [docs/upgrading.md](docs/upgrading.md): schema numbers, upgrading, rolling back, checking a copy.
- [docs/releasing.md](docs/releasing.md): how a release is made and verified.
- [cli/README.md](cli/README.md): installing and using the Bash client.
- [engine/README.md](engine/README.md): the engine image.
- [CHANGELOG.md](CHANGELOG.md).

## Licence

The project's own code: see [LICENSE](LICENSE). The engine image is a modified build of aria2: see
[engine/COPYING](engine/COPYING). Third-party software in both images: [NOTICE](NOTICE).

## Third-party services and your responsibility

This project names some third-party software and services only to describe what it works with: aria2
(the download engine), TorBox (a cloud download provider whose API the inbox can use with your own
account), Stremio addons (whose playback links the clients and the inbox can read down to the torrent they play), and media servers such as
Jellyfin (which can read the library folder). It is not affiliated with, endorsed by or supported by any
of them.

The software fetches only what its users submit. You are responsible for what you download with it, and
for complying with the law and with the terms of any service you use.
