"""Offline aria2 RPC transport tests. The peer is a synthetic server on 127.0.0.1 with a port the
kernel picks, and the RPC secret is generated for each run. Nothing contacts aria2 or a network."""

import json
import re
import secrets
import socket
import socketserver
import threading
import time
import traceback
import unittest
from unittest import mock

from media_inbox import rpc
from media_inbox.rpc import Rpc, RpcError

SECRET = secrets.token_hex(32)
URL = "https://files.example.org/video?token=CANARY"


def http(body, status="200 OK", headers=None) -> bytes:
    body = body.encode() if isinstance(body, str) else body
    if headers is None:
        headers = f"Content-Length: {len(body)}\r\n"
    return f"HTTP/1.1 {status}\r\nContent-Type: application/json-rpc\r\n{headers}\r\n".encode() + body


def envelope(request, **fields) -> str:
    return json.dumps({"jsonrpc": "2.0", "id": request["id"], **fields})


def row(number, status, **extra) -> dict:
    return {"gid": f"{number:016x}", "status": status, "completedLength": "10", "totalLength": "20",
            "dir": f"/downloads/job-{number}", **extra}


class Peer(socketserver.ThreadingTCPServer):
    daemon_threads = True


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        head = b""
        while not head.endswith(b"\r\n\r\n"):
            line = self.rfile.readline()
            if not line:
                return
            head += line
        length = int(re.search(rb"Content-Length: (\d+)", head)[1])
        request = json.loads(self.rfile.read(length))
        self.server.requests.append((head.decode(), request))
        try:
            self.server.answer(request, self.wfile)
        except OSError:
            pass  # the client gave up first


class RpcTestCase(unittest.TestCase):
    def peer(self, answer) -> Rpc:
        """Start a loopback peer; `answer(request, out)` writes the raw reply bytes."""
        server = Peer(("127.0.0.1", 0), Handler)
        server.requests, server.answer = [], answer
        self.requests = server.requests
        self.release = threading.Event()
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(self.release.set)
        return Rpc(SECRET, "127.0.0.1", server.server_address[1])

    def result(self, value) -> Rpc:
        return self.peer(lambda request, out: out.write(http(envelope(request, result=value))))

    def lists(self, active=(), waiting=(), stopped=()) -> Rpc:
        return self.result([[list(active)], [list(waiting)], [list(stopped)]])

    def assertFails(self, call, *args):
        with self.assertRaises(RpcError) as caught:
            call(*args)
        error = caught.exception
        self.assertEqual((str(error), error.args), ("aria2 rpc failed", ("aria2 rpc failed",)))
        self.assertIsNone(error.__cause__)
        self.assertIsNone(error.__context__)
        text = "".join(traceback.format_exception(error))
        self.assertNotIn(SECRET, text)
        self.assertNotIn("CANARY", text)


