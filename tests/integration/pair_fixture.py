#!/usr/bin/env python3
"""HTTP source for the pair test (pair_test.sh): one fixed object, one redirect to it, and request counts.

    GET /media.bin   200, SIZE deterministic bytes, a strong ETag (Range is ignored: always the whole object)
    GET /moved       302 to /media.bin
    GET /_count      {"/media.bin": n, "/moved": n}: requests so far; not counted itself

Standard library only. It runs inside the pair test's internal Docker network and logs nothing.

    python3 pair_fixture.py [PORT]    (default 8080, every interface)
"""

import hashlib
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SIZE = 1024 * 1024 + 123
ETAG = '"pair-v1"'
BODY = b"".join(hashlib.sha256(i.to_bytes(4, "big")).digest() for i in range(SIZE // 32 + 1))[:SIZE]


class Handler(BaseHTTPRequestHandler):
    counts = {"/media.bin": 0, "/moved": 0}
    lock = threading.Lock()

    def log_message(self, *args):
        pass

    def do_GET(self):
        path = self.path.partition("?")[0]
        if path == "/_count":
            with self.lock:
                body = json.dumps(self.counts).encode()
            return self.reply(200, body, {"Content-Type": "application/json"})
        if path not in self.counts:
            return self.reply(404, b"")
        with self.lock:
            self.counts[path] += 1
        if path == "/moved":
            return self.reply(302, b"", {"Location": "/media.bin"})
        self.reply(200, BODY, {"Content-Type": "application/octet-stream", "ETag": ETAG})

    def reply(self, status, body, headers=None):
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8080
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
