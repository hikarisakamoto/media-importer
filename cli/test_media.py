"""Offline fixture tests for the Bash client `media` and its install script `install.sh`.

Run from the repository root: `python3 -B cli/test_media.py`. Nothing here opens a connection or reads a real
credential. Each test gets a temporary HOME, a fake token file and a PATH whose first entry holds
two shims:

* `curl`: a stub. It records its argv and environment, the command line of every process in the
  client's session and what it read from `@file` references (headers, body), then answers from the
  test's plan: body, and the `-w` format with `%{http_code}` and `%{redirect_url}` filled in. It honours `-f`,
  `--fail-with-body`, `-o`, `--proto =https` and an unreadable `--cacert` the way curl does.
* `jq`: records the same facts, then runs the real jq.

A plan is a list of answers used in order, or a mapping from HTTP method to the answer for every
request with that method.

Contract under test: exit 0 success, 2 usage or configuration, 3 transport, 4 authentication or
permission (401, 403), 5 conflict (409), 6 validation (422), 7 any other HTTP answer. Secrets and
stdin input reach jq and curl through descriptors, never argv or the environment.

`Assumed` holds cases whose flag spelling or behaviour the API does not fix; read a failure there
as a question, not a defect.
"""
import fcntl
import hashlib
import json
import pty
import termios
import time
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from urllib.parse import parse_qsl, urlsplit

CLIENT = Path(__file__).resolve().with_name("media")
INSTALL = CLIENT.with_name("install.sh")
ROOT = CLIENT.parents[1]                                     # the repository: cli/, inbox/, tests/
DECODER = ROOT / "inbox/media_inbox/stream.js"               # the one decoder, shared with the page
VECTORS = ROOT / "tests/vectors/stream_vectors.json"
JQ = shutil.which("jq")
BASE = "https://inbox.invalid"  # reserved name: cannot resolve even if a client bypassed the stub
API = BASE + "/api/v1"
TOKEN = "fixtureTokenNotACredential-0123456789abcdef"  # synthetic, in the 43-character device token form
JOB = "01JF3ZK8Q2M4N6P8R0S2T4V6W8"
OTHER = "01JF3ZK8Q2M4N6P8R0S2T4V6W9"
SECRET = "https://files.invalid/get/Sintel.2010.mkv?key=CANARY-9d41c7e2&sig=a%20b"
AWKWARD = "https://files.invalid/a\"b\"\\c/$(id)/`id`?k='v'&t=CANARY-51b0aa77#é"
ROW = {"id": JOB, "state": "review", "created_at": 1797000000, "updated_at": 1797000100,
       "category_hint": "movie", "provider": "direct", "expected_size": 1000, "bytes_done": 1000,
       "attempts": 1, "last_error_code": None, "next_attempt_at": None, "review_reason": "ambiguous"}
HOLD = {"paused": False, "migration": False, "active": None, "canary": None}
STATUS = {"counts": {"queued": 1, "review": 1}, "imports": HOLD,
          "limits": {"max_concurrent": 2, "max_download_mbps": 0}, "max_queue": 100,
          "submissions_per_hour": 60}

