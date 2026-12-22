"""Offline destination-validation tests. Names and addresses are synthetic;
DNS and sockets are patched so that any real lookup or connection fails the test."""

import ipaddress
import socket
import ssl
import unittest
from unittest import mock

from media_inbox import security
from media_inbox.security import DestinationError, Policy, Reply

POLICY = Policy()
HTTP_POLICY = Policy(allow_http=True)
PUBLIC_V4 = "9.9.9.9"
PUBLIC_V6 = "2620:fe::9"

FORBIDDEN = [
    "127.0.0.1", "0.0.0.0", "10.0.0.1", "10.0.0.9", "172.16.0.1", "192.168.1.1",
    "100.64.0.1", "100.100.100.100", "169.254.169.254", "192.0.2.1", "198.18.0.1",
    "224.0.0.1", "239.255.255.250", "240.0.0.1", "255.255.255.255",
    "::", "::1", "fe80::1", "fe80::1%eth0", "fc00::1", "fd12:3456::1", "fec0::1",
    "ff02::1", "ff0e::1", "2001:db8::1",
    "::ffff:127.0.0.1", "::ffff:10.0.0.1", "::ffff:9.9.9.9",  # mapped, even to a public address
    "::9.9.9.9", "64:ff9b::909:909", "64:ff9b:1::1", "2002:909:909::1",
    "2001:0:4136:e378:8000:63bf:3fff:fdd2",
]


def resolver(table):
    """A fake resolver: each name maps to a list of answers, or to a list of such lists
    consumed one per lookup (a DNS change between lookups)."""
    calls = []

    def resolve(host, port):
        calls.append(host)
        answers = table[host]
        if answers and isinstance(answers[0], list):
            return answers.pop(0)
        return answers
    resolve.calls = calls
    return resolve


class Recorder:
    """A fake Requester: replies by URL and records every hop it is asked to fetch."""

    def __init__(self, replies):
        self.replies = replies
        self.calls = []

    def __call__(self, vetted, headers):
        self.calls.append((vetted.destination.url, vetted.addresses, dict(headers)))
        return self.replies.get(vetted.destination.url, Reply(200))


class OfflineTestCase(unittest.TestCase):
    def setUp(self):
        def refuse(*args, **kwargs):
            raise AssertionError("network used")
        for name in ("getaddrinfo", "create_connection"):
            patcher = mock.patch.object(security.socket, name, side_effect=refuse)
            patcher.start()
            self.addCleanup(patcher.stop)

    def assertRejected(self, code, call, *args, **kwargs):
        with self.assertRaises(DestinationError) as caught:
            call(*args, **kwargs)
        self.assertEqual(str(caught.exception), code)


