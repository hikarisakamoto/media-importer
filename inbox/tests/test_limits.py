"""Offline runtime-limit tests: a real queue in a temporary folder and a recording stand-in for
the RPC client. Nothing contacts aria2."""

import tempfile
import unittest
from pathlib import Path

from media_inbox.db import Queue
from media_inbox.limits import LimitError, Limits
from media_inbox.rpc import RpcError


class FakeRpc:
    def __init__(self, reply="OK"):
        self.calls, self.reply, self.before = [], reply, None

    def call(self, method, *args):
        if self.before:
            self.before()
        self.calls.append((method, *args))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def options(concurrent, bytes_per_second):
    return ("changeGlobalOption", {"max-concurrent-downloads": concurrent,
                                   "max-overall-download-limit": bytes_per_second})


class LimitsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "db"
        self.rpc = FakeRpc()
        self.limits = Limits(Queue(self.path), self.rpc)

    def restarted(self, rpc=None):
        """Fresh objects on the same file, as after an inbox restart."""
        return Limits(Queue(self.path), rpc or self.rpc)

    def store(self, key, value):
        with Queue(self.path)._write() as db:
            db.execute("INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)", (key, value))

    def test_defaults_without_rpc(self):
        self.assertEqual(self.limits.get(), {"max_concurrent": 2, "max_download_mbps": 0})
        self.assertEqual(self.rpc.calls, [])

    def test_set_saves_then_applies_decimal_strings(self):
        seen = []
        self.rpc.before = lambda: seen.append(self.restarted().get())  # what is durable when the RPC is sent
        expected = {"max_concurrent": 3, "max_download_mbps": 40}
        self.assertEqual(self.limits.set(3, 40), expected)
        self.assertEqual(seen, [expected])
        self.assertEqual(self.rpc.calls, [options("3", "5000000")])
        self.assertEqual(self.limits.get(), expected)
        self.assertEqual(self.restarted().get(), expected)

    def test_zero_mbps_is_unlimited_and_bounds_are_inclusive(self):
        self.assertEqual(self.limits.set(1, 0), {"max_concurrent": 1, "max_download_mbps": 0})
        self.assertEqual(self.limits.set(10, 10_000), {"max_concurrent": 10, "max_download_mbps": 10_000})
        self.assertEqual(self.rpc.calls, [options("1", "0"), options("10", "1250000000")])
        self.assertEqual(self.restarted().get(), {"max_concurrent": 10, "max_download_mbps": 10_000})

    def test_only_integers_in_range_are_accepted(self):
        self.limits.set(3, 40)
        self.rpc.calls.clear()
        for value in (True, False, 2.0, "2", b"2", None, [2], 0, -1, 11, 2**31):
            with self.subTest(max_concurrent=value):
                with self.assertRaises(LimitError) as caught:
                    self.limits.set(value, 40)
                self.assertEqual(str(caught.exception), "max_concurrent")
        for value in (True, False, 40.0, 40.5, "40", None, -1, 10_001, 2**31):
            with self.subTest(max_download_mbps=value):
                with self.assertRaises(LimitError) as caught:
                    self.limits.set(3, value)
                self.assertEqual(str(caught.exception), "max_download_mbps")
        with self.assertRaises(LimitError):
            self.limits.set(0, 5)  # one bad value keeps the other from being saved
        self.assertEqual(self.rpc.calls, [])
        self.assertEqual(self.restarted().get(), {"max_concurrent": 3, "max_download_mbps": 40})

    def test_apply_resends_saved_limits_after_restart(self):
        self.limits.set(1, 200)
        rpc = FakeRpc()
        self.assertEqual(self.restarted(rpc).apply(), {"max_concurrent": 1, "max_download_mbps": 200})
        self.assertEqual(rpc.calls, [options("1", "25000000")])

    def test_apply_sends_defaults_when_nothing_is_saved(self):
        self.assertEqual(self.limits.apply(), {"max_concurrent": 2, "max_download_mbps": 0})
        self.assertEqual(self.rpc.calls, [options("2", "0")])

    def test_one_saved_key_keeps_the_other_default(self):
        self.store("max_download_mbps", "40")
        self.store("imports_paused", "true")  # another component's setting is left alone
        self.assertEqual(self.limits.apply(), {"max_concurrent": 2, "max_download_mbps": 40})
        self.assertEqual(self.rpc.calls, [options("2", "5000000")])

    def test_failed_rpc_keeps_the_saved_limits_for_reapply(self):
        for reply in (RpcError(), "NO", None):
            with self.subTest(reply=reply):
                with self.assertRaises(RpcError):
                    self.restarted(FakeRpc(reply)).set(3, 40)
                self.assertEqual(self.restarted().get(), {"max_concurrent": 3, "max_download_mbps": 40})
                with self.assertRaises(RpcError):
                    self.restarted(FakeRpc(reply)).apply()
        self.assertEqual(self.limits.apply(), {"max_concurrent": 3, "max_download_mbps": 40})
        self.assertEqual(self.rpc.calls, [options("3", "5000000")])

    def test_invalid_saved_value_fails_closed(self):
        for key, value in (("max_concurrent", "two"), ("max_concurrent", "02"), ("max_concurrent", "0"),
                           ("max_concurrent", "11"), ("max_concurrent", ""), ("max_concurrent", " 2"),
                           ("max_download_mbps", "-1"), ("max_download_mbps", "40.0"),
                           ("max_download_mbps", "10001"), ("max_download_mbps", "٤٠")):
            with self.subTest(key=key, value=value):
                self.store(key, value)
                for call in (self.limits.get, self.limits.apply):
                    with self.assertRaises(LimitError) as caught:
                        call()
                    self.assertEqual(str(caught.exception), key)
                self.store(key, "5")
        self.assertEqual(self.rpc.calls, [])
        self.assertEqual(self.limits.set(2, 0), {"max_concurrent": 2, "max_download_mbps": 0})  # repairable


if __name__ == "__main__":
    unittest.main()