SHIM = r'''#!%(python)s -IB
import json, os, sys

tool = os.path.basename(sys.argv[0])
state = os.environ["MEDIA_TEST_STATE"]


def session():
    """Command lines of every process in this session: the client, its pipelines and this one."""
    found, own = [], os.getsid(0)
    for entry in os.listdir("/proc"):
        try:
            if entry.isdigit() and os.getsid(int(entry)) == own:
                with open("/proc/%%s/cmdline" %% entry, "rb") as line:
                    found.append(line.read().decode("utf-8", "replace").split("\0")[:-1])
        except OSError:
            pass
    return found


def log(record):
    record.update(tool=tool, argv=sys.argv[1:], processes=session(),
                  environ={k: v for k, v in os.environ.items() if not k.startswith("MEDIA_TEST_")})
    with open(os.path.join(state, "log"), "a") as out:
        out.write(json.dumps(record) + "\n")


if tool == "jq":
    log({})
    os.execv(os.environ["MEDIA_TEST_JQ"], ["jq", *sys.argv[1:]])

VALUE = {"-D": "dump", "--dump-header": "dump",
         "-X": "request", "--request": "request", "-H": "header", "--header": "header", "-d": "data",
         "--data": "data", "--data-binary": "data", "--data-ascii": "data", "--data-raw": "raw",
         "--json": "json", "--cacert": "cacert", "-w": "write-out", "--write-out": "write-out",
         "-o": "output", "--output": "output", "--proto": "proto", "-K": "config", "--config": "config",
         "--url": "url", "-m": "", "--max-time": "", "--connect-timeout": "", "--proto-redir": "",
         "--retry": "", "--retry-delay": "", "--retry-max-time": "", "-A": "", "--user-agent": "",
         "--capath": "", "--max-filesize": "", "--max-redirs": "", "--tls-max": ""}
FLAGS = {"--suppress-connect-headers": "",
         "-f": "fail", "--fail": "fail", "--fail-with-body": "fail-with-body", "-k": "insecure",
         "--insecure": "insecure", "-s": "", "--silent": "", "-S": "", "--show-error": "", "-q": "",
         "--disable": "", "-g": "", "--globoff": "", "--no-progress-meter": "", "--tlsv1.2": "",
         "--tlsv1.3": "", "-N": "", "--no-buffer": "", "--compressed": "", "--http1.1": "",
         "--no-keepalive": "", "--fail-early": "", "-L": "location", "--location": "location"}
request = {"method": None, "url": None, "headers": [], "header_sources": [], "body": None,
           "body_source": None, "flags": [], "options": {}, "sent": False}


def fail(code, text):
    sys.stderr.write("curl: (%%d) %%s\n" %% (code, text))
    log(request)
    sys.exit(code)


def read(reference):
    if reference == "-":
        return "stdin", sys.stdin.buffer.read().decode("utf-8", "surrogateescape")
    with open(reference, "rb") as source:
        return "file", source.read().decode("utf-8", "surrogateescape")


def option(kind, value):
    if kind == "request":
        request["method"] = value
    elif kind == "url":
        request["url"] = value
    elif kind == "header":
        source, text = read(value[1:]) if value.startswith("@") else ("argv", value)
        lines = [line for line in text.splitlines() if line.strip()]
        request["headers"] += lines
        request["header_sources"] += [source] * len(lines)
    elif kind in ("data", "json", "raw"):
        source, text = read(value[1:]) if kind != "raw" and value.startswith("@") else ("argv", value)
        request["body"], request["body_source"] = (request["body"] or "") + text, source
        if kind == "json":
            request["headers"].append("Content-Type: application/json")
            request["header_sources"].append("argv")
    elif kind == "config":
        for line in read(value)[1].splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            cut = min((line.find(mark) for mark in "=: \t" if mark in line), default=len(line))
            key, rest = line[:cut].lstrip("-"), line[cut:].lstrip("=: \t")
            if len(rest) > 1 and rest[0] == rest[-1] == '"':
                rest = rest[1:-1].replace('\\"', '"').replace("\\\\", "\\")
            name = ("-" if len(key) == 1 else "--") + key
            if name in VALUE:
                option(VALUE[name], rest)
            elif name in FLAGS:
                request["flags"].append(FLAGS[name])
            else:
                fail(2, "stub: unknown config option " + key)
    elif kind:
        request["options"][kind] = value


arguments = sys.argv[1:]
while arguments:
    argument = arguments.pop(0)
    if argument in VALUE:
        if not arguments:
            fail(2, "option %%s: requires parameter" %% argument)
        option(VALUE[argument], arguments.pop(0))
    elif argument in FLAGS:
        request["flags"].append(FLAGS[argument])
    elif argument.startswith("--"):
        fail(2, "stub: unknown option " + argument)
    elif argument.startswith("-") and len(argument) > 1:
        letter, rest = argument[:2], argument[2:]  # a cluster such as -fsS, or -XPOST
        if letter in VALUE:
            option(VALUE[letter], rest or (arguments.pop(0) if arguments else fail(2, "missing parameter")))
        elif letter in FLAGS:
            request["flags"].append(FLAGS[letter])
            if rest:
                arguments.insert(0, "-" + rest)
        else:
            fail(2, "stub: unknown option " + letter)
    else:
        request["url"] = argument

request["method"] = request["method"] or ("GET" if request["body"] is None else "POST")
if not request["url"]:
    fail(2, "no URL specified")
if request["options"].get("proto") == "=https" and not request["url"].startswith("https://"):
    fail(1, "Protocol not supported or disabled in libcurl")
if "cacert" in request["options"] and not os.access(request["options"]["cacert"], os.R_OK):
    fail(77, "error setting certificate file")

with open(os.path.join(state, "plan.json")) as source:
    plan = json.load(source)
done = sum(1 for line in open(os.path.join(state, "log")) if json.loads(line).get("sent")) \
    if os.path.exists(os.path.join(state, "log")) else 0
if isinstance(plan, dict):
    plan, done = [plan[request["method"]]] if request["method"] in plan else [], 0
if done >= len(plan):
    fail(99, "stub: request %%d was not planned: %%s %%s" %% (done + 1, request["method"], request["url"]))
answer = plan[done]
request["sent"] = True
code = answer.get("code", 0)
body = answer.get("body", "")
body = body if isinstance(body, str) else json.dumps(body)
status, shown = 0, body
if "exit" in answer:
    status, shown, code = answer["exit"], "", 0
    sys.stderr.write("curl: (%%d) synthetic transport failure\n" %% status)
elif code >= 400 and "fail" in request["flags"]:
    status, shown = 22, ""
elif code >= 400 and "fail-with-body" in request["flags"]:
    status = 22
log(request)
if request["options"].get("dump") == "-":
    sys.stdout.write("HTTP/2 %%d\r\n%%s\r\n" %% (code, answer.get("headers", "")))
target = request["options"].get("output", "-")
if target == "-":
    sys.stdout.write(shown)
else:
    with open(target, "w") as out:
        out.write(shown)
written = request["options"].get("write-out", "")
for old, new in (("%%{http_code}", "%%03d" %% code), ("%%{response_code}", "%%03d" %% code),
                 ("%%{redirect_url}", answer.get("redirect", "")),
                 ("\\n", "\n"), ("\\r", "\r"), ("\\t", "\t")):
    written = written.replace(old, new)
sys.stdout.write(written)
sys.stdout.flush()
sys.exit(status)
'''


