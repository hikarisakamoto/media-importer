"""Offline tests for scripts/release.py. Run from the repository root: python3 -B -m unittest discover -s scripts

They need git, bash and Python 3.12 or later; no network and no Docker.
"""

import hashlib
import io
import json
import lzma
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import release  # noqa: E402

ROOT = release.ROOT
SHA = "0123456789abcdef0123456789abcdef01234567"
DIGEST_A = "sha256:" + "a" * 64
DIGEST_B = "sha256:" + "b" * 64


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=Test", "-c", "user.email=test@example.org",
                           "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
                          check=True, capture_output=True, text=True).stdout


class Scratch(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)


class Tags(unittest.TestCase):
    def test_release_and_candidate_tags(self):
        self.assertEqual(release.parse_tag("v1.2.3")["version"], "1.2.3")
        self.assertEqual(release.parse_tag("v1.2.3-rc.4")["rc"], "4")
        for bad in ("1.2.3", "v1.2", "v01.2.3", "v1.2.3-rc.0", "v1.2.3-beta.1", "v1.2.3\n", "v1.2.3-rc.1x"):
            with self.subTest(bad=bad), self.assertRaises(release.Failure):
                release.parse_tag(bad)

    def test_previous_final_release(self):
        tags = ["v0.9.0", "v1.0.0-rc.1", "v1.0.0", "v1.1.0-rc.1", "v0.10.0", "other"]
        self.assertEqual(release.previous_final_tag("v1.1.0-rc.2", tags), "v1.0.0")
        self.assertEqual(release.previous_final_tag("v1.0.0", tags), "v0.10.0")
        self.assertEqual(release.previous_final_tag("v1.0.0-rc.2", tags), "v0.10.0")
        self.assertIsNone(release.previous_final_tag("v0.9.0", tags))

    def test_meta_derives_names_from_the_repository(self):
        values = release.meta("v1.2.3-rc.1", "Example-Owner/Media-Importer", "https://github.com/", SHA)
        self.assertEqual(values["version"], "1.2.3-rc.1")
        self.assertEqual(values["prerelease"], "true")
        self.assertEqual(values["inbox_image"], "ghcr.io/example-owner/media-importer/inbox")
        self.assertEqual(values["engine_image"], "ghcr.io/example-owner/media-importer/engine")
        self.assertEqual(values["source"], "https://github.com/Example-Owner/Media-Importer")
        self.assertEqual(values["revision"], SHA)
        self.assertEqual(values["licenses"], "MIT")
        self.assertEqual(release.meta("v1.2.3", "o/r", "https://github.com", SHA)["prerelease"], "false")

    def test_meta_refuses_odd_input(self):
        for args in (("v1.2", "o/r", SHA), ("v1.2.3", "o/r/x", SHA), ("v1.2.3", "o/r", "abc")):
            with self.subTest(args=args), self.assertRaises(release.Failure):
                release.meta(args[0], args[1], "https://github.com", args[2])

    def test_unknown_licence_text_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "LICENSE").write_text("Some Other Licence\n")
            with self.assertRaises(release.Failure):
                release.licence_id(Path(tmp))