class CallTests(RpcTestCase):
    def test_defaults_name_the_private_service(self):
        self.assertEqual((rpc.HOST, rpc.PORT), ("engine-rpc", 6800))
        client = Rpc(SECRET)
        self.assertEqual((client._host, client._port), ("engine-rpc", 6800))
        self.assertNotIn(SECRET, repr(client) + str(client))

    def test_call_sends_token_first_and_returns_result(self):
        client = self.result("00000000000000aa")
        options = {"dir": "/downloads/job", "split": "1"}
        self.assertEqual(client.call("addUri", [URL], options), "00000000000000aa")
        (head, request), = self.requests
        self.assertTrue(head.startswith("POST /jsonrpc HTTP/1.1\r\n"))
        self.assertIn(f"Host: 127.0.0.1:{client._port}\r\n", head)
        self.assertIn("Connection: close\r\n", head)
        self.assertNotIn(SECRET, head)  # the token travels in the body only
        self.assertEqual(request["jsonrpc"], "2.0")
        self.assertEqual(request["method"], "aria2.addUri")
        self.assertEqual(request["params"], [f"token:{SECRET}", [URL], options])

    def test_call_without_arguments_and_structured_result(self):
        client = self.result({"version": "1.37.0"})
        self.assertEqual(client.call("getVersion"), {"version": "1.37.0"})
        self.assertEqual(self.requests[0][1]["params"], [f"token:{SECRET}"])

    def test_only_bare_method_names_are_sent(self):
        client = self.result("OK")
        for method in ("aria2.addUri", "system.multicall", "", "add Uri", "addUri\r\n", None, 7):
            with self.subTest(method=method):
                self.assertFails(client.call, method)
        self.assertFails(client.call, "addUri", {URL})  # not JSON
        self.assertEqual(self.requests, [])

    def test_constructor_rejects_unusable_settings(self):
        for arguments in (("",), (SECRET + "\n",), ("two words",), ("sécret",), (None,),
                          (SECRET, ""), (SECRET, "host\r\nX: y"), (SECRET, "a/b"),
                          (SECRET, "127.0.0.1", 0), (SECRET, "127.0.0.1", 65536), (SECRET, "127.0.0.1", "6800")):
            with self.subTest(arguments=arguments[1:]):
                self.assertFails(Rpc, *arguments)

    def test_peer_errors_are_generic(self):
        leak = f"Unauthorized token:{SECRET} for {URL}"
        replies = {
            "rpc-error": lambda r: http(envelope(r, error={"code": 1, "message": leak})),
            "http-400": lambda r: http(envelope(r, error={"code": 1, "message": leak}), "400 Bad Request"),
            "redirect": lambda r: http("", "302 Found", "Location: http://127.0.0.1:1/\r\nContent-Length: 0\r\n"),
            "error-and-result": lambda r: http(envelope(r, result="OK", error={"code": 1, "message": leak})),
            "no-result": lambda r: http(envelope(r)),
            "wrong-id": lambda r: http(json.dumps({"jsonrpc": "2.0", "id": "other", "result": leak})),
            "not-object": lambda r: http(json.dumps([leak])),
            "not-json": lambda r: http(leak),
            "not-utf8": lambda r: http(b"\xff\xfe" + leak.encode()),
            "nested": lambda r: http("[" * 100_000),
        }
        for name, make in replies.items():
            with self.subTest(reply=name):
                client = self.peer(lambda request, out, make=make: out.write(make(request)))
                self.assertFails(client.call, "addUri", [URL])
                self.assertEqual(len(self.requests), 1)  # no retry, no second connection

    def test_http_replies_are_validated_and_bounded(self):
        good = json.dumps({"jsonrpc": "2.0", "id": "x", "result": "OK"})
        replies = {
            "no-length": http(good, headers=""),
            "two-lengths": http(good, headers=f"Content-Length: {len(good)}\r\nContent-Length: {len(good)}\r\n"),
            "signed-length": http(good, headers=f"Content-Length: +{len(good)}\r\n"),
            "chunked": http(good, headers=f"Content-Length: {len(good)}\r\nTransfer-Encoding: chunked\r\n"),
            "encoded": http(good, headers=f"Content-Length: {len(good)}\r\nContent-Encoding: gzip\r\n"),
            "cut-short": http(good, headers=f"Content-Length: {len(good) + 10}\r\n"),
            "trailing-bytes": http(good + "extra", headers=f"Content-Length: {len(good)}\r\n"),
            "not-http": b"SSH-2.0-synthetic\r\n\r\n",
            "empty": b"",
        }
        for name, data in replies.items():
            with self.subTest(reply=name):
                client = self.peer(lambda request, out, data=data: out.write(data))
                self.assertFails(client.call, "getVersion")

    def test_size_bounds_end_the_exchange_at_once(self):
        replies = {
            "declared-too-large": http("", headers=f"Content-Length: {rpc.MAX_REPLY + 1}\r\n"),
            "head-too-large": b"HTTP/1.1 200 OK\r\nX-Pad: " + b"a" * (rpc.MAX_HEAD + 1),
        }
        for name, data in replies.items():
            with self.subTest(reply=name):
                def hold(request, out, data=data):
                    out.write(data)
                    self.release.wait(5)  # the connection stays open: only the bound can end the call

                client = self.peer(hold)
                started = time.monotonic()
                self.assertFails(client.call, "getVersion")
                self.assertLess(time.monotonic() - started, 2)

    def test_body_bound_applies_to_valid_replies(self):
        client = self.result("x" * 200)
        self.assertEqual(client.call("getVersion"), "x" * 200)
        with mock.patch.object(rpc, "MAX_REPLY", 100):
            self.assertFails(client.call, "getVersion")

    def test_silent_peer_times_out(self):
        client = self.peer(lambda request, out: self.release.wait(5))
        with mock.patch.object(rpc, "TIMEOUT", 0.2):
            started = time.monotonic()
            self.assertFails(client.call, "getVersion")
        self.assertLess(time.monotonic() - started, 2)

    def test_slow_drip_cannot_outlast_the_deadline(self):
        def drip(request, out):
            out.write(b"HTTP/1.1 200 OK\r\nX-Pad: ")
            while not self.release.wait(0.02):  # each byte beats a per-read timeout
                out.write(b"a")

        client = self.peer(drip)
        with mock.patch.object(rpc, "TIMEOUT", 0.3):
            started = time.monotonic()
            self.assertFails(client.call, "getVersion")
        self.assertLess(time.monotonic() - started, 2)

    def test_refused_connection(self):
        with socket.create_server(("127.0.0.1", 0)) as listener:
            port = listener.getsockname()[1]
        self.assertFails(Rpc(SECRET, "127.0.0.1", port).call, "getVersion")