@unittest.skipUnless(JQ and shutil.which("bash"), "needs bash and jq")
class Harness(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name)
        for name in ("bin", "links", "state", "home/.config/media-inbox"):
            (self.base / name).mkdir(parents=True, mode=0o700)
        for name in ("curl", "jq"):
            shim = self.base / "bin" / name
            shim.write_text(SHIM % {"python": sys.executable})
            shim.chmod(0o755)
        for name in ("mimport", "media", "media-add", "media-status", "media-list", "media-show", "media-pause",
                     "media-resume", "media-retry", "media-cancel", "media-fix", "media-limits"):
            (self.base / "links" / name).symlink_to(CLIENT)
        self.token = self.base / "home/.config/media-inbox/token"
        self.token.write_text(TOKEN + "\n")
        self.token.chmod(0o600)
        self.environment = {
            "PATH": f"{self.base / 'bin'}{os.pathsep}{os.environ['PATH']}", "HOME": str(self.base / "home"),
            "LC_ALL": "C.UTF-8", "TERM": "dumb", "MEDIA_INBOX_URL": BASE,
            "MEDIA_INBOX_TOKEN_FILE": str(self.token), "MEDIA_TEST_STATE": str(self.base / "state"),
            "MEDIA_TEST_JQ": JQ}

    def run_client(self, *argv, plan=(), stdin=None, hidden=(), asked=(), **environment):
        """Run `argv[0]` (media or a short name) with the answers in plan; return what happened.

        `asked` holds the links whose own host the client may ask; every other request goes to the inbox."""
        state = self.base / "state"
        (state / "log").unlink(missing_ok=True)
        def answer(item):
            return item if isinstance(item, dict) else {"code": item[0], "body": item[1]}
        (state / "plan.json").write_text(json.dumps(
            {method: answer(item) for method, item in plan.items()} if isinstance(plan, dict)
            else [answer(item) for item in plan]))
        environment = {key: value for key, value in {**self.environment, **environment}.items() if value is not None}
        process = subprocess.Popen(
            [str(self.base / "links" / argv[0]), *argv[1:]], cwd=self.base, text=True,
            env=environment, start_new_session=True,
            stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            out, err = process.communicate(stdin, timeout=30)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
            self.fail(f"{argv} did not finish")
        calls = [json.loads(line) for line in (state / "log").read_text().splitlines()] \
            if (state / "log").exists() else []
        result = SimpleNamespace(code=process.returncode, out=out, err=err, text=out + err, calls=calls,
                                 sent=[call for call in calls if call.get("sent")])
        # Process inspection, on every run: nothing secret in any argv, command line or environment.
        for secret in (TOKEN, *hidden):
            self.assertNotIn(secret, result.text if secret == TOKEN else "", "token printed")
            for call in calls:
                where = f"{call['tool']} {call['argv']}"
                self.assertFalse(any(secret in argument for argument in call["argv"]), f"in argv of {where}")
                self.assertFalse(any(secret in argument for line in call["processes"] for argument in line),
                                 f"in a process command line while {where} ran")
                self.assertFalse(any(secret in value for value in call["environ"].values()),
                                 f"in the environment of {where}")
        for call in result.sent:
            if call["url"] in asked:
                # The one request that does not go to the inbox: a playback link's own host, asked where
                # it redirects to. It carries no credential, follows nothing and takes https alone.
                self.assertEqual((call["method"], call["headers"], call["body"]), ("GET", [], None))
                self.assertEqual(call["options"].get("proto"), "=https")
                self.assertFalse({"location", "insecure"} & set(call["flags"]))
                self.assertFalse(any(call["url"] in argument for argument in call["argv"]))
                continue
            self.assertTrue(call["url"].startswith(API + "/"), call["url"])
            self.assertNotIn("insecure", call["flags"])
            self.assertEqual([(header, source) for header, source in zip(call["headers"], call["header_sources"])
                              if header.lower().startswith("authorization:")],
                             [("Authorization: Bearer " + TOKEN, "file")], "token must come from a descriptor")
        return result

    def one(self, result, method, path, **query):
        """The single request of a run; its decoded JSON body, or None when it carried none.

        For a list request pass the expected state: a `limit` beside it is the client's choice."""
        self.assertEqual(len(result.sent), 1, result.text)
        url = urlsplit(result.sent[0]["url"])
        self.assertEqual((result.sent[0]["method"], f"{url.scheme}://{url.netloc}{url.path}"), (method, API + path),
                         result.text)
        if method == "GET" and path == "/jobs":
            pairs = parse_qsl(url.query, keep_blank_values=True, strict_parsing=bool(url.query))
            self.assertEqual(len(pairs), len(dict(pairs)), url.query)
            self.assertEqual({key: value for key, value in pairs if key != "limit"}, query, url.query)
            self.assertRegex(dict(pairs).get("limit", "50"), r"^([1-9][0-9]?|100)$")
        else:
            self.assertEqual(url.query, query.get("raw", ""), result.text)
        body = result.sent[0]["body"]
        return json.loads(body) if body else None


class Owner(Harness):
    def test_owner_conflict_still_logs_out(self):
        state = self.base / "state"
        password = 'hidden "fixture" $password'
        cookie = "__Host-inbox=" + "X" * 43 + "." + "b" * 64
        self.token.unlink()
        (state / "plan.json").write_text(json.dumps([
            {"code": 200, "headers": f"Set-Cookie: {cookie}; Path=/; Secure; HttpOnly; SameSite=Strict\r\n",
             "body": {"signed_in": True}},
            {"code": 409, "body": {"error": "busy"}},
            {"code": 204}]))

        def terminal():
            os.setsid()
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)

        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        with subprocess.Popen([CLIENT, "--owner", "imports", "pause"], env=self.environment,
                              cwd=self.base, stdin=slave, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, preexec_fn=terminal) as child:
            try:
                deadline = time.monotonic() + 4
                while termios.tcgetattr(slave)[3] & termios.ECHO:
                    if child.poll() is not None or time.monotonic() >= deadline:
                        self.fail("no hidden prompt")
                    time.sleep(.01)
                os.write(master, (password + "\n").encode())
                output = child.communicate(timeout=6)[0].decode()
            finally:
                if child.poll() is None:
                    child.kill()
        self.assertEqual(child.returncode, 5, output)
        records = list(map(json.loads, (state / "log").read_text().splitlines()))
        calls = [r for r in records if r["tool"] == "curl"]
        self.assertEqual([r["url"] for r in calls], [API + p for p in ("/login", "/imports/pause", "/logout")])
        self.assertEqual(json.loads(calls[0]["body"]), {"password": password})
        for r in calls:
            self.assertIn("Origin: " + BASE, r["headers"])
        for r in calls[1:]:
            self.assertIn("Cookie: " + cookie, r["headers"])
        for secret in (password, cookie):
            self.assertNotIn(secret, output)
            for r in records:
                for key in ("argv", "processes", "environ"):
                    self.assertNotIn(secret, str(r[key]))