class ParseTests(OfflineTestCase):
    def test_accepts_public_https(self):
        d = security.parse("https://CDN.Example.net./dl/file.mkv?token=x#frag", POLICY)
        self.assertEqual((d.scheme, d.host, d.port, d.target), ("https", "cdn.example.net", 443, "/dl/file.mkv?token=x"))
        self.assertEqual(d.url, "https://cdn.example.net/dl/file.mkv?token=x")
        self.assertEqual(security.parse("https://cdn.example.net:8443", POLICY).url, "https://cdn.example.net:8443/")
        self.assertEqual(security.parse("http://cdn.example.net/a", HTTP_POLICY).port, 80)
        self.assertEqual(security.parse(f"https://[{PUBLIC_V6}]/a", POLICY).url, f"https://[{PUBLIC_V6}]/a")

    def test_rejects_schemes(self):
        for url in ["http://cdn.example.net/a", "ftp://cdn.example.net/a", "file:///etc/passwd",
                    "stremio://detail/movie/x", "magnet:?xt=urn:btih:00", "javascript:alert(1)", "//cdn.example.net/a"]:
            with self.subTest(url=url):
                self.assertRejected("scheme", security.parse, url, POLICY)

    def test_rejects_credentials(self):
        for url in ["https://user:pass@cdn.example.net/", "https://user@cdn.example.net/",
                    "https://@cdn.example.net/", "https://cdn.example.net@10.0.0.1/"]:
            with self.subTest(url=url):
                self.assertRejected("credentials", security.parse, url, POLICY)

    def test_rejects_ports(self):
        for url in ["https://cdn.example.net:22/", "https://cdn.example.net:0/", "https://cdn.example.net:65536/",
                    "https://cdn.example.net:/", "https://cdn.example.net:x/", "http://cdn.example.net:6800/"]:
            with self.subTest(url=url):
                self.assertRejected("port", security.parse, url, HTTP_POLICY)
        self.assertRejected("port", security.parse, "https://cdn.example.net/", Policy(allowed_ports=frozenset({8443})))

    def test_rejects_alternate_and_internal_hosts(self):
        for host in ["2130706433", "0x7f000001", "0x7f.0.0.1", "0177.0.0.1", "127.1", "10.1", "017700000001",
                     "1.2.3.4.5", "localhost", "a.localhost", "nas.local", "nas.home.arpa", "router.lan",
                     "1.0.0.127.in-addr.arpa", "x.onion", "metadata.google.internal", "media.example.test",
                     "under_score.example.net", "-bad.example.net", "[::1", "[v1.x]", "[fe80::1%25eth0]"]:
            with self.subTest(host=host):
                self.assertRejected("host", security.parse, f"https://{host}/a", POLICY)
        self.assertRejected("host", security.parse, "https:///a", POLICY)

    def test_rejects_ambiguous_characters(self):
        for url in ["https://cdn.example.net/a b", "https://cdn.example.net\\@10.0.0.1/", "https://cdn.example.net/\t",
                    "https://cdn.exämple.net/", "https://cdn.example.net/\x00", "https://cdn.example.net\n/"]:
            with self.subTest(url=url):
                self.assertRejected("characters", security.parse, url, POLICY)

    def test_rejects_public_addon_and_wrapper_urls(self):
        for url in ["https://aiostreams.elfhosted.com/playback/opaque/file.mkv", "https://elfhosted.com/x",
                    "https://comet.elfhosted.com/cfg/playback/hash/0/0", "https://web.stremio.com/#/player/eJw",
                    "https://torrentio.strem.fun/resolve/torbox/k/hash/0/0/f.mkv",
                    "https://addon.example.net/prefix/playback/a/b/c", "https://addon.example.net/Resolve/x"]:
            with self.subTest(url=url):
                self.assertRejected("addon", security.parse, url, POLICY)

    def test_error_never_contains_the_url(self):
        secret = "s3cr3tT0kenValue1234567890"
        with self.assertRaises(DestinationError) as caught:
            security.parse(f"https://user:{secret}@cdn.example.net/{secret}", POLICY)
        self.assertNotIn(secret, str(caught.exception))
        self.assertNotIn(secret, repr(caught.exception))


class AddressTests(OfflineTestCase):
    def test_forbidden_addresses(self):
        for text in FORBIDDEN:
            with self.subTest(address=text):
                self.assertRejected("address", security.check_address, ipaddress.ip_address(text))

    def test_is_global_alone_is_insufficient(self):
        for text in ["::ffff:9.9.9.9", "64:ff9b::909:909", "::9.9.9.9", "ff0e::1", "224.0.0.1", "fec0::1"]:
            with self.subTest(address=text):
                self.assertTrue(ipaddress.ip_address(text).is_global)
                self.assertRejected("address", security.check_address, ipaddress.ip_address(text))

    def test_public_addresses(self):
        for text in [PUBLIC_V4, PUBLIC_V6, "1.1.1.1", "2606:4700:4700::1111"]:
            with self.subTest(address=text):
                security.check_address(ipaddress.ip_address(text))


