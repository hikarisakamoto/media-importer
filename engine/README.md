# Engine image

The download engine of media-importer: [aria2](https://github.com/aria2/aria2) 1.37.0, built from the upstream
release tarball with the OpenSSL TLS backend and one small patch. The inbox drives it over JSON-RPC on port 6800.

## What the patch changes, and why

`expected-size-etag-guard.patch` adds two options, `expected-size` and `expected-etag`. The inbox reserves a
download for one exact object, and the engine must not fetch anything else under that reservation: not a
redirect target, not a different file, not a compressed or chunked variant.

When `expected-size` is not 0, every HTTP response with a status below 400 must be status 200 or 206, carry no
`Link` header, exactly one `Content-Length`, exactly one `Content-Range` on 206 and none on 200, an entity
length equal to `expected-size`, no `Transfer-Encoding` and no `Content-Encoding`; when `expected-etag` is not
empty, it must also carry exactly one `ETag` equal to it. Any other response aborts the download with the message
`Response outside reservation`. Cookies are not stored for such a download. With `expected-size` 0 (the
default) aria2 behaves as upstream. The exact contract for clients is
[`docs/contracts/engine-options.md`](../docs/contracts/engine-options.md).

The entrypoint passes both options on aria2's command line, so a binary without the patch refuses to start
instead of running without the guard. Over JSON-RPC a stock aria2 accepts the options silently and ignores
them, so the image's health check `aria2-health` asks the running engine for its global options and passes
only when `expected-size` is listed; the inbox checks the same before it sends any download.

Other build choices, with reasons, are in the header of the [`Dockerfile`](Dockerfile): OpenSSL instead of
GnuTLS (certificate Extended Key Usage), and BitTorrent, Metalink, XML-RPC and SQLite compiled out.

## Build

```sh
docker build -t media-importer-engine engine/
```

Every input is pinned by a default build argument: the Alpine base image by digest (`ALPINE_VERSION`), the aria2
version (`ARIA2_VERSION`) and the tarball's SHA-256 (`ARIA2_SHA256`). The build fails if the tarball does not
match the checksum. `IMAGE_SOURCE`, `IMAGE_REVISION` and `IMAGE_VERSION` fill the OCI labels of the same name
and are empty by default.

The test [`tests/test_image.sh`](tests/test_image.sh) proves the built image accepts both options and that a
stock aria2 refuses them, and that `aria2-health` passes against the built engine and fails against a running
stock aria2:

```sh
engine/tests/test_image.sh                    # builds engine/ first
engine/tests/test_image.sh my-engine:tag      # tests an image that is already built
```

[`../tests/integration/pair_test.sh`](../tests/integration/pair_test.sh) runs the inbox's own code against
this image and against a stock aria2 on a Docker network with no route out, with a local HTTP source. It
starts `aria2c` directly with the image's configuration instead of through the entrypoint, which would wait
for an egress proof that no test host writes.

## Running it

The entrypoint needs:

- `/config/aria2.conf`: the base configuration. The image carries [`aria2.conf`](aria2.conf) there; a
  deployment may bind-mount its own file over it, read-only.
- `/run/secrets/aria2_rpc_secret`: the RPC secret, exactly 64 hexadecimal characters (for example a Compose
  secret). The entrypoint appends it to a copy of the configuration in `/tmp`, so it never appears on a
  command line. The health check `aria2-health` reads the same file.
- A writable `/tmp`: with a read-only root filesystem, mount a small tmpfs there.
- `/downloads`: the download directory named in the default configuration, writable by the user the container
  runs as.
- `/run/media-egress/aria2`: the egress proof, a one-line file that a host service writes once its outbound
  firewall rules cover this container's network namespace. The directory must be owned by root, not writable by
  group or others, and mounted read-only; the file must be owned by root with mode 0644 and hold
  `<ten-digit epoch seconds> <network namespace inode> <start time of PID 1 in clock ticks>`, at most 30 seconds
  old. The entrypoint checks once a second for up to 60 seconds, then exits with
  `no egress proof for this network namespace`. aria2 does not start without the proof.

No environment variables are required. The image sets no `USER`: run it as an unprivileged user (for example
Compose `user:`); nothing in it needs root. Never publish port 6800; the inbox reaches it on a private network.

## Licence and source

aria2 is free software under the GNU General Public License, version 2 or (at your option) any later version.
Its source files add this exception for OpenSSL, quoted from their headers:

> In addition, as a special exception, the copyright holders give permission to link the code of portions of
> this program with the OpenSSL library under certain conditions as described in each individual source file,
> and distribute linked combinations including the two. You must obey the GNU General Public License in all
> respects for all of the code used other than OpenSSL. If you modify file(s) with this exception, you may
> extend this exception to your version of the file(s), but you are not obligated to do so. If you do not wish
> to do so, delete this exception statement from your version. If you delete this exception statement from all
> source files in the program, then also delete it here.

The patch modifies aria2 and is distributed under the same terms, including that exception. [`COPYING`](COPYING)
is the licence text copied unchanged from the release tarball; the build checks that it still matches. The
image carries `COPYING`, the tarball's `LICENSE.OpenSSL` and the patch in `/usr/local/share/doc/aria2/`.

The exact corresponding source of the aria2 binary in the image is:

1. the upstream tarball
   `https://github.com/aria2/aria2/releases/download/release-1.37.0/aria2-1.37.0.tar.xz`, SHA-256
   `60a420ad7085eb616cb6e2bdf0a7206d68ff3d37fb5a956dc44242eb2f79b66b`;
2. the patch [`expected-size-etag-guard.patch`](expected-size-etag-guard.patch);
3. the [`Dockerfile`](Dockerfile) in this folder, which applies the patch and holds the configure options.

The other software in the image (OpenSSL, c-ares, zlib, libstdc++, CA certificates, BusyBox) is unmodified
Alpine packages under their own licences.
