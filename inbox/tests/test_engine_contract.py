"""Numbers the inbox and the engine's configuration must agree on, read from `engine/aria2.conf`.

The engine is a separate image, so nothing at run time ties these values together; these tests do.
Outside the inbox image the configuration file must exist; inside it the tests skip (test_support).
"""

import time
import unittest

from media_inbox import rpc, torbox
from media_inbox.relay import Relay
from media_inbox.settings import ConfigError, Settings
from test_support import ROOT, fixture

ENGINE_CONF = ROOT / "engine" / "aria2.conf"
ENV = {"LIBRARY_ID": "37d35b16-9752-4c72-8503-84d0e06b445a", "PUBLIC_ORIGIN": "https://media.example.test"}


def engine_options(test):
    options = {}
    for line in fixture(test, ENGINE_CONF).read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            key, _, value = line.partition("=")
            test.assertNotIn(key, options)
            options[key] = value
    return options


class EngineContract(unittest.TestCase):
    def test_bound_is_one_more_than_the_engines_stopped_results(self):
        # A full page (BOUND rows) means more may exist, so the snapshot fails closed; the engine keeps
        # at most max-download-result stopped rows, so a complete list is always shorter than BOUND.
        self.assertEqual(rpc.BOUND, int(engine_options(self)["max-download-result"]) + 1)

    def test_four_relay_streams_in_every_place(self):
        # The relation found: the relay serves at most RELAY_STREAMS upstream streams; TORBOX_SPLITS, the
        # connections one provider transfer may open, accepts at most RELAY_STREAMS; and the engine's own
        # per-download ceiling (max-connection-per-server, split) is the same number. All are 4. The total
        # over several transfers is kept within RELAY_STREAMS by the provider adapter, not by the engine.
        options = engine_options(self)
        relay = Relay(time.time)
        try:
            slots = 0
            while relay.slots.acquire(False):
                slots += 1
        finally:
            relay.server_close()
        accepted = [n for n in range(1, 10) if self._splits_accepted(n)]
        self.assertEqual(torbox.RELAY_STREAMS, 4)
        self.assertEqual(slots, torbox.RELAY_STREAMS)
        self.assertEqual(max(accepted), torbox.RELAY_STREAMS)
        self.assertEqual(accepted, list(range(1, torbox.RELAY_STREAMS + 1)))
        self.assertEqual(int(options["max-connection-per-server"]), torbox.RELAY_STREAMS)
        self.assertEqual(int(options["split"]), torbox.RELAY_STREAMS)

    @staticmethod
    def _splits_accepted(n):
        try:
            return Settings.from_env(ENV | {"TORBOX_SPLITS": str(n)}).torbox_splits == n
        except ConfigError:
            return False


if __name__ == "__main__":
    unittest.main()
