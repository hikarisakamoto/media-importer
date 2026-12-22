#!/usr/bin/env python3
"""Stub provider: a counted HTTP(S) download source with a mock resolver, for integration tests.

Every resolve returns a fresh tokened download URL that expires after `--ttl` seconds (60 by
default). Downloads support HEAD, single byte ranges, strong validators (ETag, If-Range,
If-Match), redirect chains, delays and throttling. Fixture IDs select failure modes: ignored
Range, changed identity, forced 403/404/410/429 and hostile filenames. Per-object counters
(resolves, requests, statuses, body bytes) add up across refreshed URLs and can be reset per
scope; `scoped` is a throttled source counted in a scope of its own, so it can be reset alone.

Only counters are ever printed: no tokens, URLs, keys or request lines. The listener binds
127.0.0.1 unless `--bind` says otherwise. Standard library only (openssl only for
`--self-signed`).

    python3 stub_provider.py [--port 8443] [--self-signed] [--ttl 60] [--file ID=PATH ...]
    GET  /resolve/<id>              -> {"success": true, "data": "<url>", "expires_in": ttl}
    GET  /dl/<id>/<token>           -> the object (HEAD, Range)
    GET  /_counters, POST /_reset?scope=<scope>   (loopback clients only)
"""

import argparse
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlsplit

CHUNK = 64 * 1024
DEFAULT_SIZE = 1024 * 1024
HOST_HEADER = re.compile(r"([A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(:\d{1,5})?")
RANGE = re.compile(r"bytes=(\d*)-(\d*)")
HOSTILE = ('attachment; filename="../../etc/passwd.mkv"; '
           "filename*=UTF-8''" + quote("..%2F" + "‮" + "vkm.exe" + "x" * 300, safe=""))


@dataclass
class Fixture:
    size: int = DEFAULT_SIZE
    scope: str = "default"
    expired_status: int = 403      # what a reconnect with an expired token gets: 403 or 410
    status: int | None = None      # forced status for every download (403, 404, 410, 429)
    retry_after: int = 7           # with status 429
    ignore_range: bool = False     # always 200 with the full body
    changes: bool = False          # each refresh after the first serves new content (new ETag)
    hostile: bool = False          # hostile Content-Disposition
    delay: float = 0.0             # seconds before the response starts
    rate: int = 0                  # body bytes per second, 0 = unthrottled
    redirects: int = 0             # 302 hops before the download URL
    path: str | None = None        # serve a local file instead of synthetic bytes


def catalogue(size: int = DEFAULT_SIZE, rate: int = 512 * 1024) -> dict[str, Fixture]:
    return {
        "alpha": Fixture(size),
        "delta": Fixture(size, expired_status=410),
        "beta": Fixture(size, ignore_range=True),
        "gamma": Fixture(size, changes=True),
        "e403": Fixture(size, status=403),
        "e404": Fixture(size, status=404),
        "e410": Fixture(size, status=410),
        "e429": Fixture(size, status=429),
        "hostile": Fixture(size, hostile=True),
        "slow": Fixture(size, delay=1.0, rate=rate),
        "hops": Fixture(size, redirects=2),
        "scoped": Fixture(size, scope="scoped", rate=rate),
    }


def synthetic(seed: bytes, start: int, end: int):
    """Deterministic bytes [start, end) for a seed, with random access by 64 KiB block."""
    block = start // CHUNK
    while start < end:
        data = hashlib.shake_256(seed + block.to_bytes(8, "big")).digest(CHUNK)
        low, high = start - block * CHUNK, min(CHUNK, end - block * CHUNK)
        yield data[low:high]
        start += high - low
        block += 1


def content(object_id: str, version: int, size: int) -> bytes:
    """The whole synthetic object, for tests."""
    return b"".join(synthetic(f"{object_id}:{version}".encode(), 0, size))


class Clock:
    def now(self) -> float:
        return time.monotonic()


