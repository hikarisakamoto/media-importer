"""Offline tests for stub_provider.py. Servers bind 127.0.0.1 on a free port; the clock is fake
unless a test measures real delays. No external network, no real credentials.

    cd tests/integration && python3 -B -m unittest test_stub_provider -v
"""

import contextlib
import hashlib
import http.client
import importlib.util
import io
import json
import os
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("stub_provider", HERE / "stub_provider.py")
tp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tp)

SIZE = 300_000  # crosses several 64 KiB blocks
KEY = "SYNTHETIC-RESOLVER-KEY-not-real"


class ProviderTestCase(unittest.TestCase):
    tls = None

    def start(self, objects=None, **kwargs):
        self.clock = tp.FakeClock()
        objects = tp.catalogue(SIZE, rate=200_000) if objects is None else objects
        self.provider = tp.Provider(objects, clock=self.clock, **kwargs)
        self.server = tp.Server(self.provider, "127.0.0.1", 0, self.tls)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def setUp(self):
        self.start()

    def connection(self):
        host, port = self.server.server_address[:2]
        if self.tls:
            context = ssl.create_default_context(cafile=self.cert)
            return http.client.HTTPSConnection(host, port, timeout=10, context=context)
        return http.client.HTTPConnection(host, port, timeout=10)

    def request(self, method, target, headers=None):
        conn = self.connection()
        try:
            conn.request(method, target, headers={"Connection": "close", **(headers or {})})
            # Reading Content-Length may finish before the handler counts its last write.
            # Wait for the handler to close before inspecting the counters.
            with conn.sock.makefile("rb") as eof:
                response = conn.getresponse()
                body = response.read()
                self.assertEqual(eof.read(1), b"")
                return response.status, {k.lower(): v for k, v in response.getheaders()}, body
        finally:
            conn.close()

    def resolve(self, object_id, headers=None):
        status, _, body = self.request("GET", f"/resolve/{object_id}", headers)
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertTrue(data["success"])
        self.assertEqual(data["expires_in"], self.provider.ttl)
        url = urlsplit(data["data"])
        self.assertEqual(url.scheme, self.server.scheme)
        return url.path

    def get(self, target, **headers):
        return self.request("GET", target, headers)

    def counts(self, object_id):
        return self.provider.snapshot()[object_id]


class RangeTests(ProviderTestCase):
    def test_first_byte_is_206_with_correct_range(self):
        path = self.resolve("alpha")
        status, headers, body = self.get(path, Range="bytes=0-0")
        self.assertEqual(status, 206)
        self.assertEqual(headers["content-range"], f"bytes 0-0/{SIZE}")
        self.assertEqual(headers["content-length"], "1")
        self.assertEqual(headers["accept-ranges"], "bytes")
        self.assertFalse(headers["etag"].startswith("W/"))  # strong validator
        self.assertEqual(body, tp.content("alpha", 0, SIZE)[:1])
        self.assertEqual(self.counts("alpha")["bytes"], 1)

    def test_ranges_head_and_full_body(self):
        whole = tp.content("alpha", 0, SIZE)
        path = self.resolve("alpha")
        for header, start, end in [("bytes=100-199", 100, 199), ("bytes=200000-", 200000, SIZE - 1),
                                   ("bytes=-500", SIZE - 500, SIZE - 1), (f"bytes=10-{SIZE * 2}", 10, SIZE - 1)]:
            with self.subTest(range=header):
                status, headers, body = self.get(path, Range=header)
                self.assertEqual((status, headers["content-range"]), (206, f"bytes {start}-{end}/{SIZE}"))
                self.assertEqual(body, whole[start:end + 1])
        self.provider.reset()
        status, headers, body = self.request("HEAD", path)
        self.assertEqual((status, headers["content-length"], body), (200, str(SIZE), b""))
        status, headers, body = self.get(path)
        self.assertEqual((status, body), (200, whole))
        self.assertNotIn("content-range", headers)
        self.assertEqual(self.counts("alpha")["bytes"], SIZE)  # HEAD served no body bytes
        self.assertEqual(hashlib.sha256(body).hexdigest(), hashlib.sha256(tp.content("alpha", 0, SIZE)).hexdigest())

    def test_malformed_or_multiple_ranges_are_ignored(self):
        path = self.resolve("alpha")
        for header in ("bytes=0-1,5-6", "items=0-1", "bytes=-", "bytes=9-3"):
            with self.subTest(range=header):
                status, headers, body = self.get(path, Range=header)
                self.assertEqual((status, len(body)), (200, SIZE))

    def test_416(self):
        path = self.resolve("alpha")
        for header in (f"bytes={SIZE}-", f"bytes={SIZE + 5}-{SIZE + 9}", "bytes=-0"):
            with self.subTest(range=header):
                status, headers, body = self.get(path, Range=header)
                self.assertEqual((status, headers["content-range"], body), (416, f"bytes */{SIZE}", b""))
        self.assertEqual(self.counts("alpha")["status"], {"416": 3})

    def test_ignored_range_is_distinguishable(self):
        path = self.resolve("beta")
        status, headers, body = self.get(path, Range="bytes=1000-1999")
        self.assertEqual((status, len(body)), (200, SIZE))  # not 206: the client must not append this
        self.assertNotIn("content-range", headers)
        self.assertNotIn("accept-ranges", headers)
        self.assertEqual(self.counts("beta")["bytes"], SIZE)

    def test_distinct_fixture_ids_have_distinct_content(self):
        bodies = {oid: self.get(self.resolve(oid), Range="bytes=0-63")[2] for oid in ("alpha", "delta", "scoped")}
        self.assertEqual(len(set(bodies.values())), 3)


