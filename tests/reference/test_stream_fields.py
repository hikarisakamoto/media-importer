"""Offline tests for stream_fields.py against the shared synthetic vectors (stream_vectors.json).
Every input is invented; network entry points are replaced by counters that must stay at zero.

    cd tests/reference && python3 -B -m unittest test_stream_fields -v
"""

import ast
import json
import os
import random
import socket
import subprocess
import sys
import tempfile
import unittest
import urllib.request
import http.client
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import stream_fields as sf  # noqa: E402

VECTORS = json.loads((HERE.parent / "vectors" / "stream_vectors.json").read_text(encoding="utf-8"))["vectors"]
SCRIPT = HERE / "stream_fields.py"
OUTPUT_KEYS = {"shape", "inner", "public_instance", "fields", "selection", "error"}
ALLOWED_IMPORTS = {"base64", "binascii", "json", "re", "sys", "zlib", "urllib.parse"}


class NetworkGuard:
    """Count every attempt to resolve or connect; the count must stay zero."""

    def __init__(self, case):
        self.calls = 0
        targets = [(socket, "create_connection"), (socket, "getaddrinfo"), (socket, "gethostbyname"),
                   (socket.socket, "connect"), (socket.socket, "connect_ex"), (urllib.request, "urlopen"),
                   (http.client.HTTPConnection, "connect")]
        for owner, name in targets:
            patcher = mock.patch.object(owner, name, side_effect=self.count)
            patcher.start()
            case.addCleanup(patcher.stop)

    def count(self, *args, **kwargs):
        self.calls += 1
        raise OSError("network disabled in tests")


def run_cli(data: bytes, *args, cwd=None):
    return subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), *args], input=data,
                          capture_output=True, timeout=30, cwd=cwd)


class CorpusTests(unittest.TestCase):
    def setUp(self):
        self.network = NetworkGuard(self)

    def test_vectors_match_and_leak_nothing(self):
        for vector in VECTORS:
            with self.subTest(vector=vector["id"]):
                result = sf.inspect(vector["input"])
                self.assertEqual(set(result), OUTPUT_KEYS)
                self.assertEqual(set(result["fields"]), set(sf.FIELDS))
                for key, value in vector["expect"].items():
                    if key == "fields":
                        for name, state in value.items():
                            self.assertEqual(result["fields"][name], state, name)
                    else:
                        self.assertEqual(result[key], value, key)
                rendered = json.dumps(result)
                for forbidden in vector["forbidden"]:
                    self.assertNotIn(forbidden, rendered)
        self.assertEqual(self.network.calls, 0)

    def test_output_holds_only_fixed_vocabulary(self):
        shapes = {None, "stremio-player", "inline-json", "aiostreams-playback", "torrentio-resolve", "comet-playback",
                  "proxy", "local-streaming-server", "magnet", "stremio-deeplink", "unknown"}
        for vector in VECTORS:
            with self.subTest(vector=vector["id"]):
                result = sf.inspect(vector["input"])
                self.assertIn(result["shape"], shapes)
                self.assertIn(result["inner"], shapes)
                self.assertIn(result["selection"], {"hints", "manual", "reject"})
                self.assertTrue(set(result["fields"].values()) <= {"present", "absent", "invalid"})

    def test_hints_need_a_file_not_just_a_hash(self):
        for vector in VECTORS:
            result = sf.inspect(vector["input"])
            fields = result["fields"]
            usable = (fields["hash"] == fields["index"] == "present") or fields["service_item"] == "present"
            with self.subTest(vector=vector["id"]):
                self.assertEqual(result["selection"] == "hints", usable)
                if result["shape"] in ("unknown", "proxy", "stremio-deeplink", "magnet") or result["error"]:
                    self.assertNotEqual(result["selection"], "hints")  # opaque: manual selection

    def test_rejects_report_nothing_decoded(self):
        rejected = [v for v in VECTORS if v["expect"].get("selection") == "reject"]
        self.assertGreaterEqual(len(rejected), 10)
        for vector in rejected:
            with self.subTest(vector=vector["id"]):
                result = sf.inspect(vector["input"])
                self.assertEqual((result["shape"], result["inner"]), (None, None))
                self.assertEqual(set(result["fields"].values()), {"absent"})

    def test_mutations_never_raise_or_leak(self):
        rng = random.Random(45)
        alphabet = "A/=%+-_{}\"#:?&.0zZ‮\x00"
        for _ in range(600):
            source = rng.choice(VECTORS)["input"]
            chars = list(source)
            for _ in range(rng.randint(1, 4)):
                if chars and rng.random() < 0.5:
                    del chars[rng.randrange(len(chars))]
                else:
                    chars.insert(rng.randrange(len(chars) + 1), rng.choice(alphabet))
            mutated = "".join(chars)
            result = sf.inspect(mutated)
            self.assertEqual(set(result), OUTPUT_KEYS)
            rendered = json.dumps(result)
            for piece in (mutated.strip(), mutated[8:40]):
                if len(piece) >= 8:
                    self.assertNotIn(piece, rendered)
        self.assertEqual(self.network.calls, 0)

    def test_deterministic(self):
        for vector in VECTORS:
            self.assertEqual(sf.inspect(vector["input"]), sf.inspect(vector["input"]))