class ClientArchive(Scratch):
    def test_archive_installs_from_the_unpacked_folder(self):
        path, checksum = release.client_archive("1.2.3", self.tmp, mtime=1)
        self.assertEqual(path.name, "media-client-1.2.3.tar.gz")
        self.assertEqual(checksum.read_text(), f"{release.sha256_file(path)}  {path.name}\n")
        with tarfile.open(path) as tar:
            names = {m.name for m in tar.getmembers() if m.isfile()}
            tar.extractall(self.tmp / "unpacked", filter="data")
        self.assertEqual(names, {f"media-client-1.2.3/{f}" for f in release.CLIENT_FILES})
        top = self.tmp / "unpacked" / "media-client-1.2.3"
        prefix = self.tmp / "prefix"
        env = {"PATH": os.environ["PATH"], "HOME": str(self.tmp), "PREFIX": str(prefix)}
        run = subprocess.run(["bash", str(top / "cli" / "install.sh")], env=env, capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual((prefix / "bin" / "media").read_bytes(), (ROOT / "cli" / "media").read_bytes())
        self.assertEqual((prefix / "lib" / "media-inbox" / "stream.js").read_bytes(),
                         (ROOT / "inbox" / "media_inbox" / "stream.js").read_bytes())
        self.assertTrue(os.access(prefix / "bin" / "media", os.X_OK))

    def test_archive_is_reproducible(self):
        first, _ = release.client_archive("1.2.3", self.tmp, mtime=1)
        data = first.read_bytes()
        second, _ = release.client_archive("1.2.3", self.tmp, mtime=1)
        self.assertEqual(second.read_bytes(), data)

    def test_missing_file_fails(self):
        root = self.tmp / "root"
        for relative in release.CLIENT_FILES:
            if relative != "inbox/media_inbox/stream.js":
                (root / relative).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(ROOT / relative, root / relative)
        with self.assertRaises(release.Failure):
            release.client_archive("1.2.3", self.tmp, root=root, mtime=1)


def fake_upstream(copying):
    """A small .tar.xz shaped like an upstream release tarball."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for name, data in (("demo-9.9.9/COPYING", copying), ("demo-9.9.9/src/main.c", b"int main(void){}\n")):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return lzma.compress(raw.getvalue())


DOCKERFILE = """\
ARG BASE=example
FROM ${{BASE}} AS build
ARG DEMO_VERSION=9.9.9
ARG DEMO_SHA256={checksum}
RUN curl -fsSLo demo.tar.xz "https://example.org/demo/release-${{DEMO_VERSION}}/demo-${{DEMO_VERSION}}.tar.xz" \\
 && echo "${{DEMO_SHA256}}  demo.tar.xz" | sha256sum -c -
"""


class EngineSource(Scratch):
    def make_root(self, copying=b"licence text\n", checksum=None):
        upstream = fake_upstream(b"licence text\n")
        tarball = self.tmp / "demo-9.9.9.tar.xz"
        tarball.write_bytes(upstream)
        root = self.tmp / "root"
        engine = root / "engine"
        engine.mkdir(parents=True)
        for name in release.ENGINE_FILES:
            (engine / name).write_text(f"{name}\n")
        (engine / "entrypoint.sh").chmod(0o755)
        (engine / "COPYING").write_bytes(copying)
        (engine / "Dockerfile").write_text(
            DOCKERFILE.format(checksum=checksum or hashlib.sha256(upstream).hexdigest()))
        return root, tarball

    def test_parses_the_real_dockerfile(self):
        text = (ROOT / "engine" / "Dockerfile").read_text()
        url, checksum = release.upstream_source(text)
        args = release.dockerfile_args(text)
        self.assertTrue(url.startswith("https://"))
        self.assertIn(args["ARIA2_VERSION"], url)
        self.assertEqual(checksum, args["ARIA2_SHA256"])

    def test_archive_holds_the_verified_tarball_and_the_build_files(self):
        root, tarball = self.make_root()
        out = self.tmp / "out"
        out.mkdir()
        path, checksum = release.engine_source("1.2.3", out, root=root, tarball=tarball, mtime=1)
        self.assertEqual(path.name, "media-engine-source-1.2.3.tar.gz")
        self.assertEqual(checksum.read_text().split(), [release.sha256_file(path), path.name])
        with tarfile.open(path) as tar:
            files = {m.name: m for m in tar.getmembers() if m.isfile()}
            top = "media-engine-source-1.2.3"
            self.assertEqual(set(files), {f"{top}/demo-9.9.9.tar.xz",
                                          *(f"{top}/engine/{n}" for n in release.ENGINE_FILES)})
            self.assertEqual(tar.extractfile(files[f"{top}/demo-9.9.9.tar.xz"]).read(), tarball.read_bytes())
            self.assertEqual(files[f"{top}/engine/entrypoint.sh"].mode, 0o755)
            self.assertEqual(files[f"{top}/engine/aria2.conf"].mode, 0o644)

    def test_checksum_mismatch_fails(self):
        root, tarball = self.make_root(checksum="0" * 64)
        with self.assertRaisesRegex(release.Failure, "does not match"):
            release.engine_source("1.2.3", self.tmp, root=root, tarball=tarball, mtime=1)

    def test_changed_copying_fails(self):
        root, tarball = self.make_root(copying=b"another licence\n")
        with self.assertRaisesRegex(release.Failure, "COPYING"):
            release.engine_source("1.2.3", self.tmp, root=root, tarball=tarball, mtime=1)

    def test_unresolved_argument_fails(self):
        with self.assertRaises(release.Failure):
            release.upstream_source('RUN curl -o x "https://example.org/${MISSING}.tar.xz" '
                                    '&& echo "${SUM}  x" | sha256sum -c -\n')


class Contracts(Scratch):
    def test_every_tracked_contract_is_copied_with_its_version(self):
        summary = release.contracts(self.tmp)
        tracked = [f for f in git(ROOT, "ls-files", "docs/contracts").splitlines() if f]
        self.assertEqual(sorted(item["path"] for item in summary), sorted(tracked))
        for item in summary:
            with self.subTest(contract=item["path"]):
                self.assertEqual((self.tmp / item["name"]).read_bytes(), (ROOT / item["path"]).read_bytes())
                self.assertIsNotNone(item["version"], "each contract states its version in its title")

    def test_version_forms(self):
        cases = {"a.md": ("# State read contract, version 2\n\ntext version 9\n", "2"),
                 "b.md": ("# Contract without one\n", None),
                 "c.json": ('{"version": 3, "states": []}', "3"),
                 "d.json": ('{"states": []}', None)}
        for name, (text, expected) in cases.items():
            path = self.tmp / name
            path.write_text(text)
            with self.subTest(name=name):
                self.assertEqual(release.contract_version(path), expected)


class Schema(Scratch):
    def test_dump_recreates_the_package_schema(self):
        version, sql = release.schema(ROOT / "inbox", "test")
        original = self.tmp / "original.sqlite3"
        release.create_database(ROOT / "inbox", original)
        expected_version, _, expected_rows = release.read_schema(original)
        self.assertEqual(version, expected_version)
        replay = self.tmp / "replay.sqlite3"
        with closing(sqlite3.connect(replay)) as db:
            db.executescript(sql)
        replay_version, _, replay_rows = release.read_schema(replay)
        self.assertEqual(replay_version, expected_version)
        self.assertEqual([(t, n, re.sub(r"\s+", " ", s)) for t, n, s in replay_rows],
                         [(t, n, re.sub(r"\s+", " ", s)) for t, n, s in expected_rows])

    def test_schema_number_of_the_previous_final_release(self):
        repo = self.tmp / "repo"
        package = repo / "inbox" / "media_inbox"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("")
        db = ("import sqlite3\nclass Queue:\n    def __init__(self, path):\n"
              "        c = sqlite3.connect(path); c.execute('CREATE TABLE t (a)');"
              " c.execute('PRAGMA user_version={n}'); c.commit(); c.close()\n")
        git(self.tmp, "init", "-q", str(repo))
        for n, tag in ((3, "v1.0.0"), (4, "v1.1.0-rc.1")):
            (package / "db.py").write_text(db.format(n=n))
            git(repo, "add", ".")
            git(repo, "commit", "-q", "-m", f"schema {n}")
            git(repo, "tag", tag)
        self.assertEqual(release.schema_before("v1.1.0-rc.2", root=repo), ("v1.0.0", 3))
        self.assertEqual(release.schema_before("v1.0.0", root=repo), (None, None))


CHANGELOG = """# Changelog

## Unreleased

- Pending change.

## 1.2.0 - 2026-12-01

### Fixed

- A fix.

## [1.1.0]

## v1.0.0

- First.
"""


class Changelog(unittest.TestCase):
    def test_sections(self):
        self.assertEqual(release.changelog_section("1.2.0", CHANGELOG), ("1.2.0", "### Fixed\n\n- A fix."))
        self.assertEqual(release.changelog_section("1.2.0-rc.1", CHANGELOG)[0], "1.2.0")
        self.assertEqual(release.changelog_section("1.0.0", CHANGELOG), ("1.0.0", "- First."))
        self.assertEqual(release.changelog_section("1.3.0", CHANGELOG), ("unreleased", "- Pending change."))

    def test_empty_or_missing_section_fails(self):
        with self.assertRaisesRegex(release.Failure, "empty"):
            release.changelog_section("1.1.0", CHANGELOG)
        with self.assertRaises(release.Failure):
            release.changelog_section("1.3.0", "# Changelog\n\n## 1.0.0\n\n- First.\n")

    def test_the_repository_changelog_has_a_section(self):
        """The newest section, a version's or Unreleased, is one the notes can take."""
        text = (ROOT / "CHANGELOG.md").read_text()
        heading = next(line[3:].strip() for line in text.splitlines() if line.startswith("## "))
        version = "0.0.0" if heading.lower() == "unreleased" else heading.split()[0].lstrip("v")
        key, body = release.changelog_section(version, text)
        self.assertEqual(key, "unreleased" if version == "0.0.0" else version)
        self.assertTrue(body)


class Images(unittest.TestCase):
    def test_split_ref(self):
        self.assertEqual(release.split_ref("127.0.0.1:5000/o/r/inbox:1.2.3"), ("127.0.0.1:5000/o/r/inbox", "1.2.3"))
        for bad in ("127.0.0.1:5000/o/r/inbox", "ghcr.io/o/r@" + DIGEST_A):
            with self.subTest(bad=bad), self.assertRaises(release.Failure):
                release.split_ref(bad)

    def test_push_digest_comes_from_the_registry_and_must_agree_with_push(self):
        served = json.dumps({"mediaType": "application/vnd.oci.image.index.v1+json", "digest": DIGEST_A})
        self.assertEqual(release.push_digest("1.2.3: digest: " + DIGEST_A + " size: 856\n", "x", served), DIGEST_A)
        self.assertEqual(release.push_digest("pushed\n", "x", served), DIGEST_A)
        with self.assertRaises(release.Failure):
            release.push_digest("1.2.3: digest: " + DIGEST_B + " size: 856\n", "x", served)
        with self.assertRaises(release.Failure):
            release.push_digest("", "x", json.dumps({"digest": "sha256:short"}))

    def test_absent_answers(self):
        self.assertTrue(release.absent("ERROR: ghcr.io/o/r/inbox:1.2.3: not found"))
        self.assertTrue(release.absent("unexpected status from GET request to https://ghcr.io/token: 403 Forbidden"))
        self.assertFalse(release.absent("ERROR: dial tcp: i/o timeout"))
        self.assertFalse(release.absent("500 Internal Server Error"))

    def test_digests_file(self):
        lines = [f"ghcr.io/o/r/inbox@{DIGEST_A}", f"ghcr.io/o/r/engine@{DIGEST_B}"]
        self.assertEqual(release.digests(lines), "".join(f"{line}\n" for line in lines))
        for bad in ([f"ghcr.io/o/r/inbox:1.2.3@{DIGEST_A}x"], ["ghcr.io/o/r/inbox:1.2.3"],
                    [f"ghcr.io/o/r/inbox@{DIGEST_A}", f"ghcr.io/o/r/inbox@{DIGEST_B}"]):
            with self.subTest(bad=bad), self.assertRaises(release.Failure):
                release.digests(bad)


class Notes(unittest.TestCase):
    META = {"tag": "v1.2.3", "repository": "Example-Owner/media-importer", "version": "1.2.3", "prerelease": "false",
            "inbox_image": "ghcr.io/example-owner/media-importer/inbox",
            "engine_image": "ghcr.io/example-owner/media-importer/engine"}
    LINES = [f"ghcr.io/example-owner/media-importer/inbox@{DIGEST_A}",
             f"ghcr.io/example-owner/media-importer/engine@{DIGEST_B}"]
    WORKFLOW = "Example-Owner/media-importer/.github/workflows/release.yml@refs/tags/v1.2.3"

    def render(self, meta=None, schema=None, contracts=None):
        values = release.notes_values(meta or self.META, self.LINES,
                                      contracts or [{"name": "engine-options.md", "version": "1"}],
                                      schema or {"previous_tag": "v1.2.2", "before": 7, "after": 7},
                                      "- A change.", self.WORKFLOW)
        return release.notes((ROOT / "scripts" / "release-notes.md").read_text(), values)

    def test_template_is_filled(self):
        text = self.render()
        self.assertNotIn("${", text)
        for line in self.LINES:
            self.assertIn(line, text)
        self.assertIn(f"gh attestation verify oci://{self.LINES[0]} --repo Example-Owner/media-importer "
                      "--signer-workflow Example-Owner/media-importer/.github/workflows/release.yml "
                      "--source-ref refs/tags/v1.2.3", text)
        self.assertIn("`PRAGMA user_version`: 7 before (v1.2.2), 7 after: the schema is unchanged.", text)
        self.assertIn("- `engine-options.md`: version 1", text)
        self.assertIn("- A change.", text)
        self.assertIn("media-client-1.2.3.tar.gz", text)
        self.assertNotIn("pre-release", text)

    def test_candidate_first_release_and_migration(self):
        meta = dict(self.META, prerelease="true")
        self.assertIn("release candidate, marked as a pre-release", self.render(meta=meta))
        self.assertIn("none before (this is the first final release), 7 after.",
                      self.render(schema={"previous_tag": None, "before": None, "after": 7}))
        self.assertIn("7 before (v1.2.2), 8 after", self.render(schema={"previous_tag": "v1.2.2", "before": 7,
                                                                        "after": 8}))
        self.assertIn("no version stated", self.render(contracts=[{"name": "x.md", "version": None}]))

    def test_digests_must_name_both_images(self):
        with self.assertRaises(release.Failure):
            release.notes_values(self.META, self.LINES[:1], [], {"previous_tag": None, "before": None, "after": 7},
                                 "", self.WORKFLOW)

    def test_placeholders_and_values_must_match(self):
        with self.assertRaises(release.Failure):
            release.notes("${a} ${b}", {"a": "1"})
        with self.assertRaises(release.Failure):
            release.notes("${a}", {"a": "1", "b": "2"})


class Check(Scratch):
    def complete(self):
        for name in release.required_assets("1.2.3", ["engine-options.md"]):
            (self.tmp / name).write_text(f"{name}\n")
        (self.tmp / "digests.txt").write_text(f"ghcr.io/o/r/inbox@{DIGEST_A}\nghcr.io/o/r/engine@{DIGEST_B}\n")
        for archive in ("media-client-1.2.3.tar.gz", "media-engine-source-1.2.3.tar.gz"):
            release.write_checksum(self.tmp / archive)

    def test_complete_set_passes(self):
        self.complete()
        release.check(self.tmp, "1.2.3", ["engine-options.md"])

    def test_each_missing_asset_fails(self):
        for name in release.required_assets("1.2.3", ["engine-options.md"]):
            with self.subTest(missing=name):
                self.complete()
                (self.tmp / name).unlink()
                with self.assertRaisesRegex(release.Failure, re.escape(name)):
                    release.check(self.tmp, "1.2.3", ["engine-options.md"])

    def test_new_contract_is_required(self):
        self.complete()
        with self.assertRaisesRegex(release.Failure, "state-read.md"):
            release.check(self.tmp, "1.2.3", ["engine-options.md", "state-read.md"])

    def test_wrong_checksum_or_digests_fail(self):
        self.complete()
        (self.tmp / "media-client-1.2.3.tar.gz").write_text("changed\n")
        with self.assertRaisesRegex(release.Failure, "checksum"):
            release.check(self.tmp, "1.2.3", ["engine-options.md"])
        self.complete()
        (self.tmp / "digests.txt").write_text(f"ghcr.io/o/r/inbox@{DIGEST_A}\n")
        with self.assertRaisesRegex(release.Failure, "expected 2 lines"):
            release.check(self.tmp, "1.2.3", ["engine-options.md"])


class Workflows(unittest.TestCase):
    def test_every_action_is_pinned_by_commit_with_its_version(self):
        uses = re.compile(r"^\s*(?:-\s+)?uses:\s*(\S+)(.*)$")
        for workflow in sorted((ROOT / ".github" / "workflows").glob("*.yml")):
            for number, line in enumerate(workflow.read_text().splitlines(), 1):
                match = uses.match(line)
                if not match or match[1].startswith("./"):
                    continue
                with self.subTest(file=workflow.name, line=number):
                    self.assertRegex(match[1], r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")
                    self.assertRegex(match[2], r"^\s+# v\d+\.\d+\.\d+$")


if __name__ == "__main__":
    unittest.main()