class Contract(Harness):
    @unittest.skipUnless(shutil.which("node"), "stream checks need Node.js")
    def test_mimport(self):
        link = "https://aiostreams.elfhosted.com/playback/private-canary/elfmagic/Cafe%25CC%2581.mkv"
        digest = hashlib.sha256("Café.mkv".encode()).hexdigest()
        row = dict(item=42, file=0, size=1000, digest=digest)
        plan = [(200, {"files": [row], "limited": True}), (201, {"id": JOB, "state": "queued"})]
        for args in ((), ("-",), (link,)):
            result = self.run_client("mimport", *args, plan=plan, stdin=None if link in args else link + "\n",
                                     hidden=(digest,) if link in args else (digest, "private-canary"))
            self.assertEqual(result.code, 0, result.err)
            self.assertNotIn("private-canary", result.text)
            lookup, submit = result.sent
            self.assertIn(API + "/torbox/matches", lookup["argv"])
            self.assertFalse(lookup["body"])
            self.assertEqual(json.loads(submit["body"]), {"url": "torbox:42/0", "category": "auto"})
        # No single match: the client goes on to ask the link's host, which this plan does not answer.
        for rows in ([], [row, dict(row, item=43)], [dict(row, file=None)]):
            result = self.run_client("mimport", stdin=link, plan=[(200, {"files": rows})])
            self.assertNotEqual(result.code, 0)
            self.assertEqual(len(result.sent), 1)
        for invalid in (SECRET, link + "\n" + link, link.replace("elfmagic", "other")):
            result = self.run_client("mimport", stdin=invalid)
            self.assertNotEqual(result.code, 0)
            self.assertFalse(result.sent)

    @unittest.skipUnless(shutil.which("node"), "stream checks need Node.js")
    def test_mimport_reads_the_torrent_on_this_machine(self):
        infohash = "0123456789abcdef0123456789abcdef01234567"
        digest = hashlib.sha256(b"Show.S01E03.mkv").hexdigest()
        opaque = "https://aiostreams.elfhosted.com/playback/private-canary/opaque-chunk?name=Show"
        where = (f"https://comet.invalid/settings-canary/playback/{infohash.upper()}/0/8/1/3"
                 "?torrent_name=Show.S01E03.mkv&name=Show")
        queued = (201, {"id": JOB, "state": "queued"})
        hidden = ("private-canary", "settings-canary")
        full = {"type": "torbox", "kind": "torrent", "hash": infohash, "name": digest, "season": 1, "episode": 3}

        # A link that names no torrent: its host is asked once, and the inbox gets what the answer says.
        for args in ((), (opaque,)):
            result = self.run_client("mimport", *args, stdin=None if args else opaque + "\n", asked=(opaque,),
                                     plan=[{"code": 302, "redirect": where}, queued],
                                     hidden=hidden[1:] if args else hidden)
            self.assertEqual((result.code, result.out), (0, f"queued {JOB}\n"), result.err)
            ask, submit = result.sent
            self.assertEqual(ask["url"], opaque)
            self.assertEqual(json.loads(submit["body"]), {"source": full, "category": "auto"})
            for text in (result.text, submit["body"], str(submit["argv"])):
                for secret in (*hidden, "Show.S01E03", "comet.invalid", "aiostreams"):
                    self.assertNotIn(secret, text)

        # A link that holds the hash itself: nothing is asked. A film has neither name nor numbers.
        film = f"https://comet.invalid/settings-canary/playback/{infohash}/0/n/n/n?torrent_name=Some+Film&name=Film"
        result = self.run_client("mimport", stdin=film + "\n", plan=[queued], hidden=hidden)
        self.assertEqual(result.code, 0, result.err)
        self.assertEqual(self.one(result, "POST", "/jobs"),
                         {"source": {"type": "torbox", "kind": "torrent", "hash": infohash}, "category": "auto"})

        # A link with a file name that matches nothing in the list is read the same way.
        named = "https://aiostreams.elfhosted.com/playback/private-canary/elfmagic/Show.S01E03.mkv"
        result = self.run_client("mimport", stdin=named + "\n", asked=(named,), hidden=hidden,
                                 plan=[(200, {"files": [], "limited": False}), {"code": 302, "redirect": where}, queued])
        self.assertEqual(result.code, 0, result.err)
        self.assertEqual([call["url"] for call in result.sent], [API + "/torbox/matches", named, API + "/jobs"])
        self.assertEqual(json.loads(result.sent[2]["body"])["source"], full)

        # No redirect, a redirect that names no torrent, or no answer: nothing reaches the inbox.
        for answer in ({"code": 200}, {"code": 302, "redirect": "https://files.invalid/dld/abc?token=canary-token"},
                       {"code": 302, "redirect": where.replace(infohash.upper(), infohash[:39])}, {"exit": 6}):
            result = self.run_client("mimport", stdin=opaque + "\n", asked=(opaque,), plan=[answer],
                                     hidden=(*hidden, "canary-token"))
            self.assertEqual(result.code, 2, result.text)
            self.assertIn("nothing sent", result.err)
            self.assertEqual([call["url"] for call in result.sent], [opaque])
        # Only an https playback link is asked: any other link without a hash ends before a request.
        for link in (opaque.replace("https:", "http:"), opaque.replace("/playback/", "/stream/"),
                     opaque.replace("//", "//user@"), opaque.replace("opaque", 'opa"que')):
            result = self.run_client("mimport", stdin=link + "\n", asked=(link,), plan=[{"code": 302, "redirect": where}])
            self.assertEqual((result.code, result.sent), (2, []), result.text)

        # The inbox's refusal is shown as its sentence.
        result = self.run_client("mimport", stdin=film + "\n", hidden=hidden,
                                 plan=[(422, {"error": "unsupported", "reason": "not-cached"})])
        self.assertEqual(result.code, 6)
        self.assertIn("nothing was added", result.err)

    @unittest.skipUnless(shutil.which("node"), "stream checks need Node.js")
    def test_stream_check_then_separate_confirmation(self):
        for path in ("a/%70layback/secret", "a%2fresolve/secret", "PLAY/secret"):
            result = self.run_client("media-add", "-", stdin="https://files.invalid/" + path)
            self.assertEqual(result.code, 2)
            self.assertFalse(result.sent)
        vectors = json.loads(VECTORS.read_text())["vectors"]
        for vector in vectors[:2]:
            link = vector["input"]
            result = self.run_client("media-add", "--stream", "-", stdin=link + "\n", hidden=(link,))
            self.assertEqual(result.code, 0, result.err)
            self.assertIn("Nothing sent", result.out)
            self.assertNotIn(link, result.text)
            self.assertFalse(result.sent)
            for secret in vector["forbidden"]:
                self.assertNotIn(secret, result.text)
            wrong_mode = self.run_client("media-add", "-", stdin=link + "\n", hidden=(link,))
            self.assertEqual(wrong_mode.code, 2)
            self.assertFalse(wrong_mode.sent)
        for status, code in ((201, 0), (409, 5), (422, 6)):
            result = self.run_client("media-add", "torbox:42/7", plan=[
                (status, {"id": JOB, "state": "queued", "duplicate_of": OTHER, "error": "unsupported"})])
            self.assertEqual(result.code, code)
            self.assertEqual(json.loads(result.sent[0]["body"]), {"url": "torbox:42/7", "category": "auto"})

    def test_syntax(self):
        self.assertEqual(subprocess.run(["bash", "-n", str(CLIENT)]).returncode, 0)

    def test_add_submits_and_reports_the_job(self):
        created = (201, {"id": JOB, "state": "queued"})
        for argv, expected in (
                (("media-add", "https://example.com/resource"), {"url": "https://example.com/resource"}),
                (("media", "add", "-c", "movie", "https://example.com/a"),
                 {"url": "https://example.com/a", "category": "movie"}),
                (("media-add", "--category", "series", "torbox:12345/3"),
                 {"url": "torbox:12345/3", "category": "series"}),
                (("media-add", "-c", "anime", "-t", "Tears of Steel", "https://example.com/b"),
                 {"url": "https://example.com/b", "category": "anime", "title": "Tears of Steel"})):
            with self.subTest(argv=argv):
                result = self.run_client(*argv, plan=[created])
                body = self.one(result, "POST", "/jobs")
                self.assertEqual({"category": "auto", **body}, {"category": "auto", **expected})
                self.assertIn("content-type: application/json",
                              [header.lower().replace(" ", "").replace(":", ": ", 1)
                               for header in result.sent[0]["headers"]])
                self.assertEqual(result.code, 0, result.text)
                self.assertIn(JOB, result.out)

    def test_add_has_no_profile_option(self):
        for argv in (("media-add", "-a", "seedbox", "https://example.com/b"),
                     ("media", "add", "--auth-profile", "seedbox", "https://example.com/b")):
            with self.subTest(argv=argv):
                result = self.run_client(*argv)
                self.assertEqual(result.code, 2)
                self.assertIn("unknown option for add", result.err)
                self.assertFalse(result.sent)

    def test_add_from_stdin_never_reaches_argv(self):
        for url, argv in ((SECRET, ("media-add", "-")), (SECRET, ("media", "add", "-c", "movie", "-")),
                          (AWKWARD, ("media-add", "-"))):
            with self.subTest(url=url, argv=argv):
                result = self.run_client(*argv, stdin=url + "\n", plan=[(201, {"id": JOB, "state": "queued"})],
                                         hidden=(url, url.split("CANARY-")[1][:8]))
                body = self.one(result, "POST", "/jobs")
                self.assertEqual(body["url"], url)
                self.assertIn(result.sent[0]["body_source"], ("stdin", "file"))
                self.assertTrue(any(call["tool"] == "jq" for call in result.calls) or body, "inspected nothing")
                self.assertEqual(result.code, 0, result.text)
                self.assertNotIn(url.split("CANARY-")[1][:8], result.text)

    def test_empty_stdin_is_a_usage_error(self):
        for stdin in ("", "\n"):
            with self.subTest(stdin=stdin):
                result = self.run_client("media-add", "-", stdin=stdin)
                self.assertEqual((result.code, result.sent), (2, []), result.text)

    def test_usage_errors_send_nothing(self):
        for argv in (("media",), ("media", "frobnicate"), ("media-add",), ("media-add", "-Z", "https://e.invalid/"),
                     ("media-show",), ("media-cancel",), ("media-fix",), ("media", "imports"),
                     ("media", "imports", "drain")):
            with self.subTest(argv=argv):
                result = self.run_client(*argv)
                self.assertEqual((result.code, result.sent), (2, []), result.text)

    def test_token_file_must_exist_and_be_private(self):
        for mode in (0o644, 0o640, 0o604, 0o660, 0o666):
            with self.subTest(mode=oct(mode)):
                self.token.chmod(mode)
                result = self.run_client("media-status", plan=[(200, STATUS)])
                self.assertEqual((result.code, result.sent), (2, []), result.text)
        self.token.chmod(0o600)
        self.assertEqual(self.run_client("media-status", plan=[(200, STATUS)]).code, 0)
        self.token.unlink()
        result = self.run_client("media-status", plan=[(200, STATUS)])
        self.assertEqual((result.code, result.sent), (2, []), result.text)

    def test_ca_file_is_passed_or_left_to_the_system(self):
        ca = self.base / "root.crt"
        ca.write_text("synthetic\n")
        result = self.run_client("media-status", plan=[(200, STATUS)], MEDIA_INBOX_CA=str(ca))
        self.assertEqual((result.code, result.sent[0]["options"].get("cacert")), (0, str(ca)), result.text)
        result = self.run_client("media-status", plan=[(200, STATUS)])
        self.assertEqual((result.code, "cacert" in result.sent[0]["options"]), (0, False), result.text)
        result = self.run_client("media-status", plan=[(200, STATUS)], MEDIA_INBOX_CA=str(self.base / "absent.crt"))
        self.assertIn(result.code, (2, 3), result.text)
        self.assertEqual(result.sent, [])

    def test_add_refuses_a_stream_link_here_and_names_mimport(self):
        link = "https://aiostreams.elfhosted.com/playback/private-canary/opaque-chunk?name=Show"
        result = self.run_client("media-add", "-", stdin=link + "\n", hidden=("private-canary",))
        self.assertEqual(result.code, 2, result.text)
        self.assertEqual(result.sent, [])
        self.assertIn("stream link; use mimport to queue it", result.err)

    def test_plain_http_is_refused(self):
        result = self.run_client("media-status", plan=[(200, STATUS)], MEDIA_INBOX_URL="http://inbox.invalid")
        self.assertIn(result.code, (2, 3), result.text)
        self.assertEqual(result.sent, [])

    def test_no_inbox_url_is_a_configuration_error(self):
        """There is no default inbox: with no URL set, nothing is sent and one line names the setting."""
        config = self.base / "home/.config/media-inbox/config"
        for name, text in (("no config file", None), ("config without url=", f"token_file={self.token}\n")):
            if text is None:
                config.unlink(missing_ok=True)
            else:
                config.write_text(text)
                config.chmod(0o600)
            for argv in (("media-status",), ("media-add", "https://example.com/resource"), ("media", "list")):
                with self.subTest(name, argv=argv):
                    result = self.run_client(*argv, plan=[(200, STATUS)], MEDIA_INBOX_URL=None)
                    self.assertEqual((result.code, result.out), (2, ""), result.text)
                    self.assertEqual([call for call in result.calls if call["tool"] == "curl"], [])
                    self.assertEqual(len(result.err.splitlines()), 1, result.err)
                    self.assertIn("MEDIA_INBOX_URL", result.err)
                    self.assertIn("url=", result.err)

    def test_http_answers_map_to_distinct_exits(self):
        add, cancel = ("media-add", "https://example.com/resource"), ("media-cancel", JOB)
        for argv, code, body, expected, shown in (
                (add, 401, {"error": "unauthorized"}, 4, None), (add, 403, {"error": "forbidden"}, 4, None),
                (add, 409, {"duplicate_of": OTHER}, 5, OTHER), (cancel, 409, {"error": "invalid-state"}, 5, "invalid-state"),
                (add, 422, {"error": "unsupported", "reason": "invalid-input"}, 6, "invalid-input"),
                (add, 404, {"error": "not-found"}, 7, None), (add, 429, {"error": "queue-full"}, 7, None),
                (add, 500, "<html>oops</html>", 7, None), (cancel, 503, {"error": "unavailable"}, 7, None),
                (("media-status",), 401, {"error": "unauthorized"}, 4, None),
                (("media-list",), 422, {"error": "unsupported", "reason": "invalid-input"}, 6, "invalid-input")):
            with self.subTest(argv=argv[0], code=code):
                result = self.run_client(*argv, plan=[(code, body)])
                self.assertEqual((result.code, len(result.sent)), (expected, 1), result.text)
                self.assertIn(shown or "", result.text)
                self.assertNotIn("queued " + JOB, result.out)

    def test_a_refused_submission_prints_the_sentence_for_its_reason(self):
        add = ("media-add", "https://example.com/resource")
        for reason, shown in (("dns", "the host name could not be looked up"),
                              ("addon", "streaming add-on"),
                              ("provider-disabled", "the provider is not enabled"),
                              ("invalid-input", "check the link, the category and the title"),
                              ("some-new-code", "the request was refused (unsupported: some-new-code)")):
            with self.subTest(reason=reason):
                result = self.run_client(*add, plan=[(422, {"error": "unsupported", "reason": reason})])
                self.assertEqual(result.code, 6, result.text)
                self.assertEqual(len(result.err.splitlines()), 1, result.err)
                self.assertIn(shown, result.err)
                self.assertIn(reason, result.err)
        # Only a submission's refusal is explained: a refused list keeps the plain summary.
        result = self.run_client("media-list", plan=[(422, {"error": "unsupported", "reason": "dns"})])
        self.assertEqual(result.code, 6, result.text)
        self.assertIn("the request was refused (unsupported: dns)", result.err)

    def test_transport_failures_exit_3(self):
        for status in (6, 7, 28, 35, 60):
            with self.subTest(curl=status):
                result = self.run_client("media-add", "https://example.com/resource", plan=[{"exit": status}])
                self.assertEqual(result.code, 3, result.text)

    def test_status(self):
        for name in (("media-status",), ("media", "status")):
            result = self.run_client(*name, plan=[(200, STATUS)])
            self.assertIsNone(self.one(result, "GET", "/status"))
            self.assertEqual(result.code, 0, result.text)
            self.assertTrue(result.out.strip())

    def test_list_and_state_filter(self):
        jobs = (200, {"jobs": [ROW]})
        result = self.run_client("media-list", plan=[jobs])
        self.assertIsNone(self.one(result, "GET", "/jobs"))
        self.assertEqual(result.code, 0, result.text)
        self.assertIn(JOB, result.out)
        for argv in (("media-list", "review"), ("media-list", "--state", "review"), ("media", "list", "review")):
            with self.subTest(argv=argv):
                result = self.run_client(*argv, plan=[jobs])
                self.one(result, "GET", "/jobs", state="review")
                self.assertEqual(result.code, 0, result.text)
                self.assertIn(JOB, result.out)
        result = self.run_client("media-list", "review&limit=100", plan=[jobs])
        if result.code != 2:  # refused locally, or encoded: never a parameter of its own
            self.one(result, "GET", "/jobs", state="review&limit=100")
        else:
            self.assertEqual(result.sent, [])

    def test_show(self):
        result = self.run_client("media-show", JOB, plan=[(200, {**ROW, "events": []})])
        self.assertIsNone(self.one(result, "GET", "/jobs/" + JOB))
        self.assertEqual(result.code, 0, result.text)
        self.assertIn(JOB, result.out)
        result = self.run_client("media-show", "../status", plan=[(200, STATUS)])
        for call in result.sent:  # refused locally, or encoded: never another route
            self.assertNotIn("/../", call["url"])

    def test_controls_post_without_a_body(self):
        for action in ("pause", "resume", "retry", "cancel"):
            for argv in (("media-" + action, JOB), ("media", action, JOB)):
                with self.subTest(argv=argv):
                    result = self.run_client(*argv, plan=[(202, {"id": JOB, "control": action})])
                    self.assertFalse(self.one(result, "POST", f"/jobs/{JOB}/{action}"))  # the route refuses one
                    self.assertEqual(result.code, 0, result.text)
                    self.assertIn(JOB, result.out)

    def test_fix_movie_as_documented(self):
        for argv, body in ((("--movie", "Tears of Steel", "--year", "2012"), {"title": "Tears of Steel", "year": 2012}),
                           (("--movie", "North \"Wind\""), {"title": "North \"Wind\""})):
            for code, state in ((202, "review"), (200, "imported")):
                with self.subTest(argv=argv, code=code):
                    result = self.run_client("media-fix", JOB, *argv, plan=[(code, {"id": JOB, "state": state})])
                    self.assertEqual(self.one(result, "POST", f"/jobs/{JOB}/fix"), body)
                    self.assertEqual(result.code, 0, result.text)
                    self.assertIn(state, result.out)
        result = self.run_client("media-fix", JOB, "--movie", "North Wind", plan=[(409, {"error": "invalid-state"})])
        self.assertEqual(result.code, 5, result.text)

    def test_limits(self):
        both = {"max_concurrent": 1, "max_download_mbps": 200}
        for argv in (("--concurrent", "1", "--mbps", "200"), ("-j", "1", "-m", "200")):
            with self.subTest(argv=argv):
                result = self.run_client("media-limits", *argv, plan={"GET": (200, STATUS), "PUT": (200, both)})
                self.assertEqual(result.code, 0, result.text)
                self.assertEqual((result.sent[-1]["method"], result.sent[-1]["url"]), ("PUT", API + "/settings/limits"))
                self.assertEqual(json.loads(result.sent[-1]["body"]), both)
                self.assertTrue(all(type(value) is int for value in json.loads(result.sent[-1]["body"]).values()))
        # The route needs both values: a single flag keeps the saved other one.
        for argv, merged in ((("-m", "300"), {"max_concurrent": 2, "max_download_mbps": 300}),
                             (("-j", "1"), {"max_concurrent": 1, "max_download_mbps": 0})):
            with self.subTest(argv=argv):
                result = self.run_client("media-limits", *argv, plan={"GET": (200, STATUS), "PUT": (200, merged)})
                self.assertEqual(result.code, 0, result.text)
                self.assertEqual([(call["method"], call["url"]) for call in result.sent],
                                 [("GET", API + "/status"), ("PUT", API + "/settings/limits")])
                self.assertEqual(json.loads(result.sent[-1]["body"]), merged)
        result = self.run_client("media-limits", plan=[(200, STATUS)])
        self.assertIsNone(self.one(result, "GET", "/status"))
        self.assertEqual(result.code, 0, result.text)
        result = self.run_client("media-limits", "-m", "fast", plan={"GET": (200, STATUS), "PUT": (200, both)})
        self.assertNotEqual(result.code, 0)
        self.assertNotIn("PUT", [call["method"] for call in result.sent])
        result = self.run_client("media-limits", "-j", "1", "-m", "200",
                                 plan={"GET": (200, STATUS), "PUT": (403, {"error": "forbidden"})})
        self.assertEqual(result.code, 4, result.text)

    def test_imports_pause_and_resume(self):
        for code, hold in ((200, {**HOLD, "paused": True}), (202, {**HOLD, "paused": True, "active": JOB})):
            with self.subTest(code=code):
                result = self.run_client("media", "imports", "pause", plan=[(code, hold)])
                self.assertFalse(self.one(result, "POST", "/imports/pause"))
                self.assertEqual(result.code, 0, result.text)
                self.assertTrue(result.out.strip())
        result = self.run_client("media", "imports", "resume", plan=[(200, HOLD)])
        self.assertFalse(self.one(result, "POST", "/imports/resume"))  # the route refuses a body
        self.assertEqual(result.code, 0, result.text)
        result = self.run_client("media", "imports", "pause", plan=[(403, {"error": "forbidden"})])
        self.assertEqual(result.code, 4, result.text)