class FakeClock(Clock):
    def __init__(self, start: float = 1000.0):
        self.value = start

    def now(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


@dataclass
class Token:
    object_id: str
    issued: float
    version: int


@dataclass
class Counts:
    resolves: int = 0
    requests: int = 0
    bytes: int = 0
    status: Counter = field(default_factory=Counter)


class Provider:
    def __init__(self, objects=None, *, ttl: float = 60.0, clock: Clock | None = None, key: str | None = None):
        self.objects = dict(catalogue() if objects is None else objects)
        self.ttl, self.clock, self.key = ttl, clock or Clock(), key
        self.tokens: dict[str, Token] = {}
        self.versions = {oid: 0 for oid in self.objects}
        self.resolved: set[str] = set()
        self.counts = {oid: Counts() for oid in self.objects}
        self.lock = threading.Lock()

    def resolve(self, object_id: str) -> str:
        with self.lock:
            fixture = self.objects[object_id]
            if fixture.changes and object_id in self.resolved:
                self.versions[object_id] += 1
            self.resolved.add(object_id)
            token = secrets.token_urlsafe(24)
            self.tokens[token] = Token(object_id, self.clock.now(), self.versions[object_id])
            self.counts[object_id].resolves += 1
        prefix = f"/hop/{fixture.redirects}" if fixture.redirects else "/dl"
        return f"{prefix}/{quote(object_id)}/{token}"

    def token(self, object_id: str, token: str) -> Token | None:
        with self.lock:
            found = self.tokens.get(token)
        return found if found is not None and found.object_id == object_id else None

    def expired(self, token: Token) -> bool:
        return self.clock.now() - token.issued >= self.ttl

    def count(self, object_id: str, status: int | None = None, sent: int = 0, request: bool = False) -> None:
        with self.lock:
            counts = self.counts[object_id]
            counts.requests += request
            counts.bytes += sent
            if status is not None:
                counts.status[str(status)] += 1

    def snapshot(self) -> dict:
        with self.lock:
            return {oid: {"scope": self.objects[oid].scope, "resolves": c.resolves, "requests": c.requests,
                          "bytes": c.bytes, "status": dict(sorted(c.status.items()))}
                    for oid, c in sorted(self.counts.items())}

    def reset(self, scope: str | None = None) -> None:
        with self.lock:
            for oid, fixture in self.objects.items():
                if scope is None or fixture.scope == scope:
                    self.counts[oid] = Counts()

    def authorised(self, header: str | None) -> bool:
        if self.key is None:
            return True
        expected = f"Bearer {self.key}".encode()
        return header is not None and hmac.compare_digest(header.encode(), expected)

    @staticmethod
    def control_allowed(client: str) -> bool:
        try:
            return ipaddress.ip_address(client).is_loopback
        except ValueError:
            return False


def parse_range(header: str | None, size: int):
    """None: serve everything. "unsatisfiable": 416. Otherwise (start, end) inclusive."""
    if header is None:
        return None
    match = RANGE.fullmatch(header.strip())
    if not match or not (match[1] or match[2]):
        return None  # malformed or multiple ranges: ignored, as RFC 9110 allows
    if match[1]:
        start = int(match[1])
        if start >= size:
            return "unsatisfiable"
        end = min(int(match[2]), size - 1) if match[2] else size - 1
        return (start, end) if end >= start else None
    suffix = int(match[2])
    if suffix == 0:
        return "unsatisfiable"
    return max(0, size - suffix), size - 1


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "stub-provider"
    sys_version = ""

    def log_message(self, *args):  # counters only: no request lines, tokens or URLs
        pass

    def do_GET(self):
        self.route(head=False)

    def do_HEAD(self):
        self.route(head=True)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(min(length, 65536))
        parts = urlsplit(self.path)
        if parts.path == "/_reset" and self.control():
            self.server.provider.reset(parse_qs(parts.query).get("scope", [None])[0])
            self.empty(204)
        elif parts.path != "/_reset":
            self.empty(404)

    def route(self, head: bool) -> None:
        parts = urlsplit(self.path)
        segments = [unquote(s) for s in parts.path.split("/")[1:]]
        try:
            if len(segments) == 2 and segments[0] == "resolve":
                self.resolve(segments[1], head)
            elif len(segments) == 3 and segments[0] == "dl":
                self.download(segments[1], segments[2], head)
            elif len(segments) == 4 and segments[0] == "hop" and segments[1].isdecimal():
                self.hop(int(segments[1]), segments[2], segments[3], head)
            elif segments == ["_counters"]:
                if self.control():
                    self.json(200, self.server.provider.snapshot(), head)
            else:
                self.empty(404)
        except (BrokenPipeError, ConnectionResetError, ssl.SSLError, TimeoutError):
            self.close_connection = True

    # Responses

    def empty(self, status: int, headers: dict | None = None) -> None:
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def json(self, status: int, body, head: bool) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if not head:
            self.wfile.write(data)

    def control(self) -> bool:
        if self.server.provider.control_allowed(self.client_address[0]):
            return True
        self.empty(403)
        return False

    def base(self) -> str:
        host = self.headers.get("Host", "")
        if not HOST_HEADER.fullmatch(host):
            host = "%s:%d" % self.server.server_address[:2]
        return f"{self.server.scheme}://{host}"

    # Routes

    def resolve(self, object_id: str, head: bool) -> None:
        provider = self.server.provider
        if object_id not in provider.objects:
            return self.empty(404)
        if not provider.authorised(self.headers.get("Authorization")):
            return self.empty(401)
        url = self.base() + provider.resolve(object_id)
        self.json(200, {"success": True, "data": url, "expires_in": provider.ttl}, head)

    def check(self, object_id: str, token: str) -> tuple[int | None, Token | None]:
        provider = self.server.provider
        found = provider.token(object_id, token)
        if found is None:
            return 404, None
        fixture = provider.objects[object_id]
        if provider.expired(found):
            return fixture.expired_status, found
        if fixture.status:
            return fixture.status, found
        return None, found

    def hop(self, hops: int, object_id: str, token: str, head: bool) -> None:
        provider = self.server.provider
        if object_id not in provider.objects:
            return self.empty(404)
        provider.count(object_id, request=True)
        status, _ = self.check(object_id, token)
        if status is not None:
            provider.count(object_id, status)
            return self.empty(status)
        target = f"/hop/{hops - 1}" if hops > 1 else "/dl"
        provider.count(object_id, 302)
        self.empty(302, {"Location": f"{self.base()}{target}/{quote(object_id)}/{token}"})

    def download(self, object_id: str, token: str, head: bool) -> None:
        provider = self.server.provider
        if object_id not in provider.objects:
            return self.empty(404)
        fixture = provider.objects[object_id]
        provider.count(object_id, request=True)
        status, found = self.check(object_id, token)
        if fixture.delay:
            time.sleep(fixture.delay)
        if status is not None:
            provider.count(object_id, status)
            extra = {"Retry-After": str(fixture.retry_after)} if status == 429 else {}
            return self.empty(status, extra)

        if fixture.path:
            fd = os.open(fixture.path, os.O_RDONLY | os.O_CLOEXEC)
            info = os.fstat(fd)
            size = info.st_size
            identity = f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}"
            modified = info.st_mtime
        else:
            fd, size = None, fixture.size
            identity = f"{object_id}:{found.version}:{size}"
            modified = 1_700_000_000 + found.version * 86400
        try:
            etag = '"' + hashlib.sha256(identity.encode()).hexdigest()[:32] + '"'
            if_match = self.headers.get("If-Match")
            if if_match is not None and if_match.strip() not in ("*", etag):
                provider.count(object_id, 412)
                return self.empty(412, {"ETag": etag})
            wanted = None if fixture.ignore_range else parse_range(self.headers.get("Range"), size)
            if_range = self.headers.get("If-Range")
            if wanted is not None and if_range is not None and if_range.strip() != etag:
                wanted = None  # the client's copy is a different object: send it all
            if wanted == "unsatisfiable":
                provider.count(object_id, 416)
                return self.empty(416, {"Content-Range": f"bytes */{size}", "ETag": etag})

            start, end = wanted if wanted else (0, size - 1)
            status = 206 if wanted else 200
            self.send_response(status)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("ETag", etag)
            self.send_header("Last-Modified", formatdate(modified, usegmt=True))
            if not fixture.ignore_range:
                self.send_header("Accept-Ranges", "bytes")
            if wanted:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            if fixture.hostile:
                self.send_header("Content-Disposition", HOSTILE)
            self.end_headers()
            provider.count(object_id, status)
            if head:
                return
            chunks = (self.read_file(fd, start, end + 1) if fd is not None
                      else synthetic(f"{object_id}:{found.version}".encode(), start, end + 1))
            for chunk in chunks:
                if fixture.rate:
                    for offset in range(0, len(chunk), max(1, fixture.rate // 10)):
                        piece = chunk[offset:offset + max(1, fixture.rate // 10)]
                        self.wfile.write(piece)
                        provider.count(object_id, sent=len(piece))
                        time.sleep(len(piece) / fixture.rate)
                else:
                    self.wfile.write(chunk)
                    provider.count(object_id, sent=len(chunk))
        finally:
            if fd is not None:
                os.close(fd)

    @staticmethod
    def read_file(fd: int, start: int, end: int):
        while start < end:
            data = os.pread(fd, min(CHUNK, end - start), start)
            if not data:
                return
            yield data
            start += len(data)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, provider: Provider, host: str = "127.0.0.1", port: int = 0,
                 tls: ssl.SSLContext | None = None):
        self.provider, self.tls = provider, tls
        self.scheme = "https" if tls else "http"
        super().__init__((host, port), Handler)

    def get_request(self):
        sock, address = super().get_request()
        if self.tls:  # handshake later, in the handler thread
            sock = self.tls.wrap_socket(sock, server_side=True, do_handshake_on_connect=False)
        return sock, address

    def handle_error(self, request, client_address):  # no tracebacks with paths or tokens
        pass

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        return f"{self.scheme}://{host}:{port}"


def self_signed(directory: str) -> tuple[str, str]:
    """A throwaway certificate for 127.0.0.1 and localhost (needs the openssl command)."""
    cert, key = os.path.join(directory, "cert.pem"), os.path.join(directory, "key.pem")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=stub-provider", "-addext", "subjectAltName=IP:127.0.0.1,DNS:localhost",
                    "-keyout", key, "-out", cert], check=True, capture_output=True, timeout=60)
    os.chmod(key, 0o600)
    return cert, key


def tls_context(cert: str, key: str) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(cert, key)
    return context


def arguments(argv=None):
    parser = argparse.ArgumentParser(description="Stub provider (counters only).", allow_abbrev=False)
    parser.add_argument("--bind", default="127.0.0.1", help="listen address (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=0, help="port (default: any free port)")
    parser.add_argument("--ttl", type=float, default=60.0, help="token lifetime in seconds (default 60)")
    parser.add_argument("--size", type=int, default=64 * 1024 * 1024, help="synthetic object size in bytes")
    parser.add_argument("--rate", type=int, default=2 * 1024 * 1024, help="bytes/s for slow and scoped")
    parser.add_argument("--file", action="append", default=[], metavar="ID=PATH", help="serve a local file")
    parser.add_argument("--key-file", help="require 'Authorization: Bearer <key>' on /resolve")
    tls = parser.add_mutually_exclusive_group()
    tls.add_argument("--self-signed", action="store_true", help="HTTPS with a throwaway certificate")
    tls.add_argument("--tls", nargs=2, metavar=("CERT", "KEY"), help="HTTPS with this certificate")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = arguments(argv)
    objects = catalogue(args.size, args.rate)
    for item in args.file:
        name, _, path = item.partition("=")
        if not name or not os.path.isfile(path):
            print(f"stub-provider: invalid --file {name or '?'}", file=sys.stderr)
            return 2
        objects[name] = Fixture(scope="files", path=path)
    key = None
    if args.key_file:
        with open(args.key_file) as stream:
            key = stream.read().strip()
    workdir = None
    context = None
    if args.self_signed:
        workdir = tempfile.mkdtemp(prefix="stub-provider-")
        cert, private = self_signed(workdir)
        context = tls_context(cert, private)
        print(f"stub-provider: trust {cert}", flush=True)
    elif args.tls:
        context = tls_context(*args.tls)

    server = Server(Provider(objects, ttl=args.ttl, key=key), args.bind, args.port, context)
    stop = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    print(f"stub-provider: listening on {server.url} objects={','.join(sorted(objects))}", flush=True)
    try:
        stop.wait()
    finally:
        server.shutdown()
        server.server_close()
        print(json.dumps(server.provider.snapshot(), sort_keys=True), flush=True)
        if workdir:
            shutil.rmtree(workdir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