class SnapshotTests(RpcTestCase):
    def test_one_multicall_carries_the_token_in_each_call(self):
        client = self.lists()
        self.assertEqual(client.snapshot(), {})
        (_, request), = self.requests
        token, keys = f"token:{SECRET}", ["gid", "status", "completedLength", "totalLength", "errorCode", "dir"]
        self.assertEqual(request["method"], "system.multicall")
        self.assertEqual(request["params"], [[
            {"methodName": "aria2.tellActive", "params": [token, keys]},
            {"methodName": "aria2.tellWaiting", "params": [token, 0, 1001, keys]},
            {"methodName": "aria2.tellStopped", "params": [token, 0, 1001, keys]},
        ]])

    def test_rows_keep_only_the_six_fields(self):
        noise = {"files": [{"path": "/downloads/job-1/a.mkv", "uris": [{"uri": URL}]}],
                 "errorMessage": f"failed {URL}", "bittorrent": {}, "connections": "1"}
        client = self.lists(
            active=[row(1, "active", **noise)],
            waiting=[row(2, "waiting"), row(3, "paused", errorCode=None)],
            stopped=[row(4, "complete", errorCode="0"), row(5, "error", errorCode="9", **noise),
                     row(6, "removed", errorCode="31")],
        )
        rows = client.snapshot()
        self.assertEqual(list(rows), [f"{n:016x}" for n in range(1, 7)])
        for gid, item in rows.items():
            self.assertEqual(tuple(item), rpc.KEYS)
            self.assertEqual(item["gid"], gid)
        self.assertEqual(rows["0000000000000001"], {
            "gid": "0000000000000001", "status": "active", "completedLength": "10", "totalLength": "20",
            "errorCode": None, "dir": "/downloads/job-1"})
        self.assertEqual([item["errorCode"] for item in rows.values()], [None, None, None, "0", "9", "31"])
        self.assertNotIn("CANARY", repr(rows))

    def test_full_lists_fail_closed(self):
        full = rpc.BOUND - 1
        client = self.lists(waiting=[row(n, "waiting") for n in range(full)],
                            stopped=[row(full + n, "complete") for n in range(full)])
        self.assertEqual(len(client.snapshot()), 2 * full)
        for name in ("active", "waiting", "stopped"):
            status = {"active": "active", "waiting": "waiting", "stopped": "complete"}[name]
            with self.subTest(truncated=name):
                client = self.lists(**{name: [row(n, status) for n in range(rpc.BOUND)]})
                self.assertFails(client.snapshot)

    def test_duplicate_gids_fail_closed(self):
        cases = {
            "across-lists": {"active": [row(1, "active")], "stopped": [row(1, "complete")]},
            "waiting-and-stopped": {"waiting": [row(2, "paused")], "stopped": [row(2, "removed")]},
            "within-a-list": {"stopped": [row(3, "complete"), row(3, "error")]},
        }
        for name, lists in cases.items():
            with self.subTest(duplicate=name):
                self.assertFails(self.lists(**lists).snapshot)

    def test_malformed_snapshots_fail_closed(self):
        leak = {"code": 1, "message": f"Unauthorized {URL}"}
        good = [[[]], [[]], [[]]]
        results = {
            "inner-error": [[[row(1, "active")]], leak, [[]]],
            "missing-list": good[:2],
            "extra-list": good + [[[]]],
            "unwrapped": [[], [], []],
            "not-a-list": {"0": good},
            "rows-not-a-list": [[{}], [[]], [[]]],
            "row-not-object": [[["0000000000000001"]], [[]], [[]]],
            "wrong-list": [[[row(1, "complete")]], [[]], [[]]],
            "unknown-status": [[[]], [[]], [[row(1, "seeding")]]],
            "short-gid": [[[{**row(1, "active"), "gid": "1"}]], [[]], [[]]],
            "upper-gid": [[[{**row(1, "active"), "gid": "000000000000000A"}]], [[]], [[]]],
            "numeric-length": [[[{**row(1, "active"), "totalLength": 20}]], [[]], [[]]],
            "negative-length": [[[{**row(1, "active"), "completedLength": "-1"}]], [[]], [[]]],
            "text-error-code": [[[]], [[]], [[row(1, "error", errorCode=URL)]]],
            "no-dir": [[[{k: v for k, v in row(1, "active").items() if k != "dir"}]], [[]], [[]]],
            "no-status": [[[{k: v for k, v in row(1, "active").items() if k != "status"}]], [[]], [[]]],
        }
        for name, value in results.items():
            with self.subTest(result=name):
                self.assertFails(self.result(value).snapshot)


if __name__ == "__main__":
    unittest.main()