@unittest.skipUnless(shutil.which("node"), "stream checks need Node.js")
class DecoderLookup(Harness):
    """Where the client finds stream.js. The first readable of these wins: MEDIA_INBOX_STREAM_JS (alone when
    set), then from the client's real folder ../lib/media-inbox/stream.js, ./stream.js and
    ../inbox/media_inbox/stream.js. A decoy that answers "index 99" stands in a later place to show which
    file ran; the real decoder answers "index 3" for LINK."""

    LINK = '{"infoHash":"' + "a" * 40 + '","fileIdx":3}'
    DECOY = 'process.stdout.write("index 99\\n");\n'

    def layout(self, client, files=()):
        """A fresh folder with a copy of the client at `client`; each (path, real) in files puts the real
        decoder (True) or the decoy (False) at that path. Returns the folder and the copy."""
        root = Path(tempfile.mkdtemp(dir=self.base, prefix="layout-"))
        for path, real in ((client, None), *files):
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            if real is None:
                shutil.copy(CLIENT, target)
            elif real:
                shutil.copy(DECODER, target)
            else:
                target.write_text(self.DECOY)
        return root, root / client

    def check(self, executable, **environment):
        return self.run_client(str(executable), "--stream", "-", stdin=self.LINK, hidden=(self.LINK,), **environment)

    def assert_real(self, result):
        self.assertEqual(result.code, 0, result.text)
        self.assertIn("index 3", result.out)
        self.assertNotIn("index 99", result.out)
        self.assertEqual(result.calls, [])

    def assert_stopped(self, result, *words):
        self.assertEqual((result.code, result.out), (2, ""), result.text)
        self.assertEqual([call for call in result.calls if call["tool"] == "curl"], [])
        for word in words:
            self.assertIn(word, result.err)

    def test_setting_comes_first(self):
        elsewhere, _ = self.layout("decoder/stream.js")
        shutil.copy(DECODER, elsewhere / "decoder/stream.js")
        _, client = self.layout("bin/media-add", [("lib/media-inbox/stream.js", False), ("bin/stream.js", False)])
        self.assert_real(self.check(client, MEDIA_INBOX_STREAM_JS=str(elsewhere / "decoder/stream.js")))
        # A relative setting is read from the working folder, also by mimport, which loads it as a module.
        relative = str((elsewhere / "decoder/stream.js").relative_to(self.base))
        self.assert_real(self.check(client, MEDIA_INBOX_STREAM_JS=relative))
        _, mimport = self.layout("bin/mimport", [("lib/media-inbox/stream.js", False)])
        link = "https://aiostreams.elfhosted.com/playback/private-canary/elfmagic/Lantern%20S03E04.mkv"
        row = dict(item=42, file=0, size=1000, digest=hashlib.sha256(b"Lantern S03E04.mkv").hexdigest())
        result = self.run_client(str(mimport), stdin=link + "\n", hidden=("private-canary",),
                                 plan=[(200, {"files": [row]}), (201, {"id": JOB, "state": "queued"})],
                                 MEDIA_INBOX_STREAM_JS=relative)
        self.assertEqual((result.code, json.loads(result.sent[-1]["body"])["url"]), (0, "torbox:42/0"), result.text)

    def test_unreadable_setting_stops_without_falling_back(self):
        root, client = self.layout("bin/media-add", [("lib/media-inbox/stream.js", True)])
        for value in (root / "absent.js", root / "lib"):
            with self.subTest(value=value.name):
                self.assert_stopped(self.check(client, MEDIA_INBOX_STREAM_JS=str(value)), "MEDIA_INBOX_STREAM_JS")
        _, mimport = self.layout("bin/mimport", [("lib/media-inbox/stream.js", True)])
        result = self.run_client(str(mimport), stdin="https://example.com/x\n", plan=[(200, {"files": []})],
                                 MEDIA_INBOX_STREAM_JS=str(root / "absent.js"))
        self.assert_stopped(result, "MEDIA_INBOX_STREAM_JS")

    def test_installed_layout_through_a_link(self):
        root, _ = self.layout("bin/media", [("lib/media-inbox/stream.js", True), ("bin/stream.js", False),
                                            ("inbox/media_inbox/stream.js", False)])
        (root / "bin/media-add").symlink_to("media")
        self.assert_real(self.check(root / "bin/media-add"))

    def test_beside_the_client(self):
        _, client = self.layout("tools/media-add", [("tools/stream.js", True), ("inbox/media_inbox/stream.js", False)])
        self.assert_real(self.check(client))

    def test_checkout_layout_whatever_the_folder_is_called(self):
        for folder in ("cli", "client-copy"):
            with self.subTest(folder=folder):
                _, client = self.layout(folder + "/media-add", [("inbox/media_inbox/stream.js", True)])
                self.assert_real(self.check(client))

    def test_missing_decoder_sends_nothing(self):
        # lib/media is not a place the client looks: only lib/media-inbox is.
        _, client = self.layout("bin/media-add", [("lib/media/stream.js", True)])
        self.assert_stopped(self.check(client), "stream.js")
        _, mimport = self.layout("bin/mimport")
        link = "https://aiostreams.elfhosted.com/playback/private-canary/elfmagic/Film.mkv"
        result = self.run_client(str(mimport), stdin=link + "\n", plan=[(200, {"files": []})],
                                 hidden=("private-canary",))
        self.assert_stopped(result, "stream.js")


