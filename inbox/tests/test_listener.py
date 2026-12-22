import contextlib
import http.client
import io
import json
import socket
import threading
import time
import unittest
from unittest.mock import patch

from media_inbox.listener import Listener

LOOPBACK, GATEWAY, STRANGER = "127.0.0.1", "127.0.0.2", "127.0.0.3"
CANARY = "https://files.invalid/video?token=CANARY"


class Quick(Listener):
    idle, budget, workers, probes, drain = 0.4, 0.8, 2, 1, 1


class Single(Quick):
    workers = 1


class Patient(Listener):
    idle, budget, drain = 30, 30, 1


class Jobs:
    """Stands in for `server.Jobs`: records what reaches it, and blocks or fails on request."""

    auth = None  # only the account routes use it, and no test asks for one

    def __init__(self):
        self.seen, self.gate, self.entered = [], threading.Event(), threading.Semaphore(0)
        self.lock, self.active, self.peak = threading.Lock(), 0, 0

    def handle(self, request, method, target, stream=None, length=0):
        self.seen.append((method, target, request))
        with self.lock:
            self.active += request.trusted_peer
            self.peak = max(self.peak, self.active)
        try:
            if target == "/api/v1/boom":
                raise RuntimeError(CANARY)
            if target == "/api/v1/block":
                self.entered.release()
                self.gate.wait(10)
            if length:
                try:
                    raw = stream.read(length)
                except OSError:  # as the real one answers a read that timed out
                    return 503, {"error": "unavailable"}
                if len(raw) != length:
                    return 400, {"error": "bad-request"}
            return 200, {"target": target}
        finally:
            with self.lock:
                self.active -= request.trusted_peer


def ask(port, method="GET", path="/api/v1/jobs", source=GATEWAY, body=None):
    connection = http.client.HTTPConnection(LOOPBACK, port, timeout=5, source_address=(source, 0))
    try:
        connection.request(method, path, body=body, headers={"Content-Type": "application/json"} if body else {})
        # A complete body can arrive before the handler returns its slot.
        # Wait for the listener's HTTP/1.0 close before the next test request.
        with connection.sock.dup() as peer:
            response = connection.getresponse()
            result = response.status, json.loads(response.read())
            if rest(peer):
                raise AssertionError("bytes after response")
            return result
    finally:
        connection.close()


def dial(port, source=GATEWAY):
    return socket.create_connection((LOOPBACK, port), timeout=5, source_address=(source, 0))


def rest(connection):
    """Everything the server still sends, up to its close or reset."""
    data = b""
    try:
        while chunk := connection.recv(65536):
            data += chunk
    except ConnectionError:
        pass
    return data


class ListenerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for address in (GATEWAY, STRANGER):
            try:
                with socket.socket() as probe:
                    probe.bind((address, 0))
            except OSError:
                raise unittest.SkipTest("needs the whole 127.0.0.0/8 on loopback") from None

    def serve(self, kind=Quick, **options):
        jobs = Jobs()
        server = kind((LOOPBACK, 0), jobs, gateway=GATEWAY, **options)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()

        def stop():
            jobs.gate.set()
            server.shutdown()
            server.server_close()
            thread.join(5)

        self.addCleanup(stop)
        return server, jobs, server.server_address[1]

    def test_gateway_reaches_the_handler_as_the_trusted_peer(self):
        for setup in (False, True):
            server, jobs, port = self.serve(setup=setup)
            self.assertEqual(ask(port, "POST", "/api/v1/jobs", body=b'{"a":1}'), (200, {"target": "/api/v1/jobs"}))
            method, target, request = jobs.seen[0]
            self.assertEqual((method, target, request.trusted_peer, request.restricted_setup),
                             ("POST", "/api/v1/jobs", True, setup))
            self.assertEqual(server.trusted_peers, {GATEWAY})
            self.assertEqual(server.setup_peers, {GATEWAY} if setup else set())
            self.assertIs(server.jobs, jobs)

    def test_gateway_and_setup_are_validated(self):
        for gateway in ("", "0.0.0.0", "224.0.0.1", "10.0.0.09", "10.0.0.5 ", "10.0.0.5,10.0.0.6", "10.0.0.0/24",
                        "::1", "gateway", None, 2130706434, b"\x7f\x00\x00\x02", ("127.0.0.2",)):
            with self.subTest(gateway=gateway), self.assertRaises(ValueError):
                Listener((LOOPBACK, 0), Jobs(), gateway=gateway)
        for setup in ("false", "true", 1, 0, None):
            with self.subTest(setup=setup), self.assertRaises(TypeError):
                Listener((LOOPBACK, 0), Jobs(), gateway=GATEWAY, setup=setup)

    def test_binding_asks_no_resolver(self):
        with patch("socket.getfqdn", side_effect=AssertionError), Listener((LOOPBACK, 0), Jobs(), gateway=GATEWAY) as server:
            self.assertEqual((server.server_name, server.server_port), server.server_address)

    def test_other_peers_are_closed_unread(self):
        server, jobs, port = self.serve(setup=True)
        with patch.object(server, "finish_request", side_effect=AssertionError) as made:
            for path in ("/livez", "/healthz", "/api/v1/jobs"):
                with dial(port, STRANGER) as connection:
                    connection.sendall(f"GET {path} HTTP/1.1\r\nHost: inbox\r\n\r\n".encode())
                    self.assertEqual(rest(connection), b"")
            made.assert_not_called()
        self.assertEqual(jobs.seen, [])
        for peer in ("10.0.0.7", "10.90.0.4", "127.0.0.3", "127.1", "localhost", "::1", "::ffff:127.0.0.2", ""):
            self.assertFalse(server.verify_request(None, (peer, 40000)), peer)
        for peer in (GATEWAY, LOOPBACK):
            self.assertTrue(server.verify_request(None, (peer, 40000)))

    def test_loopback_gets_the_two_probes_only(self):
        _, jobs, port = self.serve(setup=True)
        for path in ("/livez", "/healthz"):
            self.assertEqual(ask(port, "GET", path, LOOPBACK), (200, {"target": path}))
        self.assertEqual([(m, t, r.trusted_peer, r.restricted_setup) for m, t, r in jobs.seen],
                         [("GET", "/livez", False, False), ("GET", "/healthz", False, False)])
        # http.server itself reads leading slashes as one, so this is the same probe and nothing more.
        self.assertEqual(ask(port, "GET", "//livez", LOOPBACK), (200, {"target": "/livez"}))
        del jobs.seen[:]
        for method, path, body in (("GET", "/api/v1/healthz", None), ("GET", "/api/v1/jobs", None), ("GET", "/", None),
                                   ("GET", "/livez?x", None), ("GET", "/livez/", None), ("GET", "/livez//", None),
                                   ("GET", "/healthz#x", None), ("POST", "/livez", None), ("PUT", "/healthz", None),
                                   ("DELETE", "/livez", None), ("POST", "/api/v1/setup", b'{"password":"x"}')):
            with self.subTest(method=method, path=path):
                self.assertEqual(ask(port, method, path, LOOPBACK, body), (403, {"error": "forbidden"}))
        with dial(port, LOOPBACK) as connection:
            connection.sendall(b"HEAD /livez HTTP/1.1\r\n\r\n")
            self.assertTrue(rest(connection).startswith(b"HTTP/1.0 403 "))
        self.assertEqual(jobs.seen, [])

    def test_a_silent_client_ends_at_the_idle_timeout(self):
        _, jobs, port = self.serve()
        started = time.monotonic()
        with dial(port) as connection:
            self.assertEqual(rest(connection), b"")
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(jobs.seen, [])

    def test_a_dripping_client_ends_at_the_read_budget(self):
        _, jobs, port = self.serve()
        started = time.monotonic()
        with dial(port) as connection:
            connection.sendall(b"GET /api/v1/jobs HTTP/1.1\r\nX-Slow: ")
            connection.settimeout(0.1)  # each byte comes well inside the idle timeout
            closed = False
            while not closed and time.monotonic() - started < 5:
                try:
                    connection.sendall(b"a")
                    closed = connection.recv(1) == b""
                except TimeoutError:
                    pass
                except ConnectionError:
                    closed = True
        self.assertTrue(closed)
        self.assertLess(time.monotonic() - started, 2.5)
        self.assertEqual(jobs.seen, [])

    def test_cut_short_and_headerless_requests_never_run(self):
        _, jobs, port = self.serve()
        printed = io.StringIO()
        with contextlib.redirect_stderr(printed):
            for sent in (b"GET /api/v1/jo", b"GET /api/v1/jobs HTTP/1.1", b"GET /api/v1/jobs HTTP/1.1\r\n",
                         b"POST /api/v1/jobs HTTP/1.1\r\nX-Half: ", b"POST /api/v1/jobs HTTP/1.1\r\nHost: inbox\r\n",
                         b"GET /api/v1/jobs\r\n\r\n", b"GET /livez\r\n\r\n"):
                for source in (GATEWAY, LOOPBACK):
                    with self.subTest(sent=sent, source=source), dial(port, source) as connection:
                        connection.sendall(sent)
                        connection.shutdown(socket.SHUT_WR)
                        self.assertEqual(rest(connection), b"")
            self.assertEqual(jobs.seen, [])
            with dial(port) as connection:  # a whole request from a client that then stops sending is served
                connection.sendall(b"GET /api/v1/jobs HTTP/1.1\r\nHost: inbox\r\n\r\n")
                connection.shutdown(socket.SHUT_WR)
                self.assertTrue(rest(connection).startswith(b"HTTP/1.0 200 "))
        self.assertEqual(printed.getvalue(), "")

    def test_a_stalled_body_is_answered_and_ended(self):
        _, jobs, port = self.serve()
        started = time.monotonic()
        with dial(port) as connection:
            connection.sendall(b"POST /api/v1/jobs HTTP/1.1\r\nContent-Type: application/json\r\n"
                               b"Content-Length: 10\r\n\r\n{\"a")
            reply = rest(connection)
        self.assertTrue(reply.startswith(b"HTTP/1.0 503 "), reply[:40])
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(len(jobs.seen), 1)

    def test_gateway_requests_beyond_the_limit_are_refused_unread(self):
        _, jobs, port = self.serve()
        answers = []
        held = [threading.Thread(target=lambda: answers.append(ask(port, path="/api/v1/block"))) for _ in range(2)]
        for thread in held:
            thread.start()
        for _ in held:
            self.assertTrue(jobs.entered.acquire(timeout=5))
        for _ in range(3):
            self.assertEqual(ask(port), (503, {"error": "busy"}))
        with dial(port) as connection:  # the refusal needs no request at all
            reply = rest(connection)
        self.assertTrue(reply.startswith(b"HTTP/1.0 503 ") and reply.endswith(b'\r\n\r\n{"error":"busy"}'))
        self.assertIn(b"Cache-Control: no-store\r\n", reply)
        self.assertEqual(ask(port, path="/livez", source=LOOPBACK), (200, {"target": "/livez"}))  # its own slot
        jobs.gate.set()
        for thread in held:
            thread.join(5)
        self.assertEqual(answers, [(200, {"target": "/api/v1/block"})] * 2)
        for _ in range(4):  # the slots came back
            self.assertEqual(ask(port)[0], 200)
        self.assertEqual(jobs.peak, 2)
        self.assertEqual(sum(target == "/api/v1/jobs" for _, target, _ in jobs.seen), 4)

    def test_the_probe_slot_is_bounded_too(self):
        _, jobs, port = self.serve()
        with dial(port, LOOPBACK) as stalled:  # holds the one probe slot until the idle timeout
            stalled.sendall(b"GET /livez HTTP/1.1\r\n")
            time.sleep(0.1)
            self.assertEqual(ask(port, path="/livez", source=LOOPBACK), (503, {"error": "busy"}))
            self.assertEqual(ask(port)[0], 200)  # and the gateway is not affected
            rest(stalled)
        self.assertEqual(ask(port, path="/livez", source=LOOPBACK)[0], 200)

    def test_slots_are_reusable_after_close(self):
        _, jobs, port = self.serve(Single)  # one slot for each kind of peer
        for _ in range(10):
            self.assertEqual(ask(port, path="/livez", source=LOOPBACK)[0], 200)
            self.assertEqual(ask(port, path="/api/v1/jobs", source=LOOPBACK)[0], 403)
            self.assertEqual(ask(port)[0], 200)
            self.assertEqual(ask(port, "POST", body=b'{"a":1}')[0], 200)
            with dial(port) as connection:  # and one that gets no reply, only the close
                connection.sendall(b"GET /api/v1/jo")
                connection.shutdown(socket.SHUT_WR)
                self.assertEqual(rest(connection), b"")
        self.assertEqual(len(jobs.seen), 30)

    def test_a_failing_request_prints_its_type_only(self):
        _, jobs, port = self.serve()
        printed = io.StringIO()
        with contextlib.redirect_stderr(printed):
            with dial(port) as connection:
                connection.sendall(b"GET /api/v1/boom HTTP/1.1\r\nAuthorization: Bearer CANARY-TOKEN\r\n\r\n")
                self.assertEqual(rest(connection), b"")
            with dial(port) as connection:  # a client that goes away is not reported at all
                connection.sendall(b"GET /api/v1/jo")
            time.sleep(0.6)
        self.assertEqual(printed.getvalue(), "media-inbox: request failed (RuntimeError)\n")
        self.assertEqual(ask(port)[0], 200)

    def test_closing_ends_reads_and_waits_only_the_drain(self):
        jobs = Jobs()
        with Patient((LOOPBACK, 0), jobs, gateway=GATEWAY) as server:
            port = server.server_address[1]
            loop = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            loop.start()
            stalled = dial(port)
            self.addCleanup(stalled.close)
            stalled.sendall(b"POST /api/v1/jobs HTTP/1.1\r\nX-Half: ")
            working = threading.Thread(target=lambda: ask(port, path="/api/v1/block"), daemon=True)
            working.start()
            self.assertTrue(jobs.entered.acquire(timeout=5))
            time.sleep(0.1)
            server.shutdown()
            loop.join(5)
            self.assertFalse(loop.is_alive())
            started = time.monotonic()
        waited = time.monotonic() - started
        self.assertTrue(0.9 < waited < 3, waited)  # the drain for the request that is still working, no more
        self.assertEqual(rest(stalled), b"")  # its read ended at once, not after 30 s, and it was not run
        with self.assertRaises(ConnectionRefusedError):
            dial(port)
        jobs.gate.set()
        working.join(5)
        self.assertFalse(working.is_alive())
        self.assertEqual([target for _, target, _ in jobs.seen], ["/api/v1/block"])

    def test_closing_with_nothing_in_flight_is_immediate(self):
        with Patient((LOOPBACK, 0), Jobs(), gateway=GATEWAY) as server:
            loop = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
            loop.start()
            self.assertEqual(ask(server.server_address[1])[0], 200)
            server.shutdown()
            started = time.monotonic()
        self.assertLess(time.monotonic() - started, 0.5)


if __name__ == "__main__":
    unittest.main()