class VetTests(OfflineTestCase):
    def destination(self, host="cdn.example.net"):
        return security.parse(f"https://{host}/f.mkv", POLICY)

    def test_all_answers_public(self):
        resolve = resolver({"cdn.example.net": [PUBLIC_V4, PUBLIC_V6, PUBLIC_V4]})
        vetted = security.vet(self.destination(), resolve)
        self.assertEqual(vetted.addresses, (ipaddress.ip_address(PUBLIC_V4), ipaddress.ip_address(PUBLIC_V6)))

    def test_any_forbidden_answer_rejects(self):
        for answers in ([PUBLIC_V4, "fd00::1"], ["10.0.0.9", PUBLIC_V6], [PUBLIC_V4, "::ffff:127.0.0.1"],
                        [PUBLIC_V6, "100.64.0.1"], [PUBLIC_V4, "169.254.169.254"], *([a] for a in FORBIDDEN)):
            with self.subTest(answers=answers):
                resolve = resolver({"cdn.example.net": list(answers)})
                self.assertRejected("address", security.vet, self.destination(), resolve)

    def test_dns_failures(self):
        def fail(host, port):
            raise socket.gaierror("synthetic")
        self.assertRejected("dns", security.vet, self.destination(), fail)
        self.assertRejected("dns", security.vet, self.destination(), resolver({"cdn.example.net": []}))
        self.assertRejected("dns", security.vet, self.destination(), resolver({"cdn.example.net": ["not-an-ip"]}))

    def test_literal_is_not_resolved(self):
        resolve = resolver({})
        vetted = security.vet(self.destination(PUBLIC_V4), resolve)
        self.assertEqual(vetted.addresses, (ipaddress.ip_address(PUBLIC_V4),))
        self.assertEqual(resolve.calls, [])
        self.assertRejected("address", security.vet, self.destination("10.0.0.9"), resolve)

    def test_system_resolver_reads_every_answer(self):
        infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_V4, 443)),
                 (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fd00::1", 443, 0, 0))]
        with mock.patch.object(security.socket, "getaddrinfo", return_value=infos) as lookup:
            self.assertRejected("address", security.vet, self.destination())
        lookup.assert_called_once_with("cdn.example.net", 443, type=socket.SOCK_STREAM)


class FollowTests(OfflineTestCase):
    START = "https://cdn.example.net/f.mkv"

    def run_chain(self, replies, table, policy=POLICY, headers=None):
        request = Recorder(replies)
        resolve = resolver({"cdn.example.net": [PUBLIC_V4], "mirror.example.org": [PUBLIC_V6]} | table)
        return request, resolve, lambda: security.follow(self.START, policy, request, resolve, headers)

    def test_direct_success(self):
        request, _, run = self.run_chain({}, {})
        self.assertEqual(run().destination.url, self.START)
        self.assertEqual(len(request.calls), 1)

    def test_safe_redirects(self):
        replies = {self.START: Reply(302, "https://mirror.example.org/x?sig=1"),
                   "https://mirror.example.org/x?sig=1": Reply(307, "/final.mkv")}
        request, _, run = self.run_chain(replies, {})
        final = run()
        self.assertEqual(final.destination.url, "https://mirror.example.org/final.mkv")
        self.assertEqual(final.addresses, (ipaddress.ip_address(PUBLIC_V6),))
        self.assertEqual(len(request.calls), 3)

    def test_http_upgrade_allowed(self):
        request = Recorder({"http://cdn.example.net/f": Reply(301, "https://cdn.example.net/f")})
        resolve = resolver({"cdn.example.net": [PUBLIC_V4]})
        final = security.follow("http://cdn.example.net/f", HTTP_POLICY, request, resolve)
        self.assertEqual(final.destination.scheme, "https")

    def test_unsafe_hop_is_never_requested(self):
        cases = [
            ("address", "https://10.0.0.9/", {}),
            ("address", "https://[::ffff:10.0.0.9]/", {}),
            ("address", "https://[64:ff9b::a00:9]/", {}),
            ("host", "https://2130706433/", {}),
            ("host", "https://nas.home.arpa/", {}),
            ("address", "https://rebind.example.org/", {"rebind.example.org": ["192.168.1.1"]}),
            ("address", "https://mixed.example.org/", {"mixed.example.org": [PUBLIC_V4, "fd00::9"]}),
            ("address", "https://mixed.example.org/", {"mixed.example.org": ["10.0.0.1", PUBLIC_V6]}),
            ("downgrade", "http://mirror.example.org/x", {}),
            ("port", "https://mirror.example.org:22/x", {}),
            ("scheme", "file:///etc/passwd", {}),
            ("scheme", "ftp://mirror.example.org/x", {}),
            ("credentials", "https://u:p@mirror.example.org/x", {}),
            ("addon", "https://aiostreams.elfhosted.com/playback/x", {}),
            ("addon", "https://mirror.example.org/resolve/torbox/k/h/0", {}),
            ("addon", "/prefix%2fplay%62ack%2fopaque", {}),
            ("redirect", "https://[broken/opaque", {}),
            ("redirect", "/path\nmore", {}),
            ("redirect", None, {}),
            ("redirect", "", {}),
        ]
        for code, location, table in cases:
            with self.subTest(location=location):
                request, resolve, run = self.run_chain({self.START: Reply(302, location)}, table, HTTP_POLICY)
                self.assertRejected(code, run)
                self.assertEqual([c[0] for c in request.calls], [self.START])

    def test_dns_change_between_hops(self):
        # Public at the first lookup, internal at the second: the redirect back to the
        # same name is re-resolved and stopped; the first request used the vetted address.
        table = {"cdn.example.net": [[PUBLIC_V4], [PUBLIC_V4, "10.0.0.9"]]}
        request, resolve, run = self.run_chain({self.START: Reply(302, "/again")}, table)
        self.assertRejected("address", run)
        self.assertEqual(resolve.calls, ["cdn.example.net", "cdn.example.net"])
        self.assertEqual(request.calls[0][1], (ipaddress.ip_address(PUBLIC_V4),))
        self.assertEqual(len(request.calls), 1)

    def test_redirect_limit(self):
        replies = {self.START: Reply(302, "/1")} | {f"https://cdn.example.net/{i}": Reply(302, f"/{i + 1}") for i in range(10)}
        request, _, run = self.run_chain(replies, {})
        self.assertRejected("redirects", run)
        self.assertEqual(len(request.calls), POLICY.max_redirects + 1)

    def test_headers_stay_with_their_origin(self):
        headers = {"Authorization": "Bearer PROCESS_ENV_SECRET", "Cookie": "c=1", "X-Profile": "p",
                   "Range": "bytes=0-0", "User-Agent": "media-inbox"}
        replies = {self.START: Reply(302, "/same"),
                   "https://cdn.example.net/same": Reply(302, "https://mirror.example.org/x"),
                   "https://mirror.example.org/x": Reply(302, "https://cdn.example.net/back")}
        request, _, run = self.run_chain(replies, {}, headers=headers)
        run()
        sent = [c[2] for c in request.calls]
        self.assertEqual(sent[0], headers)
        self.assertEqual(sent[1], headers)
        portable = {"Range": "bytes=0-0", "User-Agent": "media-inbox"}
        self.assertEqual(sent[2], portable)
        self.assertEqual(sent[3], portable)  # not restored on the way back


class ConnectionTests(OfflineTestCase):
    def vetted(self, scheme="https"):
        destination = security.parse(f"{scheme}://cdn.example.net/f.mkv", HTTP_POLICY)
        return security.Vetted(destination, (ipaddress.ip_address(PUBLIC_V6), ipaddress.ip_address(PUBLIC_V4)))

    def test_dials_only_vetted_addresses(self):
        dialled = []

        def refuse(address, *args):
            dialled.append(address)
            raise ConnectionRefusedError("synthetic")
        for scheme in ("https", "http"):
            dialled.clear()
            with self.subTest(scheme=scheme), mock.patch.object(security.socket, "create_connection", refuse):
                conn = security.connection(self.vetted(scheme))
                self.assertEqual(conn.host, "cdn.example.net")
                with self.assertRaises(ConnectionRefusedError):
                    conn.connect()
                port = 443 if scheme == "https" else 80
                self.assertEqual(dialled, [(PUBLIC_V6, port), (PUBLIC_V4, port)])

    def test_tls_checks_hostname(self):
        conn = security.connection(self.vetted())
        context = conn._context
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertGreaterEqual(context.minimum_version, ssl.TLSVersion.TLSv1_2)

    def test_request_over_pinned_socket(self):
        client, server = socket.socketpair()
        self.addCleanup(server.close)
        server.sendall(b"HTTP/1.1 302 Found\r\nLocation: https://mirror.example.org/x\r\nContent-Length: 0\r\n\r\n")
        dialled = []

        class Pinned:  # an AF_UNIX pair has no TCP_NODELAY; everything else is the real socket
            def __getattr__(self, name):
                return getattr(client, name)

            def setsockopt(self, *args):
                pass

        def pinned(address, *args):
            dialled.append(address)
            return Pinned()
        vetted = self.vetted("http")
        conn = security.connection(vetted)
        try:
            with mock.patch.object(security.socket, "create_connection", pinned):
                conn.request("HEAD", vetted.destination.target, headers={"Range": "bytes=0-0"})
                response = conn.getresponse()
            reply = Reply(response.status, response.getheader("Location"))
        finally:
            conn.close()
        self.assertEqual(reply, Reply(302, "https://mirror.example.org/x"))
        self.assertEqual(dialled, [(PUBLIC_V6, 80)])
        sent = server.recv(4096).decode()
        self.assertTrue(sent.startswith("HEAD /f.mkv HTTP/1.1\r\n"))
        self.assertIn("Host: cdn.example.net\r\n", sent)
        self.assertIn("Range: bytes=0-0\r\n", sent)



if __name__ == "__main__":
    unittest.main()