class VectorFileTests(unittest.TestCase):
    def test_vectors_are_well_formed_and_cover_the_criteria(self):
        ids = [v["id"] for v in VECTORS]
        self.assertEqual(len(ids), len(set(ids)))
        for vector in VECTORS:
            with self.subTest(vector=vector["id"]):
                self.assertTrue(vector["description"])
                self.assertIn("selection", vector["expect"])
                if vector["input"].strip():
                    self.assertIn(vector["input"], vector["forbidden"])  # the raw value itself never shows
        errors = {v["expect"].get("error") for v in VECTORS}
        self.assertTrue({"oversize", "nested", "depth", "zlib", "base64", "too-long"} <= errors)
        shapes = {v["expect"].get("shape") for v in VECTORS} | {v["expect"].get("inner") for v in VECTORS}
        self.assertTrue({"stremio-player", "inline-json", "aiostreams-playback", "proxy", "torrentio-resolve",
                         "comet-playback"} <= shapes)
        self.assertIn("aiostreams-hash-only-pack", ids)
        self.assertIn("player-aiostreams-opaque", ids)

    def test_module_imports_nothing_that_can_reach_a_network(self):
        tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {alias.name for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module)
        self.assertTrue(imported <= ALLOWED_IMPORTS, imported - ALLOWED_IMPORTS)
        self.assertNotIn("open(", SCRIPT.read_text(encoding="utf-8").split("def check")[0])  # no file I/O when viewing


class CliTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.cwd = directory.name

    def test_reads_stdin_prints_presence_only_and_writes_no_files(self):
        for vector in VECTORS:
            with self.subTest(vector=vector["id"]):
                result = run_cli(vector["input"].encode() + b"\n", cwd=self.cwd)
                self.assertEqual(result.stderr, b"")
                output = result.stdout.decode()
                self.assertEqual(json.loads(output), sf.inspect(vector["input"]))
                self.assertEqual(result.returncode, 1 if vector["expect"]["selection"] == "reject" else 0)
                for forbidden in vector["forbidden"]:
                    self.assertNotIn(forbidden, output)
        self.assertEqual(os.listdir(self.cwd), [])

    def test_refuses_a_link_on_the_command_line(self):
        link = next(v["input"] for v in VECTORS if v["id"] == "player-aiostreams-json")
        result = run_cli(b"", link, cwd=self.cwd)
        self.assertEqual((result.returncode, result.stdout), (2, b""))
        self.assertNotIn(link.encode(), result.stderr)
        self.assertNotIn(b"web.stremio.com", result.stderr)

    def test_bad_bytes_and_floods(self):
        result = run_cli(b"https://unknown.example.test/\xff\xfeSYNTHETIC\n", cwd=self.cwd)
        self.assertEqual((result.returncode, json.loads(result.stdout)["error"]), (1, "encoding"))
        self.assertNotIn(b"SYNTHETIC", result.stdout)
        result = run_cli(b"A" * (sf.MAX_INPUT * 4 + 10), cwd=self.cwd)
        self.assertEqual(json.loads(result.stdout)["error"], "too-long")

    def test_check_mode_prints_counts_only(self):
        result = run_cli(b"", "--check", str(HERE.parent / "vectors" / "stream_vectors.json"), cwd=self.cwd)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(json.loads(result.stdout), {"vectors": len(VECTORS), "failed": []})
        for vector in VECTORS:
            for forbidden in vector["forbidden"]:
                self.assertNotIn(forbidden.encode(), result.stdout)


if __name__ == "__main__":
    unittest.main()
