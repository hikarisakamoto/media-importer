"""Private handoff of vetted TorBox downloads to aria2 on loopback or the RPC bridge."""

import hashlib
import http.client
import ipaddress
import math
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import egress, security
from .direct import HTTP_DATE
from .settings import ConfigError


def plain(fields):
    """Whether a reply's body is the object's own bytes: no Transfer-Encoding, and no Content-Encoding
    other than a single `identity`. That value names no coding at all, and one of the provider's file
    hosts sends it. The engine is never shown the field: the relay writes its own reply headers."""
    codings = fields.get_all("Content-Encoding") or []
    return "Transfer-Encoding" not in fields and (
        not codings or [coding.strip().lower() for coding in codings] == ["identity"])


def surrogate(size, modified):
    """The tag the engine is given for an upstream that sends no ETag: a strong tag made from the
    object's length and its Last-Modified date, so it changes when either does. The relay checks the
    date on every upstream reply; the engine checks this tag on every reply of the relay."""
    return '"lm-' + hashlib.sha256(f"{size}:{modified}".encode()).hexdigest()[:40] + '"'


class Relay(ThreadingHTTPServer):
    bind_address = ("127.0.0.1", 0)

    def __init__(self, clock):
        self.clock = clock
        self.lock = threading.Lock()
        self.grants = {}
        self.slots = threading.BoundedSemaphore(4)
        super().__init__(self.bind_address, Handler)

    def __enter__(self):
        self.thread = threading.Thread(target=self.serve_forever, args=(0.05,), daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *exc):
        with self.lock:
            self.grants.clear()
        self.shutdown()
        self.thread.join()
        self.server_close()

    def issue(self, jid, vetted, size, etag, deadline, modified=None):
        """Grant one transfer a private URL. `etag` is what the engine sees and checks. With
        `modified` None it is also the upstream's own ETag, asked for with If-Match and required on
        every upstream reply. With `modified` set the upstream has no ETag: `etag` must be
        `surrogate(size, modified)`, and every upstream reply must carry that Last-Modified date."""
        dest = vetted.destination
        if (not vetted.addresses or dest.scheme != "https" or dest.port != 443
                or security.parse(dest.url, security.Policy()) != dest):
            raise ValueError("invalid upstream")
        for address in vetted.addresses:
            security.check_address(address)
        path = self._grant(jid, vetted, size, etag, deadline, modified)
        local = security.Destination("http", self.bind_address[0], self.server_port, path)
        return security.Vetted(local, (ipaddress.ip_address(local.host),))

    def _grant(self, jid, upstream, size, etag, deadline, modified=None):
        if (type(size) is not int or not 0 < size < 2**63
                or not math.isfinite(deadline) or deadline <= self.clock()
                or not re.fullmatch(r'"[!#-~]{1,256}"', etag or "")):
            raise ValueError("invalid grant")
        if modified is not None and (not isinstance(modified, str) or not HTTP_DATE.fullmatch(modified)
                                     or etag != surrogate(size, modified)):
            raise ValueError("invalid grant")
        path = "/" + secrets.token_urlsafe(32)
        with self.lock:
            now = self.clock()
            self.grants = {k: g for k, g in self.grants.items() if now < g[-1]}
            # The deadline stays last: retain() and current() read it as g[-1].
            self.grants[jid] = (path, upstream, size, etag, modified, deadline)
        return path

    def connect(self, upstream):
        return security.connection(upstream), upstream.destination.target

    def retain(self, jobs):
        with self.lock:
            now = self.clock()
            self.grants = {k: g for k, g in self.grants.items() if k in jobs and now < g[-1]}

    def current(self, path):
        with self.lock:
            return next((g for g in self.grants.values()
                         if g[0] == path and self.clock() < g[-1]), None)

    def handle_error(self, request, client_address):
        pass  # never dump a request or an upstream exception

    def ready(self):
        return True