class ExpiryTests(ProviderTestCase):
    def test_token_expires_at_ttl(self):
        path = self.resolve("alpha")
        self.clock.advance(59.999)
        self.assertEqual(self.get(path, Range="bytes=0-0")[0], 206)
        self.clock.advance(0.001)  # exactly 60 s after the resolve
        status, _, body = self.get(path, Range="bytes=0-0")
        self.assertEqual((status, body), (403, b""))
        delta = self.resolve("delta")
        self.clock.advance(60)
        self.assertEqual(self.get(delta)[0], 410)

    def test_reconnect_after_expiry_then_resume_with_refreshed_url(self):
        whole = tp.content("alpha", 0, SIZE)
        first = self.resolve("alpha")
        status, headers, part = self.get(first, Range="bytes=0-99999")
        self.assertEqual(status, 206)
        etag = headers["etag"]
        self.clock.advance(60)
        self.assertEqual(self.get(first, Range="bytes=100000-")[0], 403)   # forced reconnect fails

        second = self.resolve("alpha")
        self.assertNotEqual(second, first)
        status, headers, rest = self.get(second, Range="bytes=100000-", **{"If-Range": etag})
        self.assertEqual((status, headers["content-range"]), (206, f"bytes 100000-{SIZE - 1}/{SIZE}"))
        self.assertEqual(headers["etag"], etag)       # same object behind the refreshed URL
        self.assertEqual(part + rest, whole)
        counts = self.counts("alpha")
        self.assertEqual((counts["bytes"], counts["resolves"]), (SIZE, 2))  # totals span both URLs
        self.assertEqual(counts["status"], {"206": 2, "403": 1})

    def test_changed_identity(self):
        first = self.resolve("gamma")
        _, headers, part = self.get(first, Range="bytes=0-999")
        old = headers["etag"]
        second = self.resolve("gamma")
        status, headers, body = self.get(second, Range="bytes=1000-", **{"If-Range": old})
        self.assertEqual(status, 200)                 # different object: whole body, not a resume
        self.assertNotEqual(headers["etag"], old)
        self.assertEqual(body, tp.content("gamma", 1, SIZE))
        self.assertNotEqual(part, body[:1000])
        status, _, _ = self.get(second, Range="bytes=1000-", **{"If-Match": old})
        self.assertEqual(status, 412)
        self.assertEqual(self.get(first, Range="bytes=0-0")[2], part[:1])  # old token: old content


