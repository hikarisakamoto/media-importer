"""Offline tests for media_inbox.addon: reading the torrent a stream add-on's playback link plays.

Nothing here opens a connection. The reader runs over the cases it shares with the clients' reader
(tests/vectors/torrent_link_vectors.json, which the inbox image's test stage does not hold: there that
one test skips, see test_support); `ask` gets a recorder in place of the request. Every host, hash and
name is made up."""

import hashlib
import json
import unittest
from unittest.mock import Mock

from media_inbox import addon, security
from media_inbox.direct import Probe
from test_support import TORRENT_LINKS as VECTORS, fixture
HASH = "0123456789abcdef0123456789abcdef01234567"
LINK = "https://aio.example.org/playback/opaque-canary/second-canary?name=Show"
WHERE = f"https://comet.example.org/settings-canary/playback/{HASH}/0/8/1/3?torrent_name=Show.S01E03.mkv"
POLICY = security.Policy()


def shown(hint):
    """A Hint in the form the clients' reader prints."""
    if hint is None:
        return ""
    return " ".join(["hash " + hint.hash] + (["name " + hint.name] if hint.name else [])
                    + ([f"episode {hint.episode[0]} {hint.episode[1]}"] if hint.episode else []))


class Reader(unittest.TestCase):
    def test_the_shared_cases(self):
        vectors = json.loads(fixture(self, VECTORS).read_text(encoding="utf-8"))["vectors"]
        self.assertGreaterEqual(len(vectors), 40)
        for vector in vectors:
            with self.subTest(note=vector["note"]):
                self.assertEqual(shown(addon.read(vector["text"])), vector["expect"])

    def test_only_text_within_the_bound_is_read(self):
        for text in (None, b"https://t.example.org/x/" + HASH.encode(), 7, ["https://t.example.org/x/" + HASH]):
            self.assertIsNone(addon.read(text))
        fits = f"https://t.example.org/{'a' * (addon.MAX_TEXT - 63)}/{HASH}"
        self.assertEqual(len(fits), addon.MAX_TEXT)
        self.assertEqual(addon.read(fits), addon.Hint(HASH))
        self.assertIsNone(addon.read(fits.replace("/a", "/aa", 1)))
        for mark in ("\t", "\n", "\x00", "\x7f", "\x1b"):
            self.assertIsNone(addon.read(f"https://t.example.org/x/{HASH}{mark}"))

    def test_a_name_is_compared_by_the_digest_of_its_nfc_form(self):
        self.assertEqual(addon.digest("Café.mkv"), hashlib.sha256("Café.mkv".encode()).hexdigest())
        long = "a" * 251 + ".mkv"
        self.assertEqual(addon.read(f"https://t.example.org/{HASH}/{long}").name, addon.digest(long))
        self.assertIsNone(addon.read(f"https://t.example.org/{HASH}/a{long}").name)  # 256 bytes

    def test_the_episode_of_a_file_name(self):
        for name, expected in (("Show.S01E03.1080p.WEB-GROUP.mkv", (1, 3)), ("show s1e5.mkv", (1, 5)),
                               ("Show.S01E03-720p.mkv", (1, 3)), ("Show.S01E03.S01E03.mkv", (1, 3)),
                               ("Show.S01E03E04.mkv", None), ("Show.S01E03-E04.mkv", None),
                               ("Show.S01E03.S01E04.mkv", None), ("Film.2019.mkv", None),
                               ("Shows01e03.mkv", None), ("Show.S01E03x.mkv", None)):
            with self.subTest(name=name):
                self.assertEqual(addon.episode(name), expected)


class Ask(unittest.TestCase):
    def setUp(self):
        self.resolve = Mock(return_value=["9.9.9.9"])
        self.send = Mock(return_value=Probe(302, {"location": WHERE}))

    def ask(self, link=LINK):
        return addon.ask(link, POLICY, self.resolve, self.send)

    def refused(self, link=LINK, code="link-unreadable"):
        with self.assertRaises(addon.Unresolved) as caught:
            self.ask(link)
        self.assertEqual(caught.exception.args, (code,))

    def test_one_request_to_the_vetted_host_and_nothing_followed(self):
        self.assertEqual(self.ask(), WHERE)
        self.resolve.assert_called_once_with("aio.example.org", 443)
        (method, source, headers), = (call.args for call in self.send.call_args_list)
        self.assertEqual((method, headers), ("GET", {}))
        self.assertEqual(source.destination.url, LINK)
        self.assertEqual([str(address) for address in source.addresses], ["9.9.9.9"])

    def test_every_redirect_status_is_read_and_nothing_else(self):
        for status in (301, 302, 303, 307, 308):
            self.send.return_value = Probe(status, {"location": WHERE})
            self.assertEqual(self.ask(), WHERE)
        for reply in (Probe(200, {"location": WHERE}), Probe(304, {"location": WHERE}), Probe(302, {}),
                      Probe(302, {"location": ""}), Probe(302, {"location": "x" * (addon.MAX_TEXT + 1)}),
                      Probe(404, {}), Probe(500, {"location": WHERE})):
            self.send.return_value = reply
            self.refused()

    def test_only_an_https_playback_link_is_asked(self):
        for link in ("http://aio.example.org/playback/opaque", "https://aio.example.org/stream/opaque",
                     "https://aio.example.org/resolve/opaque", "https://web.stremio.com/#/player/opaque",
                     "https://user:pw@aio.example.org/playback/opaque", "https://aio.example.org:8080/playback/x",
                     "https://aio.localhost/playback/opaque", "https://aio.example.org/playback/a b",
                     "https://aio.example.org/x?next=/playback/opaque", "ftp://aio.example.org/playback/x"):
            with self.subTest(link=link):
                self.refused(link)
        self.resolve.assert_not_called()
        self.send.assert_not_called()
        for link in ("https://aio.example.org/PlayBack/opaque", "https://aio.example.org/a/play%62ack/opaque",
                     "https://aiostreams.elfhosted.com/playback/opaque"):
            with self.subTest(link=link):
                self.assertEqual(self.ask(link), WHERE)

    def test_a_private_or_unknown_host_is_refused_before_any_request(self):
        for answers, code in ((["10.0.0.7"], "address"), (["9.9.9.9", "192.168.1.1"], "address"), ([], "dns")):
            self.resolve.return_value = answers
            with self.assertRaises(security.DestinationError) as caught:
                self.ask()
            self.assertEqual(caught.exception.args, (code,))
        self.send.assert_not_called()

    def test_nothing_of_the_link_is_in_a_refusal(self):
        self.send.return_value = Probe(200, {})
        with self.assertRaises(addon.Unresolved) as caught:
            self.ask()
        self.assertNotIn("canary", repr(caught.exception))


if __name__ == "__main__":
    unittest.main()