class Install(Harness):
    """cli/install.sh puts the client, its links and the decoder under PREFIX and takes back only those."""

    def setUp(self):
        super().setUp()
        self.prefix = self.base / "prefix"
        self.prefix.mkdir()

    def install(self, *argv):
        (self.base / "state/log").unlink(missing_ok=True)
        environment = {**self.environment, "PREFIX": str(self.prefix)}
        result = subprocess.run([str(INSTALL), *argv], env=environment, cwd=self.base, text=True,
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
        # No network: neither curl nor jq ran.
        self.assertFalse((self.base / "state/log").exists(), result.stderr)
        return result

    def tree(self, folder=None):
        folder = folder or self.prefix
        return sorted(str(path.relative_to(folder)) for path in folder.rglob("*"))

    def dispatched(self):
        """The names the client answers to, read from the dispatch at the end of the client."""
        text = CLIENT.read_text()
        block = text[text.rindex("case $command in"):]
        block = block[:block.index("esac")]
        names = {name for line in block.splitlines()[1:] if ")" in line
                 for name in line.strip().split(")")[0].split("|")}
        return {"mimport"} | {"media-" + name for name in names - {"help", "-h", "--help", "mimport", "*"}}

    @unittest.skipUnless(shutil.which("node"), "mimport needs Node.js")
    def test_install_import_and_uninstall(self):
        for attempt in (1, 2):  # a second run updates the same files
            with self.subTest(attempt=attempt):
                result = self.install()
                self.assertEqual(result.returncode, 0, result.stderr)
        bin_ = self.prefix / "bin"
        self.assertEqual((bin_ / "media").read_bytes(), CLIENT.read_bytes())
        self.assertEqual((bin_ / "media").stat().st_mode & 0o777, 0o755)
        self.assertEqual((self.prefix / "lib/media-inbox/stream.js").read_bytes(), DECODER.read_bytes())
        links = {path.name for path in bin_.iterdir() if path.is_symlink()}
        self.assertEqual(links, self.dispatched())
        self.assertTrue(all(os.readlink(bin_ / name) == "media" for name in links))

        link = "https://aiostreams.elfhosted.com/playback/private-canary/elfmagic/Lantern%20S03E04.mkv"
        row = dict(item=42, file=0, size=1000, digest=hashlib.sha256(b"Lantern S03E04.mkv").hexdigest())
        result = self.run_client(str(bin_ / "mimport"), stdin=link + "\n", hidden=("private-canary",),
                                 plan=[(200, {"files": [row]}), (201, {"id": JOB, "state": "queued"})])
        self.assertEqual(result.code, 0, result.text)
        submissions = [call for call in result.sent if call["url"] == API + "/jobs"]
        self.assertEqual(len(submissions), 1, result.text)
        self.assertEqual(json.loads(submissions[0]["body"]), {"url": "torbox:42/0", "category": "auto"})

        result = self.install("--uninstall")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.tree(), [])
        self.assertEqual(self.install("--uninstall").returncode, 0)

    def test_refuses_a_file_it_did_not_install_unless_forced(self):
        (self.prefix / "bin").mkdir()
        mine = self.prefix / "bin/media-add"
        mine.write_text("not the client\n")
        result = self.install()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn(str(mine), result.stderr)
        self.assertEqual((self.tree(), mine.read_text()), (["bin", "bin/media-add"], "not the client\n"))
        result = self.install("--force")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(os.readlink(mine), "media")
        # Uninstalling takes back what it installed, the replaced file included, and keeps the folder it found.
        self.assertEqual(self.install("--uninstall").returncode, 0)
        self.assertEqual(self.tree(), ["bin"])

    def test_uninstall_keeps_what_others_added(self):
        self.assertEqual(self.install().returncode, 0)
        (self.prefix / "bin/other").write_text("someone else's\n")
        result = self.install("--uninstall")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.tree(), ["bin", "bin/other"])

    def test_a_changed_list_cannot_remove_anything_else(self):
        self.assertEqual(self.install().returncode, 0)
        outside = self.base / "keep"
        outside.write_text("keep\n")
        manifest = self.prefix / "lib/media-inbox/installed"
        for line in ("file ../keep", "file ../../keep", "dir lib/media-inbox/..", "file " + str(outside)):
            with self.subTest(line=line):
                manifest.write_text(manifest.read_text() + line + "\n")
                before = self.tree()
                result = self.install("--uninstall")
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual((self.tree(), outside.read_text()), (before, "keep\n"))
                manifest.write_text("".join(l + "\n" for l in manifest.read_text().splitlines()[:-1]))

    def test_usage(self):
        for argv in (("--bogus",), ("--force", "--uninstall")):
            with self.subTest(argv=argv):
                result = self.install(*argv)
                self.assertEqual((result.returncode, self.tree()), (2, []), result.stderr)

    def test_syntax(self):
        self.assertEqual(subprocess.run(["bash", "-n", str(INSTALL)]).returncode, 0)