class ModeTests(ProviderTestCase):
    def test_forced_statuses_and_retry_after(self):
        for oid, code in (("e403", 403), ("e404", 404), ("e410", 410), ("e429", 429)):
            with self.subTest(oid=oid):
                status, headers, body = self.get(self.resolve(oid), Range="bytes=0-0")
                self.assertEqual((status, body), (code, b""))
                if code == 429:
                    self.assertEqual(headers["retry-after"], "7")
                self.assertEqual(self.counts(oid)["bytes"], 0)

    def test_unknown_or_mismatched_tokens(self):
        path = self.resolve("alpha")
        token = path.rsplit("/", 1)[1]
        self.assertEqual(self.get("/dl/alpha/not-a-token")[0], 404)
        self.assertEqual(self.get(f"/dl/delta/{token}")[0], 404)   # token bound to its object
        self.assertEqual(self.get("/resolve/missing")[0], 404)
        self.assertEqual(self.get("/dl/missing/x")[0], 404)
        self.assertEqual(self.get("/elsewhere")[0], 404)

    def test_hostile_filename(self):
        _, headers, _ = self.get(self.resolve("hostile"), Range="bytes=0-0")
        disposition = headers["content-disposition"]
        self.assertIn('filename="../../etc/passwd.mkv"', disposition)
        self.assertIn("filename*=UTF-8''", disposition)
        self.assertIn("%E2%80%AE", disposition)        # right-to-left override, percent-encoded
        self.assertFalse(set(disposition) & {"\r", "\n", "\0"})

    def test_redirect_chain(self):
        path = self.resolve("hops")
        self.assertTrue(path.startswith("/hop/2/"))
        status, headers, _ = self.get(path, Range="bytes=0-9")
        self.assertEqual(status, 302)
        hop = urlsplit(headers["location"])
        self.assertEqual((hop.scheme, hop.hostname), (self.server.scheme, "127.0.0.1"))
        status, headers, _ = self.get(hop.path, Range="bytes=0-9")
        final = urlsplit(headers["location"]).path
        self.assertTrue(final.startswith("/dl/hops/"))
        status, _, body = self.get(final, Range="bytes=0-9")
        self.assertEqual((status, body), (206, tp.content("hops", 0, SIZE)[:10]))
        self.assertEqual(self.counts("hops")["status"], {"206": 1, "302": 2})
        self.clock.advance(60)
        self.assertEqual(self.get(path)[0], 403)        # an expired token fails at the first hop

    def test_delay_and_throttle(self):
        objects = {"slow": tp.Fixture(100_000, delay=0.3, rate=200_000)}
        self.start(objects)
        path = self.resolve("slow")
        began = time.monotonic()
        status, _, body = self.get(path)
        elapsed = time.monotonic() - began
        self.assertEqual((status, len(body)), (200, 100_000))
        self.assertGreaterEqual(elapsed, 0.3 + 0.4)    # delay plus 100 kB at 200 kB/s
        self.assertLess(elapsed, 5)
        self.assertEqual(self.counts("slow")["bytes"], 100_000)


