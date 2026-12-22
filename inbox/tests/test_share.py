"""Offline share-preview tests. Bodies are built the way Chrome on Android posts a share; every
value is synthetic. Any attempt to resolve a name or open a socket fails the test."""

import json
import re
import socket
import sys
import types
import unittest
import xml.etree.ElementTree as ElementTree
from pathlib import Path
from unittest import mock
from urllib.parse import quote, urlencode

from media_inbox.security import Policy
from test_support import SHARE_RECIPES, fixture

try:
    from media_inbox import share
except ModuleNotFoundError as error:
    if error.name != "cryptography":
        raise
    # `share` needs only `inputs._direct`, which uses no cipher. Import it over placeholders, then
    # forget them and `media_inbox.inputs`, so tests that need the real library still fail on its absence.
    import media_inbox
    names = ["cryptography", "cryptography.exceptions", "cryptography.hazmat", "cryptography.hazmat.primitives",
             "cryptography.hazmat.primitives.ciphers", "cryptography.hazmat.primitives.ciphers.aead"]
    for name in names:
        sys.modules[name] = types.ModuleType(name)
    sys.modules[names[1]].InvalidTag = type("InvalidTag", (Exception,), {})
    sys.modules[names[5]].AESGCM = object
    try:
        from media_inbox import share
    finally:
        for name in (*names, "media_inbox.inputs"):
            sys.modules.pop(name, None)
        if hasattr(media_inbox, "inputs"):
            del media_inbox.inputs

APP = Path(share.__file__).parent
FORM = "application/x-www-form-urlencoded"
URL = "https://files.example.org/films/Sintel.2010.mkv"
STREAMS = (
    "stremio://detail/movie/tt1727587", "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567",
    "torbox:12345/3", "http://files.example.org/Sintel.mkv", "ftp://files.example.org/Sintel.mkv",
    "https://addon.example.org/stream/movie/tt1727587.json", "https://addon.example.org/STREAMS/x",
    "https://addon.example.org/a/%73tream/x", "https://cdn.example.org/play/abc", "https://cdn.example.org/playback/abc",
    "https://cdn.example.org/resolve/realdebrid/abc", "https://cdn.example.org/hls/master.m3u8",
    "https://cdn.example.org/dash/manifest.mpd?x=1", "https://torbox.app/dashboard/torrents/12345",
    "https://api.torbox.app/v1/api/torrents/requestdl?torrent_id=1&file_id=2", "https://torrentio.strem.fun/x/manifest.json",
    "https://comet.elfhosted.com/x", "https://web.stremio.com/", "https://files.example.org/Sintel.mkv#t=10",
    "https://user:synthetic@files.example.org/Sintel.mkv", "https://files.example.org:8080/Sintel.mkv",
    "https://localhost/Sintel.mkv", "https://2130706433/Sintel.mkv",
)


def body(**fields):
    return urlencode(fields).encode("ascii")