class Assumed(Harness):
    """Spellings and behaviour the API leaves open. See the module docstring."""

    def test_cancel_keep(self):
        result = self.run_client("media-cancel", "--keep", JOB, plan=[(202, {"id": JOB, "control": "keep"})])
        self.assertFalse(self.one(result, "POST", f"/jobs/{JOB}/cancel", raw="keep=1"))
        self.assertEqual(result.code, 0, result.text)

    def test_fix_confirm_and_release(self):
        result = self.run_client("media-fix", JOB, "--confirm", plan=[(200, {"id": JOB, "state": "imported"})])
        self.assertEqual(self.one(result, "POST", f"/jobs/{JOB}/fix"), {"confirm": True})
        self.assertEqual(result.code, 0, result.text)
        result = self.run_client("media", "release", JOB, plan=[(202, {"id": JOB, "state": "review"})])
        self.assertFalse(self.one(result, "POST", f"/jobs/{JOB}/release"))
        self.assertEqual(result.code, 0, result.text)

    def test_fix_short_forms(self):
        for argv, body in ((("-T", "movie", "-n", "Tears of Steel", "-y", "2012"), {"title": "Tears of Steel", "year": 2012}),
                           (("-T", "series", "-n", "North Wind", "-s", "1", "-e", "2"),
                            {"title": "North Wind", "season": 1, "episode": 2})):
            with self.subTest(argv=argv):
                result = self.run_client("media-fix", JOB, *argv, plan=[(202, {"id": JOB, "state": "review"})])
                self.assertEqual(self.one(result, "POST", f"/jobs/{JOB}/fix"), body)
        result = self.run_client("media-fix", JOB, "-T", "movie", "-i", "133701")  # the API takes no metadata id
        self.assertEqual((result.code, result.sent), (2, []), result.text)

    def test_config_file(self):
        ca = self.base / "root.crt"
        ca.write_text("synthetic\n")
        config = self.base / "home/.config/media-inbox/config"
        config.write_text(f"# fixture\nurl={BASE}\ntoken_file={self.token}\ncacert={ca}\n")
        config.chmod(0o600)
        without = {"MEDIA_INBOX_URL": None, "MEDIA_INBOX_TOKEN_FILE": None}
        result = self.run_client("media-status", plan=[(200, STATUS)], **without)
        self.assertIsNone(self.one(result, "GET", "/status"))
        self.assertEqual((result.code, result.sent[0]["options"].get("cacert")), (0, str(ca)), result.text)
        config.chmod(0o666)
        result = self.run_client("media-status", plan=[(200, STATUS)], **without)
        self.assertEqual((result.code, result.sent), (2, []), result.text)

    def test_fix_series(self):
        result = self.run_client("media-fix", JOB, "--series", "North Wind", "--season", "1", "--episode", "2",
                                 plan=[(202, {"id": JOB, "state": "review"})])
        self.assertEqual(self.one(result, "POST", f"/jobs/{JOB}/fix"),
                         {"title": "North Wind", "season": 1, "episode": 2})
        self.assertEqual(result.code, 0, result.text)

    def test_error_text_cannot_drive_the_terminal(self):
        body = {"error": "unsupported", "reason": "bad \u001b]0;owned\u0007 \u001b[31mlink"}
        result = self.run_client("media-add", "https://example.com/resource", plan=[(422, body)])
        self.assertEqual(result.code, 6, result.text)
        self.assertIn("unsupported", result.text)
        self.assertFalse(set(result.text) & {"\x1b", "\x07"}, repr(result.text))


if __name__ == "__main__":
    unittest.main()
