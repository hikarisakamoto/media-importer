# aria2 1.37.0 built from the upstream release tarball with the OpenSSL TLS backend instead of GnuTLS, plus a
# patch that adds the options expected-size and expected-etag (README.md in this folder).
#
# Why OpenSSL: CVE-2026-8367 (CVE record: aria2c up to 1.37.0 accepts a server certificate with an incorrect
# Extended Key Usage). Upstream fixed it for the GnuTLS backend in pull request aria2/aria2#2356, merged into
# master; 1.37.0 is still the latest release, so no release has the fix. In issue aria2/aria2#2355 the upstream
# author states that OpenSSL does EKU validation by default. Alpine's and Debian's aria2 packages link GnuTLS.
# Recheck all of this when upgrading.
#
# BitTorrent and Metalink are compiled out: the engine only downloads HTTP(S) links. No libxml2 (XML-RPC,
# Metalink) or SQLite (browser cookie import): JSON-RPC is all the inbox uses.
#
# The defaults pin every build input, so `docker build engine/` needs no arguments.
ARG ALPINE_VERSION=3.24@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf

FROM alpine:${ALPINE_VERSION} AS build
ARG ARIA2_VERSION=1.37.0
ARG ARIA2_SHA256=60a420ad7085eb616cb6e2bdf0a7206d68ff3d37fb5a956dc44242eb2f79b66b
RUN apk add --no-cache build-base pkgconf openssl-dev zlib-dev c-ares-dev curl
WORKDIR /src
RUN curl -fsSLo aria2.tar.xz "https://github.com/aria2/aria2/releases/download/release-${ARIA2_VERSION}/aria2-${ARIA2_VERSION}.tar.xz" \
 && echo "${ARIA2_SHA256}  aria2.tar.xz" | sha256sum -c - \
 && tar -xJf aria2.tar.xz --strip-components=1
COPY expected-size-etag-guard.patch .
RUN patch -p1 < expected-size-etag-guard.patch \
 && ./configure --prefix=/usr/local --with-openssl --without-gnutls --without-libssh2 --without-libnettle \
      --without-libgcrypt --without-libxml2 --without-libexpat --without-sqlite3 \
      --disable-bittorrent --disable-metalink --disable-nls \
 && make -j4 && make install-strip
# The image carries the licence texts and the patch. COPYING in this folder must be the tarball's own, byte for byte.
COPY COPYING /tmp/notice/COPYING
RUN cmp COPYING /tmp/notice/COPYING \
 && install -d /out \
 && install -m 0644 COPYING LICENSE.OpenSSL expected-size-etag-guard.patch /out/

FROM alpine:${ALPINE_VERSION}
ARG ARIA2_VERSION=1.37.0
ARG IMAGE_SOURCE=
ARG IMAGE_REVISION=
ARG IMAGE_VERSION=
LABEL org.opencontainers.image.title="media-importer engine" \
      org.opencontainers.image.description="aria2 ${ARIA2_VERSION} with OpenSSL and a patch that refuses HTTP responses outside an expected size and ETag" \
      org.opencontainers.image.licenses="GPL-2.0-or-later" \
      org.opencontainers.image.source="${IMAGE_SOURCE}" \
      org.opencontainers.image.revision="${IMAGE_REVISION}" \
      org.opencontainers.image.version="${IMAGE_VERSION}"
# /config is made first: COPY --chmod would give a directory it creates the file's mode, which non-root users
# cannot enter.
RUN apk add --no-cache libstdc++ openssl zlib c-ares ca-certificates && install -d -m 0755 /config
COPY --from=build /usr/local/bin/aria2c /usr/local/bin/aria2c
COPY --from=build /out/ /usr/local/share/doc/aria2/
COPY --chmod=0755 entrypoint.sh aria2-health /usr/local/bin/
# Default configuration. A deployment may bind-mount its own file over it (read-only); the entrypoint reads
# whichever is at this path.
COPY --chmod=0644 aria2.conf /config/aria2.conf
# No USER: the image runs as the user the deployment sets (for example Compose `user:`), and as root when none is
# set. Nothing in it needs root.
EXPOSE 6800
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