class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.policy = Policy()
        for target in ("getaddrinfo", "create_connection"):
            patcher = mock.patch.object(socket, target, side_effect=AssertionError("network use"))
            patcher.start()
            self.addCleanup(patcher.stop)

    def refused(self, raw, content_type=FORM, code=None):
        with self.assertRaises(ValueError) as caught:
            share.preview(raw, content_type, self.policy)
        if code:
            self.assertEqual(str(caught.exception), code)
        return str(caught.exception)

    def test_android_share_shapes_give_one_url(self):
        for name, fields in {
            "url-only": {"url": URL}, "text-only": {"text": URL}, "title-only": {"title": URL},
            "chrome": {"title": "Sintel (2010) – Durian Open Movie", "text": URL, "url": ""},
            "title-then-link": {"text": f"Sintel é ótimo\n{URL}"}, "link-then-words": {"text": f"{URL} via Example"},
            "same-link-twice": {"title": "Sintel", "text": f"Watch {URL}", "url": URL},
            "padded": {"url": f"  {URL}\n"}, "empty-others": {"title": "", "text": "", "url": URL},
        }.items():
            with self.subTest(shape=name):
                self.assertEqual(share.preview(body(**fields), FORM, self.policy), URL)

    def test_result_is_the_canonical_form(self):
        for given, expected in (
                ("HTTPS://Files.Example.ORG:443/films/Sintel.2010.mkv", URL),
                ("https://files.example.org./films/Sintel.2010.mkv", URL),
                ("https://files.example.org", "https://files.example.org/"),
                ("https://files.example.org:8443/a%20b?sig=Ab%2F1&x=1", "https://files.example.org:8443/a%20b?sig=Ab%2F1&x=1")):
            with self.subTest(given=given):
                self.assertEqual(share.preview(body(text=given), FORM, self.policy), expected)
        # Two spellings of one destination are one link, not an ambiguity.
        self.assertEqual(share.preview(body(url=URL, text="HTTPS://FILES.EXAMPLE.ORG/films/Sintel.2010.mkv"),
                                       FORM, self.policy), URL)

    def test_content_type_is_strict(self):
        raw = body(url=URL)
        for accepted in (FORM, FORM.upper(), FORM + "; charset=utf-8", FORM + ";charset=UTF-8"):
            with self.subTest(content_type=accepted):
                self.assertEqual(share.preview(raw, accepted, self.policy), URL)
        for refused in ("", "text/plain", "application/json", "multipart/form-data; boundary=x",
                        FORM + "; charset=iso-8859-1", FORM + "; boundary=x", FORM + ", text/plain",
                        "application/x-www-form-urlencoded-x"):
            with self.subTest(content_type=refused):
                self.refused(raw, refused, "content-type")

    def test_form_is_strict(self):
        encoded = quote(URL, safe="")
        cases = {
            "empty": (b"", "size"), "oversize": (body(url=URL, text="x" * share.MAX_BYTES), "size"),
            "not-bytes": (body(url=URL).decode(), "size"),
            "raw-utf8": (f"text=é {URL}".encode(), "form"), "bad-escape-utf8": (b"text=%E9&url=" + encoded.encode(), "form"),
            "bare-word": (b"url", "form"), "empty-pair": (b"url=" + encoded.encode() + b"&&text=a", "form"),
            "four-fields": (body(url=URL, text="a", title="b", extra="c"), "form"),
            "json": (json.dumps({"url": URL}).encode(), "form"),
            "duplicate-url": (f"url={encoded}&url={encoded}".encode(), "field"),
            "duplicate-text": (f"text=a&text={encoded}".encode(), "field"),
            "unknown-field": (body(url=URL, category="movie"), "field"), "wrong-case": (body(URL=URL), "field"),
            "nul": (body(text=f"a\0 {URL}"), "characters"), "escape": (body(title="\x1b[31m", url=URL), "characters"),
        }
        for name, (raw, code) in cases.items():
            with self.subTest(form=name):
                self.refused(raw, code=code)
        # A semicolon is not a separator: it stays inside the one value, here as part of the path.
        self.assertEqual(share.preview(f"url={encoded};text=x".encode(), FORM, self.policy), URL + ";text=x")

    def test_no_link_or_more_than_one_is_refused(self):
        other = "https://files.example.org/films/Tears.of.Steel.mkv"
        for name, fields, code in (
                ("no-link", {"title": "Sintel", "text": "a film worth seeing"}, "no-url"),
                ("all-empty", {"title": "", "text": "", "url": ""}, "no-url"),
                ("bare-host", {"text": "files.example.org/Sintel.mkv"}, "no-url"),
                ("two-in-text", {"text": f"{URL} {other}"}, "ambiguous"),
                ("url-and-text-differ", {"url": URL, "text": other}, "ambiguous"),
                ("title-and-url-differ", {"title": other, "url": URL}, "ambiguous"),
                ("query-differs", {"url": URL, "text": URL + "?x=1"}, "ambiguous"),
                ("words-in-url-field", {"url": f"Sintel {URL}"}, "ambiguous"),
                ("two-in-url-field", {"url": f"{URL} {URL}?b"}, "ambiguous"),
                ("trailing-full-stop", {"text": f"Watch {URL}."}, "ambiguous"),
                ("trailing-comma", {"text": f"{URL}, enjoy"}, "ambiguous"),
                ("parentheses", {"text": f"Sintel ({URL})"}, "ambiguous"),
                ("angle-brackets", {"text": f"<{URL}>"}, "ambiguous"),
                ("quoted", {"text": f'"{URL}"'}, "ambiguous"),
                ("glued", {"text": f"link:{URL}"}, "ambiguous")):
            with self.subTest(case=name):
                self.refused(body(**fields), code=code)

    def test_stream_and_unsupported_links_are_refused(self):
        for link in STREAMS:
            for name, fields in (("url", {"url": link}), ("text", {"text": f"Sintel {link}"}),
                                 ("beside-a-good-link", {"url": URL, "text": link})):
                with self.subTest(link=link, where=name):
                    self.refused(body(**fields), code="unsupported")

    def test_errors_never_echo_the_input(self):
        secret = "https://addon.example.org/stream/CANARY-5e1f7a90/key=CANARY-5e1f7a90"
        for raw, kind in ((body(text=secret), FORM), (body(url=URL, text=secret), FORM),
                          (body(url=secret, extra="CANARY-5e1f7a90"), FORM), (body(url=secret), "text/CANARY-5e1f7a90"),
                          (body(text=f"({secret})"), FORM), (b"CANARY-5e1f7a90", FORM)):
            try:
                share.preview(raw, kind, self.policy)
            except ValueError as error:
                self.assertRegex(str(error), r"^[a-z-]{1,20}$")
                self.assertIsNone(error.__cause__)
                self.assertTrue(error.__suppress_context__ or error.__context__ is None)
            else:
                self.fail("accepted")

    def test_preview_stays_https_even_with_http_enabled(self):
        plain = "http://files.example.org/Sintel.mkv"
        self.refused(body(url=plain), code="unsupported")
        with self.assertRaises(ValueError):
            share.preview(body(url=plain), FORM, Policy(allow_http=True))
        self.refused(body(url=URL + ",https://files.example.org/b"), code="ambiguous")


