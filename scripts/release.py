#!/usr/bin/env python3
"""Release helpers for media-importer. Standard library only (Python 3.12 or later).

The release workflow (.github/workflows/release.yml) runs these steps; each one also runs on a checkout:

  meta            check a tag and print the version, image names and OCI label values
  client-archive  pack the command-line client and its decoder, with a checksum file
  engine-source   pack the engine's corresponding source: the upstream tarball, verified against the
                  Dockerfile's checksum, and the files the Dockerfile builds from
  contracts       copy every tracked file under docs/contracts/ and record its version
  schema          create an empty inbox database with the package and dump its schema as SQL
  schema-before   the schema number of the previous final release, if there is one
  changelog       print the CHANGELOG.md section for a version (or "Unreleased")
  push            push an image tag that does not exist yet and print its registry digest
  digests         write digests.txt, one IMAGE@sha256:DIGEST line per image
  notes           fill the release notes template
  check           fail unless every required release asset is present and its checksum holds

Run `python3 scripts/release.py COMMAND --help` for the arguments. Exit status 1 means a check failed.
"""

import argparse
import gzip
import hashlib
import io
import json
import os
import re
import sqlite3
import string
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REGISTRY = "ghcr.io"
TAG = re.compile(r"v(?P<version>(?P<major>0|[1-9][0-9]*)\.(?P<minor>0|[1-9][0-9]*)\.(?P<patch>0|[1-9][0-9]*)"
                 r"(?:-rc\.(?P<rc>[1-9][0-9]*))?)")
DIGEST_LINE = re.compile(r"[a-z0-9][a-z0-9._/:-]*@sha256:[0-9a-f]{64}")
# The SPDX identifier for each licence text that LICENSE may start with.
LICENCES = {"MIT License": "MIT"}
CLIENT_FILES = ("cli/media", "cli/install.sh", "cli/README.md", "inbox/media_inbox/stream.js", "LICENSE")
ENGINE_FILES = ("Dockerfile", "expected-size-etag-guard.patch", "entrypoint.sh", "aria2-health", "aria2.conf",
                "COPYING", "README.md")
SCHEMA_ASSET = "inbox-schema.sql"
DIGESTS_ASSET = "digests.txt"


class Failure(Exception):
    """A check failed; the message says which."""


# Tags and versions ---------------------------------------------------------------------------------------------

def parse_tag(tag):
    """Return the version fields of a release tag vX.Y.Z or vX.Y.Z-rc.N, or raise Failure."""
    match = TAG.fullmatch(tag)
    if not match:
        raise Failure(f"not a release tag (vX.Y.Z or vX.Y.Z-rc.N): {tag!r}")
    return match


def tag_key(tag):
    """Sort key: a release candidate comes before its final release."""
    match = parse_tag(tag)
    rc = match["rc"]
    return (int(match["major"]), int(match["minor"]), int(match["patch"]),
            int(rc) if rc else float("inf"))


def previous_final_tag(tag, tags):
    """The highest final release tag below TAG, or None."""
    current = tag_key(tag)
    finals = [t for t in tags if TAG.fullmatch(t) and not TAG.fullmatch(t)["rc"] and tag_key(t) < current]
    return max(finals, key=tag_key) if finals else None


def licence_id(root):
    first = next((line.strip() for line in (root / "LICENSE").read_text().splitlines() if line.strip()), "")
    if first not in LICENCES:
        raise Failure(f"LICENSE starts with {first!r}, which has no SPDX identifier in scripts/release.py")
    return LICENCES[first]


def meta(tag, repository, server_url, sha, root=ROOT):
    """Everything the workflow derives from the tag and the github context."""
    match = parse_tag(tag)
    if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+", repository):
        raise Failure(f"unexpected repository name {repository!r}")
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise Failure(f"unexpected commit {sha!r}")
    name = f"{REGISTRY}/{repository.lower()}"
    return {
        "tag": tag,
        "repository": repository,
        "version": match["version"],
        "prerelease": "true" if match["rc"] else "false",
        "inbox_image": f"{name}/inbox",
        "engine_image": f"{name}/engine",
        "source": f"{server_url.rstrip('/')}/{repository}",
        "revision": sha,
        "licenses": licence_id(root),
    }


# Archives ------------------------------------------------------------------------------------------------------

