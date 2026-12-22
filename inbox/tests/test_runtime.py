"""Service supervision and startup boundaries without external dependencies."""

import contextlib
import io
import sqlite3
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from media_inbox import runtime
from media_inbox.auth import Request
from media_inbox.db import Conflict
from media_inbox.providers import ProviderError
from media_inbox.rpc import RpcError
from media_inbox.settings import ConfigError, Settings
from media_inbox.torbox import TorBox

KEY = "synthetic-only-fixture-key"


class Server:
    def __init__(self):
        self.closed = threading.Event()

    def serve_forever(self):
        self.closed.wait(5)

    def shutdown(self):
        self.closed.set()


class RuntimeTest(unittest.TestCase):
    def test_closed_gate_prevents_dns_and_disabled_provider_never_queues(self):
        settings = Settings.from_env({"PUBLIC_ORIGIN": "https://inbox.example.org",
                                      "LIBRARY_ID": "a" * 32})
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for index, key in enumerate(("inbox_secret_key", "aria2_rpc_secret", "inbox_link_key")):
                (root / key).write_text(str(index) * 64)
            (root / "providers").write_text('[torbox]\napi_key = "synthetic-only-fixture-key"')
            (root / "providers").chmod(0o600)
            with patch.object(runtime.Library, "refresh"):
                jobs, _ = runtime.assemble(settings, root, root)
            owner = Request(origin=settings.public_origin, restricted_setup=True)
            jobs.auth.setup(owner, "fixture-owner-password")
            cookie = jobs.auth.login(owner, password="fixture-owner-password")
            request = Request(origin=owner.origin, cookie=cookie.partition("=")[2].partition(";")[0])
            with patch.object(runtime.egress, "enforced", return_value=False), \
                    patch.object(runtime.security, "system_resolve") as resolve:
                for body, expected in ((b'{"url":"https://files.example.org/fixture.mp4"}', 503),
                                       (b'{"url":"torbox:42/3"}', 422)):
                    status, _ = jobs.handle(request, "POST", "/api/v1/jobs", io.BytesIO(body), len(body))
                    self.assertEqual(status, expected)
                resolve.assert_not_called()
            self.assertFalse(list(jobs.queue.pending()))

    def test_engine_rpc_target_follows_the_settings(self):
        env = {"PUBLIC_ORIGIN": "https://inbox.example.org", "LIBRARY_ID": "a" * 32}
        with TemporaryDirectory() as folder:
            root = Path(folder)
            for index, key in enumerate(("inbox_secret_key", "aria2_rpc_secret", "inbox_link_key")):
                (root / key).write_text(str(index) * 64)
            (root / "providers").write_text("")
            (root / "providers").chmod(0o600)
            for extra, target in (({}, ("engine-rpc", 6800)),
                                  ({"ARIA2_RPC_HOST": "aria2.internal", "ARIA2_RPC_PORT": "16800"},
                                   ("aria2.internal", 16800))):
                with self.subTest(target=target), patch.object(runtime.Library, "refresh"):
                    jobs, _ = runtime.assemble(Settings.from_env(env | extra), root, root)
                    self.assertEqual((jobs.driver.rpc._host, jobs.driver.rpc._port), target)

    def test_bad_gateway_or_unsupported_mode_stops_before_state_access(self):
        for gateway in ("", "proxy", "0.0.0.0", "224.1.1.1", "127.0.0.1/8"):
            with self.subTest(gateway=gateway), self.assertRaisesRegex(ConfigError, "INBOX_GATEWAY"):
                runtime.serve(None, {"INBOX_GATEWAY": gateway}, Path("/missing"))
        settings = SimpleNamespace(import_auto_accept=False, torbox_auth="bearer")
        with self.assertRaisesRegex(ConfigError, "TORBOX_AUTH"):
            runtime.assemble(settings, Path("/missing"), Path("/missing"))

    def test_a_newer_database_stops_startup_with_one_line_naming_both_versions(self):
        env = {"PUBLIC_ORIGIN": "https://inbox.example.org", "LIBRARY_ID": "a" * 32}
        with TemporaryDirectory() as folder:
            root, state = Path(folder, "secrets"), Path(folder, "state")
            root.mkdir()
            state.mkdir()
            for index, key in enumerate(("inbox_secret_key", "aria2_rpc_secret", "inbox_link_key")):
                (root / key).write_text(str(index) * 64)
            (root / "providers").write_text("")
            (root / "providers").chmod(0o600)
            db = sqlite3.connect(state / "inbox.sqlite")
            db.execute("PRAGMA user_version=8")
            db.close()
            # serve() sets the umask and signal handlers for the process: keep this test from changing them.
            with patch.object(runtime, "Path", return_value=state), \
                    patch.object(runtime.os, "umask"), patch.object(runtime.signal, "signal"), \
                    patch.object(runtime.Library, "refresh"), \
                    patch.object(runtime, "Listener") as listener, \
                    contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(runtime.serve(Settings.from_env(env), {"INBOX_GATEWAY": "10.90.0.2"}, root), 1)
            listener.assert_not_called()
            self.assertEqual(errors.getvalue().splitlines(),
                             ["media-inbox: database schema version 8 is not supported: "
                              "this release opens versions 0 to 7"])

    def test_dependency_retry_and_clean_stop(self):
        stop, server = threading.Event(), Server()
        calls = []

        def task():
            calls.append(1)
            if len(calls) == 1:
                raise RpcError
            stop.set()

        self.assertEqual(runtime.run(server, [(task, .01)], stop), 0)
        self.assertTrue(server.closed.is_set())
        self.assertEqual(len(calls), 2)

    def test_fatal_worker_error_stops_service_without_exception_details(self):
        stop, server = threading.Event(), Server()

        def task():
            raise RuntimeError("private-canary")

        with contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(runtime.run(server, [(task, 60)], stop), 1)
        self.assertTrue(server.closed.is_set())
        self.assertNotIn("private-canary", errors.getvalue())