class BridgeRelay(Relay):
    """Listens on `bind` (RELAY_BIND, the inbox's address on the bridge it shares with the engine)
    and serves only `peer` (RELAY_PEER, the engine). Never a gateway or published port."""
    PORT = 6801

    def __init__(self, clock, bind, peer, port=PORT):
        if bind is None:
            raise ConfigError("RELAY_BIND")
        if peer is None:
            raise ConfigError("RELAY_PEER")
        self.bind_address, self.peer = (bind, port), peer
        super().__init__(clock)

    def verify_request(self, request, client_address):
        return client_address[0] == self.peer

    def ready(self):
        if egress.enforced():
            return True
        self.retain(set())
        return False

    def retain(self, jobs):
        # A worker tick that observes revoked leases invalidates idle grants too.
        if jobs and not egress.leases_valid():
            jobs = set()
        super().retain(jobs)

    def issue(self, *args, **kwargs):
        if not self.ready():
            raise PermissionError("relay unavailable")
        return super().issue(*args, **kwargs)


class Handler(BaseHTTPRequestHandler):
    timeout = 5

    def log_message(self, *args):
        pass

    def send_error(self, code, *args, **kwargs):
        self.send_response_only(code)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        grant = self.server.current(self.path)
        if not grant or not self.requestline.startswith("GET " + grant[0] + " "):
            return self.send_error(403)
        if not self.server.slots.acquire(False):
            return self.send_error(503)
        try:
            if not self.server.ready() or self.server.current(self.path) is not grant:
                return self.send_error(403)
            self.stream(grant)
        finally:
            self.server.slots.release()

    def stream(self, grant):
        _, upstream, size, tag, modified, _ = grant
        ranges = self.headers.get_all("Range", [])
        start, end = 0, size - 1
        # The upstream's validator: its ETag, or its Last-Modified date when it sends no ETag. What
        # counts is the reply's own field, checked below. A date goes out with no precondition:
        # servers compare one in their own ways, and a refusal there would say nothing more.
        headers = {"If-Match": tag} if modified is None else {}
        if ranges:
            match = re.fullmatch(r"bytes=([0-9]{1,19})-([0-9]{0,19})", ranges[0])
            if len(ranges) != 1 or not match:
                return self.send_error(416)
            start, end = int(match[1]), int(match[2] or end)
            if not 0 <= start <= end < size:
                return self.send_error(416)
            headers["Range"] = f"bytes={start}-{end}"
        remaining = end - start + 1
        status = 206 if ranges else 200
        expected = {"Content-Length": str(remaining), "ETag": tag}
        if ranges:
            expected["Content-Range"] = f"bytes {start}-{end}/{size}"
        # What the upstream must send, each field exactly once; `expected` is what the engine gets.
        required = dict(expected)
        if modified is not None:
            del required["ETag"]
            required["Last-Modified"] = modified
        conn, target = self.server.connect(upstream)
        started = False
        next_check = time.monotonic() + 5
        try:
            conn.request("GET", target, headers=headers)
            with conn.getresponse() as r:
                if r.status in (401, 403, 410):
                    return self.send_error(403)
                if (r.status != status or not plain(r.headers)
                        or (not ranges and "Content-Range" in r.headers)
                        or any(r.headers.get_all(k) != [v] for k, v in required.items())):
                    return self.send_error(502)
                if self.server.current(self.path) is not grant:
                    return self.send_error(403)
                started = True
                self.send_response_only(status)
                self.send_header("Accept-Ranges", "bytes")
                for name, value in expected.items():
                    self.send_header(name, value)
                self.end_headers()
                while remaining and self.server.current(self.path) is grant:
                    chunk = r.read(min(65536, remaining))
                    if time.monotonic() >= next_check:
                        if not self.server.ready():
                            break
                        next_check = time.monotonic() + 5
                    if not chunk or self.server.current(self.path) is not grant:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (OSError, http.client.HTTPException):
            if not started:
                self.send_error(502)
        finally:
            conn.close()