def commit_time(root):
    out = subprocess.run(["git", "-C", str(root), "log", "-1", "--format=%ct", "HEAD"],
                         check=True, capture_output=True, text=True).stdout.strip()
    return int(out)


def write_tar_gz(path, members, mtime):
    """Write a reproducible .tar.gz: MEMBERS is a list of (name in archive, bytes, mode)."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
        directories = set()
        for name, _, _ in members:
            parts = name.split("/")[:-1]
            for i in range(1, len(parts) + 1):
                directories.add("/".join(parts[:i]))
        entries = [(d, None, 0o755) for d in directories] + list(members)
        for name, data, mode in sorted(entries, key=lambda e: e[0]):
            info = tarfile.TarInfo(name)
            info.mtime, info.mode, info.uid, info.gid, info.uname, info.gname = mtime, mode, 0, 0, "", ""
            if data is None:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            else:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    with open(path, "wb") as out, gzip.GzipFile(filename="", mode="wb", fileobj=out, mtime=mtime) as gz:
        gz.write(raw.getvalue())


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def write_checksum(path):
    """Write PATH.sha256 in the format `sha256sum -c` reads."""
    path = Path(path)
    checksum = path.with_name(path.name + ".sha256")
    checksum.write_text(f"{sha256_file(path)}  {path.name}\n")
    return checksum


def file_mode(path):
    return 0o755 if os.stat(path).st_mode & 0o111 else 0o644


def client_archive(version, out, root=ROOT, mtime=None):
    """The client, its installer and README, the decoder and the licence, under media-client-VERSION/.

    The layout is the repository's, so cli/install.sh finds ../inbox/media_inbox/stream.js and cli/media run
    from the unpacked folder finds the decoder the same way.
    """
    top = f"media-client-{version}"
    members = []
    for relative in CLIENT_FILES:
        source = root / relative
        if not source.is_file():
            raise Failure(f"missing {relative}")
        members.append((f"{top}/{relative}", source.read_bytes(), file_mode(source)))
    path = Path(out) / f"{top}.tar.gz"
    write_tar_gz(path, members, commit_time(root) if mtime is None else mtime)
    return path, write_checksum(path)


def dockerfile_args(text):
    """The default of each ARG, first occurrence wins."""
    args = {}
    for match in re.finditer(r"^ARG\s+([A-Za-z_][A-Za-z0-9_]*)=(\S+)\s*$", text, re.M):
        args.setdefault(match[1], match[2])
    return args


def expand(value, args):
    expanded = re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", lambda m: args.get(m[1], m[0]), value)
    if "$" in expanded:
        raise Failure(f"cannot resolve {value!r} from the Dockerfile's ARG defaults")
    return expanded


def upstream_source(dockerfile_text):
    """The URL the engine Dockerfile downloads and the SHA-256 it checks the download against."""
    args = dockerfile_args(dockerfile_text)
    urls = re.findall(r'curl\s[^\n]*"(https://[^"]+)"', dockerfile_text)
    sums = re.findall(r'echo\s+"\$\{([A-Za-z_][A-Za-z0-9_]*)\}\s+\S+"\s*\|\s*sha256sum\s+-c', dockerfile_text)
    if len(urls) != 1 or len(sums) != 1:
        raise Failure("expected exactly one curl download and one sha256sum check in engine/Dockerfile")
    url = expand(urls[0], args)
    checksum = expand("${" + sums[0] + "}", args)
    if not re.fullmatch(r"[0-9a-f]{64}", checksum):
        raise Failure(f"the Dockerfile's checksum is not a SHA-256: {checksum!r}")
    return url, checksum


def fetch(url, path):
    if not url.startswith("https://"):
        raise Failure(f"refusing to fetch a non-https URL: {url}")
    with urllib.request.urlopen(url, timeout=120) as response, open(path, "wb") as out:
        for block in iter(lambda: response.read(1 << 20), b""):
            out.write(block)


def engine_source(version, out, root=ROOT, tarball=None, mtime=None):
    """The engine's corresponding source as one archive, with a checksum file.

    TARBALL, if given, is a local copy of the upstream tarball; otherwise it is downloaded from the URL in
    engine/Dockerfile. Either way it must match the Dockerfile's SHA-256, and engine/COPYING must be the
    tarball's own COPYING, as the Dockerfile's build also checks.
    """
    engine = root / "engine"
    url, checksum = upstream_source((engine / "Dockerfile").read_text())
    name = url.rsplit("/", 1)[1]
    with tempfile.TemporaryDirectory() as scratch:
        if tarball is None:
            tarball = Path(scratch) / name
            fetch(url, tarball)
        actual = sha256_file(tarball)
        if actual != checksum:
            raise Failure(f"{name}: SHA-256 {actual} does not match the Dockerfile's {checksum}")
        upstream = Path(tarball).read_bytes()
    with tarfile.open(fileobj=io.BytesIO(upstream), mode="r:*") as tar:
        copying = [m for m in tar.getmembers() if m.isfile() and m.name.split("/", 1)[-1] == "COPYING"]
        if len(copying) != 1 or tar.extractfile(copying[0]).read() != (engine / "COPYING").read_bytes():
            raise Failure("engine/COPYING is not the upstream tarball's COPYING")
    top = f"media-engine-source-{version}"
    members = [(f"{top}/{name}", upstream, 0o644)]
    for relative in ENGINE_FILES:
        source = engine / relative
        if not source.is_file():
            raise Failure(f"missing engine/{relative}")
        members.append((f"{top}/engine/{relative}", source.read_bytes(), file_mode(source)))
    path = Path(out) / f"{top}.tar.gz"
    write_tar_gz(path, members, commit_time(root) if mtime is None else mtime)
    return path, write_checksum(path)


# Contracts, schema, changelog ----------------------------------------------------------------------------------

def contract_version(path):
    """The version a contract states: `version N` in a Markdown title, or a top-level JSON "version"."""
    text = Path(path).read_text()
    if path.suffix == ".json":
        value = json.loads(text).get("version") if text.strip().startswith("{") else None
        return str(value) if value is not None else None
    title = next((line for line in text.splitlines() if line.startswith("# ")), "")
    match = re.search(r"\bversion\s+([0-9]+(?:\.[0-9]+)*)\b", title, re.I)
    return match[1] if match else None


def contracts(out, root=ROOT):
    """Copy every tracked file under docs/contracts/ into OUT; return [{name, path, version, sha256}]."""
    listed = subprocess.run(["git", "-C", str(root), "ls-files", "-z", "--", "docs/contracts"],
                            check=True, capture_output=True).stdout.decode().split("\0")
    files = sorted(f for f in listed if f)
    if not files:
        raise Failure("no tracked files under docs/contracts/")
    names = [Path(f).name for f in files]
    if len(set(names)) != len(names) or SCHEMA_ASSET in names or DIGESTS_ASSET in names:
        raise Failure(f"contract file names must be unique release asset names: {names}")
    summary = []
    for relative in files:
        source = root / relative
        data = source.read_bytes()
        (Path(out) / source.name).write_bytes(data)
        summary.append({"name": source.name, "path": relative, "version": contract_version(source),
                        "sha256": hashlib.sha256(data).hexdigest()})
    return summary


_CREATE_DATABASE = ("import sys; sys.path.insert(0, sys.argv[1]); "
                    "from media_inbox.db import Queue; Queue(sys.argv[2])")


def create_database(inbox, path):
    """Create an empty database with the media_inbox package in the folder INBOX, in its own process."""
    subprocess.run([sys.executable, "-I", "-B", "-c", _CREATE_DATABASE, str(Path(inbox).resolve()), str(path)],
                   check=True)


def read_schema(path):
    with closing(sqlite3.connect(path)) as db:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        journal = db.execute("PRAGMA journal_mode").fetchone()[0]
        rows = db.execute("SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL "
                          "AND name NOT LIKE 'sqlite\\_%' ESCAPE '\\' ORDER BY rowid").fetchall()
    return version, journal, rows


def schema(inbox, revision=""):
    """Return (user_version, SQL text) for an empty database made by the package in INBOX."""
    with tempfile.TemporaryDirectory() as scratch:
        path = Path(scratch) / "inbox.sqlite3"
        create_database(inbox, path)
        version, journal, rows = read_schema(path)
    if not rows or not isinstance(version, int) or version < 1:
        raise Failure("the package created no schema")
    lines = [
        "-- Schema of an empty media-importer inbox database, made by media_inbox.db.Queue"
        + (f" at {revision}" if revision else "") + ".",
        f"-- The inbox opens the file with PRAGMA journal_mode={journal}.",
        "",
    ]
    lines += [sql.strip() + ";\n" for _, _, sql in rows]
    lines.append(f"PRAGMA user_version={version};")
    return version, "\n".join(lines) + "\n"


def schema_before(tag, root=ROOT):
    """(previous final tag, its schema number), or (None, None) for the first release."""
    tags = subprocess.run(["git", "-C", str(root), "tag", "--list", "v*"],
                          check=True, capture_output=True, text=True).stdout.split()
    previous = previous_final_tag(tag, tags)
    if previous is None:
        return None, None
    with tempfile.TemporaryDirectory() as scratch:
        archive = subprocess.run(["git", "-C", str(root), "archive", "--format=tar", previous, "inbox/media_inbox"],
                                 check=True, capture_output=True).stdout
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            tar.extractall(scratch, filter="data")
        version, _ = schema(Path(scratch) / "inbox")
    return previous, version


def changelog_section(version, text):
    """The body of the `## VERSION` section (for a candidate, then `## X.Y.Z`), else of `## Unreleased`."""
    sections, current = {}, None
    for line in text.splitlines():
        if line.startswith("## "):
            heading = line[3:].strip()
            key = re.split(r"[\s(]", heading.strip("[]").lstrip("v"), maxsplit=1)[0].rstrip("]")
            current = key.lower() if key.lower() == "unreleased" else key
            sections.setdefault(current, [])
        elif current is not None:
            sections[current].append(line)
    candidates = [version, version.split("-", 1)[0], "unreleased"]
    for key in candidates:
        if key in sections:
            body = "\n".join(sections[key]).strip()
            if not body:
                raise Failure(f"the CHANGELOG.md section {key!r} is empty")
            return key, body
    raise Failure(f"CHANGELOG.md has no section for {version} and no Unreleased section")


# Images --------------------------------------------------------------------------------------------------------

def split_ref(ref):
    """NAME:TAG -> (NAME, TAG); a registry port before the first slash is not a tag."""
    slash = ref.rfind("/")
    colon = ref.rfind(":")
    if colon <= slash or "@" in ref:
        raise Failure(f"expected IMAGE:TAG, got {ref!r}")
    return ref[:colon], ref[colon + 1:]


def push_digest(push_output, name, inspect_output):
    """The digest the registry serves for the pushed tag; `docker push` must report the same one if it says."""
    data = json.loads(inspect_output)
    digest = data.get("digest") if isinstance(data, dict) else None
    if not digest or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise Failure(f"no manifest digest for {name} in the registry's answer")
    reported = set(re.findall(r"digest: (sha256:[0-9a-f]{64})", push_output))
    if reported and reported != {digest}:
        raise Failure(f"docker push reported {sorted(reported)} but the registry serves {digest} for {name}")
    return digest


# What the registry answers for a tag that is not there. A package that does not exist yet is refused with 403
# when the token cannot read it; a token that cannot read the package cannot push to it either, so the push
# itself then fails. Any other answer (a timeout, a server error) stops the release.
ABSENT = re.compile(r"not found|manifest unknown|name unknown|403 forbidden|denied", re.I)


def absent(answer):
    return bool(ABSENT.search(answer))


def docker(*args, check=True):
    return subprocess.run(["docker", *args], check=check, capture_output=True, text=True)


def push(ref):
    """Push REF unless its tag already exists in the registry; return NAME@DIGEST. Tags are never moved."""
    name, _ = split_ref(ref)
    existing = docker("buildx", "imagetools", "inspect", "--raw", ref, check=False)
    if existing.returncode == 0:
        raise Failure(f"{ref} already exists in the registry; a release tag is never pushed twice")
    if not absent(existing.stderr + existing.stdout):
        raise Failure(f"cannot tell whether {ref} exists: {existing.stderr.strip()}")
    pushed = docker("push", ref, check=False)
    sys.stderr.write(pushed.stdout + pushed.stderr)
    if pushed.returncode != 0:
        raise Failure(f"docker push {ref} failed")
    served = docker("buildx", "imagetools", "inspect", ref, "--format", "{{json .Manifest}}")
    return f"{name}@{push_digest(pushed.stdout, name, served.stdout)}"


def digests(refs):
    for ref in refs:
        if not DIGEST_LINE.fullmatch(ref):
            raise Failure(f"not IMAGE@sha256:DIGEST: {ref!r}")
    if len({r.split("@", 1)[0] for r in refs}) != len(refs):
        raise Failure("one line per image")
    return "".join(f"{r}\n" for r in refs)


# Notes and the final check -------------------------------------------------------------------------------------

def notes(template, values):
    """Fill TEMPLATE; every ${name} must have a value and every value must be used."""
    used = set(string.Template(template).get_identifiers())
    missing, unused = used - values.keys(), values.keys() - used
    if missing or unused:
        raise Failure(f"template placeholders without a value: {sorted(missing)}; values not used: {sorted(unused)}")
    return string.Template(template).substitute(values)


def verify_command(image_ref, repository, workflow, tag):
    return (f"gh attestation verify oci://{image_ref} --repo {repository} "
            f"--signer-workflow {workflow} --source-ref refs/tags/{tag}")


def notes_values(meta_values, digest_lines, contracts_summary, schema_summary, changelog, workflow_ref):
    tag, repository = meta_values["tag"], meta_values["repository"]
    images = {}
    for line in digest_lines:
        name = line.split("@", 1)[0]
        if name == meta_values["inbox_image"]:
            images["inbox"] = line
        elif name == meta_values["engine_image"]:
            images["engine"] = line
    if set(images) != {"inbox", "engine"}:
        raise Failure("digests.txt must name the inbox and the engine image of this release")
    workflow = workflow_ref.split("@", 1)[0]
    before, after = schema_summary["before"], schema_summary["after"]
    previous = schema_summary["previous_tag"]
    if before is None:
        schema_line = f"none before (this is the first final release), {after} after."
    elif before == after:
        schema_line = f"{before} before ({previous}), {after} after: the schema is unchanged."
    else:
        schema_line = (f"{before} before ({previous}), {after} after: the inbox upgrades the database when it "
                       f"opens it, and the older release cannot open the upgraded file.")
    contract_lines = "\n".join(
        f"- `{c['name']}`: version {c['version']}" if c["version"] else f"- `{c['name']}`: no version stated"
        for c in contracts_summary)
    return {
        "tag": tag,
        "version": meta_values["version"],
        "prerelease_note": ("\n\nThis is a release candidate, marked as a pre-release."
                            if meta_values["prerelease"] == "true" else ""),
        "inbox_ref": images["inbox"],
        "engine_ref": images["engine"],
        "verify_inbox": verify_command(images["inbox"], repository, workflow, tag),
        "verify_engine": verify_command(images["engine"], repository, workflow, tag),
        "schema_line": schema_line,
        "schema_asset": SCHEMA_ASSET,
        "contracts": contract_lines,
        "changelog": changelog,
    }


def required_assets(version, contract_names):
    return [DIGESTS_ASSET,
            f"media-client-{version}.tar.gz", f"media-client-{version}.tar.gz.sha256",
            f"media-engine-source-{version}.tar.gz", f"media-engine-source-{version}.tar.gz.sha256",
            SCHEMA_ASSET,
            f"media-inbox-{version}.spdx.json", f"media-engine-{version}.spdx.json",
            *contract_names]


def check(directory, version, contract_names):
    """Fail unless every required asset is in DIRECTORY, non-empty, and every .sha256 file holds."""
    directory = Path(directory)
    problems = []
    for name in required_assets(version, contract_names):
        path = directory / name
        if not path.is_file() or path.stat().st_size == 0:
            problems.append(f"missing or empty: {name}")
    for checksum in sorted(directory.glob("*.sha256")):
        target = directory / checksum.name[:-len(".sha256")]
        expected = checksum.read_text().split()
        if len(expected) != 2 or expected[1] != target.name or not target.is_file() \
                or sha256_file(target) != expected[0]:
            problems.append(f"checksum does not hold: {checksum.name}")
    digests_file = directory / DIGESTS_ASSET
    if digests_file.is_file():
        lines = digests_file.read_text().splitlines()
        try:
            digests(lines)
        except Failure as error:
            problems.append(f"{DIGESTS_ASSET}: {error}")
        if len(lines) != 2:
            problems.append(f"{DIGESTS_ASSET}: expected 2 lines, found {len(lines)}")
    if problems:
        raise Failure("release assets incomplete:\n  " + "\n  ".join(problems))


# Command line --------------------------------------------------------------------------------------------------

def tracked_contract_names(root):
    listed = subprocess.run(["git", "-C", str(root), "ls-files", "-z", "--", "docs/contracts"],
                            check=True, capture_output=True).stdout.decode().split("\0")
    return [Path(f).name for f in listed if f]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--root", type=Path, default=ROOT, help="repository checkout (default: this one)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("meta", help="check the tag; print key=value lines for $GITHUB_OUTPUT")
    p.add_argument("--tag", required=True)
    p.add_argument("--repository", required=True, help="OWNER/REPO")
    p.add_argument("--server-url", required=True)
    p.add_argument("--sha", required=True)

    p = sub.add_parser("client-archive")
    p.add_argument("--version", required=True)
    p.add_argument("--out", type=Path, required=True)

    p = sub.add_parser("engine-source")
    p.add_argument("--version", required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--tarball", type=Path, help="a local copy of the upstream tarball instead of downloading it")

    p = sub.add_parser("contracts")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--summary", type=Path, required=True, help="JSON file listing the contracts and versions")

    p = sub.add_parser("schema")
    p.add_argument("--out", type=Path, required=True, help="the SQL file to write")
    p.add_argument("--revision", default="")

    p = sub.add_parser("schema-before")
    p.add_argument("--tag", required=True)
    p.add_argument("--after", type=int, required=True, help="the schema number at this tag")
    p.add_argument("--summary", type=Path, required=True, help="JSON file to write")

    p = sub.add_parser("changelog")
    p.add_argument("--version", required=True)
    p.add_argument("--out", type=Path, required=True)

    p = sub.add_parser("push")
    p.add_argument("ref", help="IMAGE:TAG, built and tested locally")

    p = sub.add_parser("digests")
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("refs", nargs="+", help="IMAGE@sha256:DIGEST")

    p = sub.add_parser("notes")
    p.add_argument("--template", type=Path, default=ROOT / "scripts" / "release-notes.md")
    p.add_argument("--meta", type=Path, required=True, help="the output of `meta`")
    p.add_argument("--digests", type=Path, required=True)
    p.add_argument("--contracts", type=Path, required=True, help="the summary written by `contracts`")
    p.add_argument("--schema", type=Path, required=True, help="the summary written by `schema-before`")
    p.add_argument("--changelog", type=Path, required=True, help="the section written by `changelog`")
    p.add_argument("--workflow-ref", required=True, help="OWNER/REPO/.github/workflows/FILE@REF")
    p.add_argument("--out", type=Path, required=True)

    p = sub.add_parser("check")
    p.add_argument("--dir", type=Path, required=True)
    p.add_argument("--version", required=True)

    args = parser.parse_args(argv)
    root = args.root.resolve()
    try:
        if args.command == "meta":
            for key, value in meta(args.tag, args.repository, args.server_url, args.sha, root).items():
                print(f"{key}={value}")
        elif args.command == "client-archive":
            for path in client_archive(args.version, args.out, root):
                print(path)
        elif args.command == "engine-source":
            for path in engine_source(args.version, args.out, root, args.tarball):
                print(path)
        elif args.command == "contracts":
            summary = contracts(args.out, root)
            args.summary.write_text(json.dumps(summary, indent=2) + "\n")
            for item in summary:
                print(f"{item['path']}: version {item['version'] or 'not stated'}")
        elif args.command == "schema":
            version, sql = schema(root / "inbox", args.revision)
            args.out.write_text(sql)
            print(f"user_version={version}")
        elif args.command == "schema-before":
            previous, version = schema_before(args.tag, root)
            args.summary.write_text(json.dumps({"previous_tag": previous, "before": version,
                                                "after": args.after}, indent=2) + "\n")
            print(f"previous_tag={previous or ''}\nbefore={'' if version is None else version}")
        elif args.command == "changelog":
            key, body = changelog_section(args.version, (root / "CHANGELOG.md").read_text())
            args.out.write_text(body + "\n")
            print(f"section={key}")
        elif args.command == "push":
            print(push(args.ref))
        elif args.command == "digests":
            args.out.write_text(digests(args.refs))
        elif args.command == "notes":
            meta_values = dict(line.split("=", 1) for line in args.meta.read_text().splitlines() if line)
            values = notes_values(meta_values, args.digests.read_text().splitlines(),
                                  json.loads(args.contracts.read_text()), json.loads(args.schema.read_text()),
                                  args.changelog.read_text().strip(), args.workflow_ref)
            args.out.write_text(notes(args.template.read_text(), values))
        elif args.command == "check":
            check(args.dir, args.version, tracked_contract_names(root))
            print("all required release assets present")
    except Failure as error:
        print(f"release.py {args.command}: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