class ProviderAssembly(unittest.TestCase):
    """The provider worker exists only when its mode, both injected objects and a key all agree."""

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root, self.state = Path(folder.name, "secrets"), Path(folder.name, "state")
        self.root.mkdir()
        self.state.mkdir()
        for index, key in enumerate(("inbox_secret_key", "aria2_rpc_secret", "inbox_link_key")):
            (self.root / key).write_text(str(index) * 64)
        self.providers(f'[torbox]\napi_key = "{KEY}"')
        self.api, self.relay = Mock(name="api"), Mock(name="relay")
        refresh = patch.object(runtime.Library, "refresh")
        refresh.start()
        self.addCleanup(refresh.stop)

    def providers(self, text):
        (self.root / "providers").write_text(text)
        (self.root / "providers").chmod(0o600)

    def assemble(self, auth, **injected):
        env = {"PUBLIC_ORIGIN": "https://inbox.example.org", "LIBRARY_ID": "a" * 32, "TORBOX_AUTH": auth}
        if auth != "disabled":
            env |= {"TORBOX_LIFETIME_SECONDS": "600", "RELAY_BIND": "10.90.1.3", "RELAY_PEER": "10.90.1.2"}
        return runtime.assemble(Settings.from_env(env), self.root, self.state, **injected)

    def untouched(self):
        self.assertEqual(self.api.mock_calls + self.relay.mock_calls, [])

    def refused(self, error, auth, **injected):
        with self.assertRaises(error) as caught:
            self.assemble(auth, **injected)
        self.assertNotIn(KEY, str(caught.exception))
        self.assertEqual(list(self.state.iterdir()), [])  # refused before any state is opened
        self.untouched()

    def test_the_enabled_mode_requires_both_objects(self):
        for injected in ({}, {"api": self.api}, {"relay": self.relay},
                         {"api": self.api, "relay": None}, {"api": None, "relay": self.relay}):
            with self.subTest(given=sorted(injected)):
                self.refused(ConfigError, "query", **injected)

    def test_the_disabled_mode_refuses_any_object(self):
        for injected in ({"api": self.api}, {"relay": self.relay}, {"api": self.api, "relay": self.relay}):
            with self.subTest(given=sorted(injected)):
                self.refused(ConfigError, "disabled", **injected)
        jobs, _ = self.assemble("disabled")
        self.assertIsNone(jobs.torbox)
        self.assertIsNone(jobs.providers.torbox)

    def test_the_enabled_mode_requires_a_valid_provider_key(self):
        for text in ("", "[torbox]\n", '[torbox]\napi_key = "short"', '[torbox]\napi_key = "<api-key>"',
                     '[torbox]\napi_key = ""', "[torbox]\napi_key = 7", None):
            if text is None:
                (self.root / "providers").unlink()
            else:
                self.providers(text)
            with self.subTest(providers=text):
                self.refused(ProviderError, "query", api=self.api, relay=self.relay)

    def test_both_objects_reach_the_provider_worker_unchanged(self):
        jobs, _ = self.assemble("query", api=self.api, relay=self.relay)
        worker = jobs.torbox
        self.assertIsInstance(worker, TorBox)
        self.assertIs(worker.api, self.api)
        self.assertIs(worker.relay, self.relay)
        self.assertIs(worker.driver, jobs.driver)
        self.assertIs(worker.inputs, jobs.inputs)
        self.assertEqual(worker.settings.torbox_auth, "query")
        self.assertEqual(Path(worker.secret), self.root / "providers")
        self.assertIsNotNone(jobs.providers.torbox)
        self.untouched()  # assembling calls neither the provider nor the relay


    # The direct pass and the provider pass run independently in the worker's processing task.
    def process(self, direct_error=None, provider_error=None):
        with patch.object(runtime, "Direct") as direct, patch.object(runtime, "TorBox") as provider, \
                patch.object(runtime, "Limits"), patch.object(runtime, "Organiser"):
            direct.return_value.tick.side_effect = direct_error
            provider.return_value.tick.side_effect = provider_error
            _, tasks = self.assemble("query", api=self.api, relay=self.relay)
            process = dict((interval, work) for work, interval in tasks)[5]
            try:
                process()
            finally:
                self.ticks = (direct.return_value.tick.call_count, provider.return_value.tick.call_count)

    def test_a_fault_in_the_direct_pass_does_not_skip_the_provider_pass(self):
        for error in (Conflict("Unsafe staging path"), RpcError(), OSError(5, "I/O"), sqlite3.OperationalError()):
            with self.subTest(error=type(error).__name__):
                with self.assertRaises(type(error)) as caught:
                    self.process(direct_error=error)
                self.assertIs(caught.exception, error)        # still reported to the periodic runner
                self.assertEqual(self.ticks, (1, 1))

    def test_the_first_fault_is_raised_after_both_passes(self):
        first, second = RpcError(), OSError(28, "No space left")
        with self.assertRaises(RpcError) as caught:
            self.process(direct_error=first, provider_error=second)
        self.assertIs(caught.exception, first)
        self.assertEqual(self.ticks, (1, 1))
        with self.assertRaises(OSError):
            self.process(provider_error=second)
        self.assertEqual(self.ticks, (1, 1))

    def test_a_programming_error_still_stops_at_once(self):
        with self.assertRaises(TypeError):
            self.process(direct_error=TypeError("fixture"))
        self.assertEqual(self.ticks, (1, 0))