class ClientTests(unittest.TestCase):
    def test_manifest_posts_to_the_share_route(self):
        manifest = json.loads((APP / "manifest.webmanifest").read_text())
        self.assertEqual(manifest["share_target"], {
            "action": "/share", "method": "POST", "enctype": FORM,
            "params": {"title": "title", "text": "text", "url": "url"}})
        self.assertEqual(set(manifest["share_target"]["params"].values()), share.FIELDS)
        self.assertEqual((manifest["start_url"], manifest["scope"], manifest["id"]), ("/", "/", "/"))
        self.assertEqual(manifest["display"], "standalone")
        for icon in manifest["icons"]:
            self.assertEqual(icon["src"], "/icon.svg")
        self.assertNotIn("://", json.dumps(manifest))  # nothing points outside the origin
        self.assertNotIn("?", json.dumps(manifest))

    def test_icon_is_a_self_contained_svg(self):
        text = (APP / "icon.svg").read_text()
        root = ElementTree.fromstring(text)
        self.assertEqual(root.tag, "{http://www.w3.org/2000/svg}svg")
        self.assertEqual(root.get("viewBox"), "0 0 512 512")
        self.assertEqual(text.count("://"), 1)  # the namespace only
        for element in root.iter():
            self.assertIn(element.tag.split("}")[1], {"svg", "g", "rect", "path"})
            self.assertFalse([name for name in element.attrib if name.startswith("on") or "href" in name])

    def test_bookmarklet_opens_the_blank_page_and_carries_nothing(self):
        link = share.bookmarklet("https://media.example.test")
        self.assertEqual(link, "javascript:void(window.open('https://media.example.test/','_blank','noopener'))")
        for word in ("location", "document", "?", "#", "token", "fetch", "cookie", "encodeURI", "+"):
            self.assertNotIn(word, link)
        self.assertIn(":8443/'", share.bookmarklet("https://inbox.example.org:8443"))
        for origin in ("", "http://media.example.test", "https://media.example.test/", "https://a/b", "https://a?b=1",
                       "https://user@a.example", "https://a.example');alert(1);('", "https://A.example", "javascript:x"):
            with self.subTest(origin=origin):
                self.assertRaises(ValueError, share.bookmarklet, origin)

    def test_shortcut_filter_never_passes_what_the_preview_refuses_here(self):
        refuse = re.compile(share.SHORTCUT_REFUSE, re.I)

        def sends(link):  # the Shortcut's two tests, in order
            return link.startswith("https://") and not refuse.search(link)
        ordinary = (URL, "https://files.example.org:8443/a%20b?sig=Ab%2F1&x=1", "https://example.com/resource",
                    "https://streams.example.org/films/player.mkv", "https://cdn.example.org/display/a.mkv")
        for link in ordinary:
            with self.subTest(link=link):
                self.assertTrue(sends(link))
                self.assertEqual(share.preview(body(url=link), FORM, Policy()), link)
        server_only = {"https://files.example.org:8080/Sintel.mkv",
                       "https://localhost/Sintel.mkv", "https://2130706433/Sintel.mkv"}
        for link in STREAMS:
            with self.subTest(link=link):
                self.assertEqual(sends(link), link in server_only)

    def test_recipes_in_the_document_match_the_code(self):
        text = fixture(self, SHARE_RECIPES).read_text()
        self.assertIn(share.SHORTCUT_REFUSE, text)
        self.assertIn(share.bookmarklet("https://media.example.test"), text)


if __name__ == "__main__":
    unittest.main()