class CounterTests(ProviderTestCase):
    def test_counters_reset_by_scope_and_hold_no_secrets(self):
        alpha, scoped = self.resolve("alpha"), self.resolve("scoped")
        self.get(alpha, Range="bytes=0-9")
        self.get(scoped, Range="bytes=0-19")
        status, _, body = self.get("/_counters")
        self.assertEqual(status, 200)
        counters = json.loads(body)
        self.assertEqual((counters["alpha"]["bytes"], counters["scoped"]["bytes"]), (10, 20))
        self.assertEqual(counters["scoped"]["scope"], "scoped")
        for token in (alpha.rsplit("/", 1)[1], scoped.rsplit("/", 1)[1]):
            self.assertNotIn(token, body.decode())
        status, _, _ = self.request("POST", "/_reset?scope=scoped")
        self.assertEqual(status, 204)
        after = self.provider.snapshot()
        self.assertEqual((after["alpha"]["bytes"], after["scoped"]["bytes"], after["scoped"]["resolves"]), (10, 0, 0))

    def test_partial_transfer_counts_only_sent_bytes(self):
        self.start({"scoped": tp.Fixture(2_000_000, scope="scoped", rate=400_000)})
        path = self.resolve("scoped")
        conn = self.connection()
        conn.request("GET", path)
        response = conn.getresponse()
        got = response.read(150_000)
        conn.close()                                   # the client drops the connection mid-transfer
        time.sleep(0.5)
        sent = self.counts("scoped")["bytes"]
        self.assertGreaterEqual(sent, len(got))
        self.assertLess(sent, 2_000_000)

    def test_control_only_from_loopback(self):
        for client, allowed in (("127.0.0.1", True), ("::1", True), ("10.0.0.5", False),
                                ("192.168.1.20", False), ("not-an-ip", False)):
            self.assertEqual(tp.Provider.control_allowed(client), allowed)

    def test_resolver_key(self):
        self.start(key=KEY)
        self.assertEqual(self.get("/resolve/alpha")[0], 401)
        self.assertEqual(self.get("/resolve/alpha", Authorization="Bearer wrong")[0], 401)
        self.resolve("alpha", {"Authorization": f"Bearer {KEY}"})
        self.assertNotIn(KEY, json.dumps(self.provider.snapshot()))

    def test_logs_nothing(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            path = self.resolve("alpha")
            self.get(path, Range="bytes=0-0")
            self.get("/dl/alpha/bogus")
        self.assertEqual(stderr.getvalue(), "")

    def test_loopback_by_default(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        self.assertEqual(tp.arguments([]).bind, "127.0.0.1")


class FileTests(ProviderTestCase):
    def test_serves_a_local_file_with_changing_validator(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "clip.bin"
        data = os.urandom(150_000)
        path.write_bytes(data)
        self.start({"clip": tp.Fixture(scope="files", path=str(path))})
        url = self.resolve("clip")
        status, headers, body = self.get(url, Range="bytes=1000-")
        self.assertEqual((status, body), (206, data[1000:]))
        etag = headers["etag"]
        path.write_bytes(data[:-1] + b"\x00")          # same size, new content
        os.utime(path, ns=(time.time_ns(), time.time_ns() + 10**9))
        status, headers, _ = self.get(url, Range="bytes=0-0", **{"If-Range": etag})
        self.assertEqual(status, 200)
        self.assertNotEqual(headers["etag"], etag)


@unittest.skipUnless(shutil.which("openssl"), "openssl is needed for the throwaway certificate")
class TlsTests(RangeTests):
    """The Range tests again over test TLS, plus TLS-only checks."""

    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.cert, key = tp.self_signed(cls.directory.name)
        cls.tls = tp.tls_context(cls.cert, key)
        cls.key_mode = os.stat(key).st_mode & 0o777

    @classmethod
    def tearDownClass(cls):
        cls.directory.cleanup()

    def test_https_urls_and_private_key(self):
        self.assertTrue(self.server.url.startswith("https://127.0.0.1:"))
        self.assertEqual(self.key_mode, 0o600)
        host, port = self.server.server_address[:2]
        plain = http.client.HTTPConnection(host, port, timeout=5)
        with self.assertRaises((http.client.HTTPException, ConnectionError, OSError)):
            plain.request("GET", "/resolve/alpha")
            plain.getresponse().read()
        plain.close()
        untrusted = http.client.HTTPSConnection(host, port, timeout=5, context=ssl.create_default_context())
        with self.assertRaises(ssl.SSLError):
            untrusted.request("GET", "/resolve/alpha")
        untrusted.close()


class CliTests(unittest.TestCase):
    def test_prints_only_address_and_counters(self):
        process = subprocess.Popen(
            [sys.executable, "-B", str(HERE / "stub_provider.py"), "--port", "0", "--size", "4096", "--ttl", "60"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(process.kill)
        line = process.stdout.readline()
        self.assertTrue(line.startswith("stub-provider: listening on http://127.0.0.1:"), line)
        url = urlsplit(line.split()[3])
        conn = http.client.HTTPConnection(url.hostname, url.port, timeout=10)
        conn.request("GET", "/resolve/alpha")
        target = urlsplit(json.loads(conn.getresponse().read())["data"]).path
        conn.request("GET", target, headers={"Range": "bytes=0-99"})
        response = conn.getresponse()
        self.assertEqual((response.status, len(response.read())), (206, 100))
        conn.close()
        process.send_signal(signal.SIGTERM)
        out, err = process.communicate(timeout=10)
        counters = json.loads(out.strip().splitlines()[-1])
        self.assertEqual((counters["alpha"]["bytes"], counters["alpha"]["resolves"]), (100, 1))
        self.assertEqual(err, "")
        self.assertNotIn(target.rsplit("/", 1)[1], out)   # the token never printed


if __name__ == "__main__":
    unittest.main()
