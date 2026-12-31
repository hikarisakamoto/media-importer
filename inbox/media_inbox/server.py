"""Job routes for an HTTP adapter. No listener or provider traffic on import."""

import html
import json
import re
import sqlite3
from pathlib import Path, PurePosixPath
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qsl

from . import approval
from .auth import COOKIE, Denied, Request, _cookie
from .db import Admission, Capacity, Conflict, Duplicate, STATES
from .direct import Held, Rejected, Retry
from .addon import DIGEST, HASH, Hint, Unresolved
from .inputs import Resubmit, torbox_ref
from .organise import _label
from .providers import ProviderError
from .rpc import RpcError
from .security import DestinationError, parse, system_resolve, vet
from .share import preview

MAX_BODY = 64 * 1024
CATEGORIES = {"movie", "series", "anime", "documentary", "video", "auto"}
PUBLIC = ("id,state,created_at,updated_at,category_hint,provider,expected_size,bytes_done,attempts,"
          "last_error_code,next_attempt_at,review_reason")
REVIEW = re.compile(r"/jobs/([0-9A-HJKMNP-TV-Z]{26})/(fix|release|recheck|inspect|discard)")
JOB = re.compile(r"/jobs/([0-9A-HJKMNP-TV-Z]{26})(?:/(pause|resume|retry|cancel))?")
FORGET = re.compile(r"/jobs/([0-9A-HJKMNP-TV-Z]{26})/forget")
DEVICE = re.compile(r"/api/v1/devices/([a-z0-9][a-z0-9_-]{0,62})(/rotate)?")
HELD = re.compile(r"/requests/([0-9a-f]{16})/(allow|deny)")
# Refusals at the release of a held item that may pass by themselves: the item stays held.
PASSING = frozenset({"dns", "link-unreachable"})
ASSETS = {"/": ("index.html", "text/html"), "/inbox.js": ("inbox.js", "text/javascript"),
          "/stream.js": ("stream.js", "text/javascript"),
          "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
          "/icon.svg": ("icon.svg", "image/svg+xml"),
          "/inbox.css": ("inbox.css", "text/css")}
DENIALS = {400: "bad-request", 401: "unauthorized", 403: "forbidden", 413: "body-too-large"}
# Why a submission was refused. Each is a fixed string raised by the parser, the destination check or
# the input store, never text from the link; docs/interface.md has one sentence per code.
REFUSALS = frozenset({"invalid-input", "characters", "scheme", "credentials", "host", "port", "addon",
                      "dns", "address", "unsupported-source", "invalid-selection", "provider-disabled",
                      "link-unreadable", "link-unreachable", "not-cached"})


class Refused(ValueError):
    """A refused submission. The reason is one of REFUSALS, whatever the caller passes."""

    def __init__(self, code="invalid-input"):
        super().__init__(code if isinstance(code, str) and code in REFUSALS else "invalid-input")


def account(auth, request, method, path, stream, length, *, catalogue=False):
    """Return status, JSON and a separate Set-Cookie value. None delegates to Jobs."""
    if not length and method == "GET":
        if path == "/api/v1/session":
            name, cookie, approved = auth.session(request)
            result = {"name": name}
            if approved:
                result["approved"] = True
            if catalogue:
                result["match"] = True
                if name == "owner":
                    result["catalogue"] = True
            return 200, result, cookie
        if path == "/api/v1/devices":
            return 200, {"devices": auth.devices(request)}, None
    if method == "POST":
        if path in {"/api/v1/login", "/api/v1/setup", "/api/v1/devices"}:
            data = _body(stream, length)
            if len(data) != 1 or not isinstance(next(iter(data.values())), str):
                raise Denied(400)
            if path.endswith("/setup") and "password" in data:
                auth.setup(request, data["password"])
                return 201, {"created": True}, None
            if path.endswith("/login") and set(data) <= {"password", "token"}:
                return 200, {"signed_in": True}, auth.login(request, **data)
            if path.endswith("/devices") and "name" in data:
                return 201, {"token": auth.issue(request, data["name"])}, None
            raise Denied(400)
        if path == "/api/v1/logout" and not length:
            return 204, None, auth.logout(request)
    if not length and (match := DEVICE.fullmatch(path)):
        name, rotate = match.groups()
        if rotate and method == "POST":
            return 200, {"token": auth.issue(request, name, rotate=True)}, None
        if not rotate and method == "DELETE":
            auth.revoke(request, name)
            return 204, None, None


def _refused(exc):
    """The refusal for an error of the parser or the input store: its bare code, else invalid-input."""
    coded = isinstance(exc, (DestinationError, Unresolved)) or type(exc) is ValueError
    return Refused(exc.args[0] if coded and len(exc.args) == 1 else "invalid-input")


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def _body(stream, length):
    if length > MAX_BODY:
        raise Denied(413)
    if length <= 0:
        raise Denied(400)
    raw = stream.read(length)
    try:
        if len(raw) != length:
            raise ValueError
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (ValueError, RecursionError):
        raise Denied(400) from None


def _shown(row, titles=None):
    """A job as the API shows it: the PUBLIC columns, whether its source may be submitted again, whether
    a decision on its review is recorded but not carried out yet, and, only when `titles` is given (the
    owner's own session), its title. The decision itself may hold a title, so only its existence is told."""
    job = dict(row)
    job["forgotten"] = bool(job.pop("cleared"))
    job["decided"] = job.pop("review_action") is not None and job["state"] in {"review", "quarantine"}
    del job["title_hint"]
    if titles is not None:
        job["title"] = titles[job["id"]]
    return job


def _title(paths, hint):
    """The first usable of: the job's name in the library, else `title_hint` (the title typed at
    submission, or the provider's file label the provider adapter stored over it). A single video is
    named by its file stem, which tells the episodes of a series apart; several videos by their top
    folder, the title they share. Whatever the source, the text goes through the title alphabet of
    organise._label (no control or format characters, no path separators, no ':', at most 120
    characters), and nothing usable left gives None. The link is never a source."""
    if len(paths) == 1:
        name = PurePosixPath(paths[0]).stem
    else:
        name = paths[0].split("/")[0] if paths else None
    return _label(name) or _label(hint)


def _titles(db, rows):
    """Each job's title, for rows that carry `id` and `title_hint`: one query for all of them."""
    paths = {}
    if rows:
        ids = [row["id"] for row in rows]
        for job_id, path in db.execute(f"""
                SELECT job_id, final_path FROM files WHERE role='video' AND final_path IS NOT NULL
                AND job_id IN ({",".join("?" * len(ids))}) ORDER BY job_id, final_path""", ids):
            paths.setdefault(job_id, []).append(path)
    return {row["id"]: _title(paths.get(row["id"], []), row["title_hint"]) for row in rows}


class Jobs:
    def __init__(self, auth, inputs, providers, settings, *, resolve=system_resolve, cleanup=None,
                 driver=None, limits=None, health=None, torbox=None, organiser=None, storage=None,
                 approval=None):
        self.approval = approval
        self.organiser = organiser
        self.storage = storage
        self.torbox = torbox
        self.health = health
        self.auth, self.inputs, self.providers = auth, inputs, providers
        self.queue = inputs.queue
        self.settings, self.resolve = settings, resolve
        self.cleanup = cleanup
        self.driver, self.limits = driver, limits

    def handle(self, request, method, target, stream=None, length=0):
        """Adapter supplies a verified Request and single decimal Content-Length.

        The reply is (status, JSON); the route that holds a first item adds the cookie to set."""
        try:
            return self._route(request, method, target, stream, length)
        except Denied as exc:
            # Any other status still gets a reply; a lookup error here would drop the connection.
            return exc.status, {"error": DENIALS.get(exc.status, "denied")}
        except Duplicate as exc:
            return 409, {"duplicate_of": exc.job_id}
        except Capacity as exc:
            return 429, {"error": str(exc)}
        except Retry as exc:
            return 429, {"error": "provider-backoff", "retry_after": exc.args[0]}
        except Rejected as exc:
            return 422, {"error": exc.args[0]}
        except Conflict:
            return 409, {"error": "invalid-state"}
        except KeyError:
            return 404, {"error": "not-found"}
        except (Held, Resubmit, OSError, sqlite3.Error, RpcError):
            return 503, {"error": "unavailable"}
        except Refused as exc:
            return 422, {"error": "unsupported", "reason": exc.args[0]}
        except ValueError:
            return 422, {"error": "unsupported", "reason": "invalid-input"}

    def _route(self, request, method, target, stream, length):
        if method == "GET" and target == "/livez":
            return 200, {"live": True}
        if method == "GET" and target in ("/healthz", "/api/v1/healthz"):
            checks = self.health.check() if self.health else {"configured": False}
            reasons = [name for name, ok in checks.items() if ok is not True]
            ready = bool(checks) and not reasons
            return (200 if ready else 503), {"ready": ready, "reasons": reasons, "checks": checks}
        path, _, query = target.partition("?")
        if not path.startswith("/api/v1/"):
            raise KeyError
        path = path[7:]
        if self.approval and not query and (path in ("/request", "/requests") or HELD.fullmatch(path)):
            return self._requests(request, method, path, stream, length)
        if self.limits and method == "PUT" and path == "/settings/limits" and not query:
            self.auth.authorize(request, "write-limits")
            data = _body(stream, length)
            if set(data) != {"max_concurrent", "max_download_mbps"}:
                raise Denied(400)
            return 200, self.limits.set(**data)
        if method == "POST" and not query and path.startswith("/imports/"):
            name = self.auth.authorize(request, "imports")
            if path == "/imports/canary":
                return self._submit(name, _body(stream, length), canary=True)
            if path == "/imports/resume" and not length:
                return 200, self.queue.maintenance("resume")
            if path == "/imports/pause":
                data = _body(stream, length) if length else {}
                if data and (set(data) != {"migration"} or type(data["migration"]) is not bool):
                    raise Denied(400)
                hold = self.queue.maintenance("migration" if data.get("migration") else "pause")
                return (202 if hold["active"] else 200), hold
            raise Denied(400)
        if self.cleanup and method == "POST" and not query and path.startswith("/cleanup/"):
            self.auth.authorize(request, "cleanup")
            if path == "/cleanup/items" and not length:
                return 200, {"items": self.cleanup.items(request)}
            data = _body(stream, length)
            if not all(isinstance(value, str) for value in data.values()):
                raise Denied(400)
            if path == "/cleanup/select" and set(data) == {"job_id", "source"}:
                return 200, self.cleanup.select(request, **data)
            if path == "/cleanup/confirm" and set(data) == {"confirm"}:
                self.cleanup.confirm(request, data["confirm"])
                return 200, {"removed": True}
            raise Denied(400)
        if self.torbox and method == "POST" and not query and path.startswith("/torbox/"):
            if path == "/torbox/matches" and not length:
                self.auth.authorize(request, "submit")
                return 200, self.torbox.catalogue()
            self.auth.authorize(request, "provider")
            if path == "/torbox/catalogue" and not length:
                return 200, self.torbox.catalogue()
            data = _body(stream, length)
            if not isinstance(data.get("job_id"), str):
                raise Denied(400)
            if path == "/torbox/files" and set(data) == {"job_id"}:
                return 200, self.torbox.choices(data["job_id"])
            if path == "/torbox/select" and set(data) == {"job_id", "source"}:
                self.torbox.select(data["job_id"], data["source"])
                return 202, {"id": data["job_id"]}
            raise Denied(400)
        if self.organiser and method == "POST" and not query and (match := REVIEW.fullmatch(path)):
            jid, action = match.groups()
            self.auth.authorize(request, "fix" if action in {"inspect", "discard"} else action)
            if action == "inspect":
                if length:
                    raise Denied(400)
                return 200, self.organiser.held(jid)
            data = {} if action in {"release", "recheck"} and not length else _body(stream, length)
            if action == "discard":
                if set(data) != {"confirm"} or not data["confirm"]:
                    raise Denied(400)
                return 200, self.organiser.held(jid, data["confirm"])
            state = self.organiser.request(jid, action, data)
            return (200 if state == "imported" else 202), {"id": jid, "state": state}
        if method == "POST" and not query and (match := FORGET.fullmatch(path)):
            # The owner's counterpart of a removal through the cleanup routes, so it takes their word.
            self.auth.authorize(request, "cleanup")
            if length:
                raise Denied(400)
            self.queue.forget(match[1])
            return 200, {"id": match[1], "state": "imported", "forgotten": True}
        if method == "POST" and path == "/jobs" and not query:
            name = self.auth.authorize(request, "submit")
            return self._submit(name, _body(stream, length))
        if length:
            raise Denied(400)
        if method == "GET" and path == "/jobs":
            name = self.auth.authorize(request, "list")
            return self._list(query, owner=name == "owner")
        keep = query == "keep=1" and method == "POST" and path.endswith("/cancel")
        if query and not keep:
            raise Denied(400)
        if method == "GET" and path == "/status":
            name = self.auth.authorize(request, "status")
            with self.queue._connection() as db:
                counts = dict(db.execute("SELECT state,count(*) FROM jobs GROUP BY state"))
            # The owner alone learns that first items wait.
            waiting = {"requests": self.approval.count()} if self.approval and name == "owner" else {}
            return 200, {**waiting, "counts": counts, "imports": self.queue.maintenance(),
                         "limits": self.limits.get() if self.limits else None,
                         # Bytes only, or null: never a path or an error (Storage.capacity).
                         "storage": self.storage.capacity() if self.storage else None,
                         "max_queue": self.settings.max_queue,
                         "submissions_per_hour": self.settings.submissions_per_hour}
        match = JOB.fullmatch(path)
        if match:
            job_id, action = match.groups()
            if method == "GET" and not action:
                name = self.auth.authorize(request, "details")
                with self.queue._connection() as db:
                    row = db.execute(f"SELECT {PUBLIC},cleared,title_hint,review_action FROM jobs WHERE id=?",
                                     (job_id,)).fetchone()
                    if not row:
                        raise KeyError
                    titles = _titles(db, [row]) if name == "owner" else None
                    events = db.execute("""
                        SELECT at,from_state,to_state FROM events WHERE job_id=?
                        ORDER BY seq DESC LIMIT 100
                    """, (job_id,)).fetchall()
                return 200, {**_shown(row, titles), "events": list(map(dict, reversed(events)))}
            if method == "POST" and action:
                self.auth.authorize(request, action)
                if keep:
                    action = "keep"
                if self.driver:
                    self.driver.control(job_id, action)
                else:
                    self.queue.request_control(job_id, action)
                return 202, {"id": job_id, "control": action}
        raise KeyError

    def _list(self, query, *, owner):
        params = _unique(parse_qsl(query, strict_parsing=True, keep_blank_values=True, max_num_fields=2))
        state, limit = params.pop("state", None), params.pop("limit", "50")
        if (params or (state is not None and state not in STATES)
                or not re.fullmatch(r"[1-9][0-9]?|100", limit)):
            raise ValueError
        with self.queue._connection() as db:
            rows = db.execute(f"""
                SELECT {PUBLIC},cleared,title_hint,review_action FROM jobs WHERE (? IS NULL OR state=?)
                ORDER BY seq DESC LIMIT ?
            """, (state, state, int(limit))).fetchall()
            # The owner alone gets titles (invariant 4), with one more query for the whole page.
            titles = _titles(db, rows) if owner else None
            return 200, {"jobs": [_shown(row, titles) for row in rows]}

    def _requests(self, request, method, path, stream, length):
        """First items of devices the inbox does not know, and the owner's word on them."""
        if path == "/request" and method == "GET" and not length:
            self.auth.check(request, write=False)
            return 200, {"state": self.approval.state(request)}
        if path == "/requests" and method == "GET" and not length:
            # Same-origin GET normally has no Origin header.
            if self.auth.authorize(request, "status") != "owner":
                raise Denied(403)
            items = self.approval.pending()
            for item in items:
                item["title"] = _label(item["title"])  # what was typed, in the title alphabet
            return 200, {"requests": items, "limit": approval.WAITING}
        if path == "/requests" and method == "POST":
            self.auth.check(request)
            if request.bearer is not None:
                raise Denied(400)
            try:
                self.auth.authorize(request, "status")
            except Denied:
                pass
            else:
                raise Conflict  # a caller the inbox knows uses the ordinary route
            data = _body(stream, length)
            label = data.pop("label", "")
            if not isinstance(label, str) or len(label) > 40 or not label.isprintable() or "://" in label:
                raise ValueError
            try:
                held = self._form(data)
            except Refused:
                raise
            except ValueError as exc:
                raise _refused(exc) from None
            try:
                cookie = self.approval.ask(request, held, (_label(label) or "")[:40], request.family)
            except approval.Blocked:
                return 403, {"error": "not-accepted"}, None
            except approval.Full:
                return 429, {"error": "requests-full"}, None
            # The same reply whatever the queue holds: nothing was compared with it.
            return 202, {"waiting": True}, cookie
        match = HELD.fullmatch(path)
        if match and method == "POST" and not length:
            self.auth.authorize(request, "devices")
            if match[2] == "deny":
                self.approval.deny(match[1])
                return 204, None
            return 200, self._release(match[1])
        raise KeyError

    def _form(self, data):
        """A first item as it is held: the checks of a submission that need its text alone.
        Nothing is resolved, looked up at the provider or compared with the queue."""
        category, title = self._hints(data)
        url = data.get("url")
        if set(data) != {"url"} or not isinstance(url, str):
            raise ValueError
        if not torbox_ref(url):
            try:
                parse(url, self.inputs.policy)
            except DestinationError as refusal:
                # A stream add-on's playback link is read at release, where the provider is asked.
                if refusal.args != ("addon",) or self.torbox is None:
                    raise
            else:
                self.inputs.check(url)
        return {"url": url, "category": category, "title": title}

    def _release(self, request_id):
        """The owner allowed a held item: queue it by the ordinary path, then trust its device.

        A refusal that stands (a duplicate, a full queue, a link the inbox does not take) still
        trusts the device, and the owner is told why nothing was queued. One that may pass (the
        name does not resolve now, the provider asks to wait) changes nothing, and the owner can
        allow it again. The device is trusted and the item dropped in one transaction after the
        job exists, so a repeated Allow finds no item; if that transaction is lost, the next Allow
        meets the job as a duplicate, so one held item never becomes two jobs."""
        name, data = self.approval.held(request_id)
        try:
            outcome = {"job": self._submit(name, dict(data))[1]["id"]}
        except Duplicate as exc:
            outcome = {"refused": "duplicate", "duplicate_of": exc.job_id}
        except Capacity as exc:
            outcome = {"refused": str(exc)}
        except Rejected as exc:
            outcome = {"refused": exc.args[0]}
        except Refused as exc:
            if exc.args[0] in PASSING:
                raise
            outcome = {"refused": exc.args[0]}
        return {"device": self.approval.trust(request_id), **outcome}

    def _submit(self, name, data, *, canary=False):
        try:
            try:
                return self._admit(name, dict(data), canary)
            except Duplicate:
                # The earlier job's file may have been deleted elsewhere, for example in the media server.
                if self.cleanup is None or not self.cleanup.sweep():
                    raise
                return self._admit(name, dict(data), canary)
        except (Conflict, Resubmit):
            raise  # their own replies: 409, 429 or 503
        except ProviderError:
            raise Refused("provider-disabled") from None
        except ValueError as exc:
            # Only a bare code from the parser or the input store is passed on; anything else is
            # invalid-input.
            raise _refused(exc) from None

    @staticmethod
    def _hints(data):
        """Take the category and the typed title out of a submission."""
        category = data.pop("category", "auto")
        title = data.pop("title", "")
        if (not isinstance(category, str) or category not in CATEGORIES
                or not isinstance(title, str) or len(title) > 200 or not title.isprintable()
                or "://" in title):
            raise ValueError
        return category, title

    def _admit(self, name, data, canary):
        category, title = self._hints(data)
        admission = Admission(self.settings.max_queue, self.settings.submissions_per_hour,
                              category, title or None, canary)
        if set(data) == {"url"} and isinstance(data["url"], str):
            if ref := torbox_ref(data["url"]):
                data = {"source": ref}
        if set(data) == {"url"} and isinstance(data["url"], str):
            try:
                vet(parse(data["url"], self.inputs.policy), self.resolve)
            except DestinationError as refusal:
                # With the provider enabled, a stream add-on's playback link is read down to the
                # provider item it plays; without it, the link stays refused as before.
                if refusal.args != ("addon",) or self.torbox is None:
                    raise
                self.providers.require_torbox()
                item, file = self.torbox.locate(data["url"])
                job_id = self.inputs.torbox(item, file, submitter=name, admission=admission)
            else:
                job_id = self.inputs.direct(data["url"], submitter=name, admission=admission)
        elif set(data) == {"source"} and isinstance(data["source"], dict):
            source = data["source"]
            # Torrent items are the only provider source; "kind" may name them and nothing else.
            if source.get("type") != "torbox" or source.get("kind", "torrent") != "torrent":
                raise ValueError
            keys = set(source) - {"kind", "type"}
            hint = self._hint(source, keys) if "hash" in keys else None
            if hint is None and (keys not in ({"item"}, {"item", "file"}) or source.get("file", 0) is None):
                raise ValueError
            self.providers.require_torbox()
            if hint and self.torbox is None:
                raise ValueError("provider-disabled")
            item, file = self.torbox.locate(hint=hint) if hint else (source["item"], source.get("file"))
            job_id = self.inputs.torbox(item, file, submitter=name, admission=admission)
        else:
            raise ValueError
        return 201, {"id": job_id, "state": "queued"}

    def _hint(self, source, keys):
        """A torrent a client read out of a pasted link on its own device: its info hash, and
        optionally the digest of the file's name and the season and episode."""
        numbers = [source.get("season"), source.get("episode")]
        if (not keys <= {"hash", "name", "season", "episode"}
                or ("season" in keys) != ("episode" in keys)
                or not isinstance(source["hash"], str) or not HASH.fullmatch(source["hash"])
                or ("name" in keys and not (isinstance(source["name"], str) and DIGEST.fullmatch(source["name"])))
                or ("season" in keys and not (all(type(n) is int for n in numbers)
                                              and 0 <= numbers[0] <= 99 and 1 <= numbers[1] <= 999))):
            raise ValueError
        return Hint(source["hash"].lower(), source.get("name"), tuple(numbers) if "season" in keys else None)


class JobHandler(BaseHTTPRequestHandler):
    """Single request per connection. The embedding server owns jobs and peer trust."""

    timeout = 10

    def log_message(self, *args):
        # BaseHTTPRequestHandler otherwise logs the entire request target.
        pass

    def send_error(self, code, message=None, explain=None):
        self._reply(code, {"error": "bad-request"})

    def _reply(self, status, result, cookie=None, mime="application/json"):
        self.close_connection = True
        if status == 401 and "Cookie" in self.headers and "Authorization" not in self.headers:
            cookie = _cookie("", 0)
        data = result if isinstance(result, bytes) else json.dumps(result).encode()
        self.send_response(status)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        if status != 204:
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; "
                         "style-src 'self'; connect-src 'self'; manifest-src 'self'; img-src 'self'; "
                         "frame-ancestors 'none'; "
                         "base-uri 'none'; form-action 'none'")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD" and status != 204:
            self.wfile.write(data)

    def _request(self):
        headers = self.headers
        names = [name.lower() for name in headers]
        if (len(names) != len(set(names)) or "transfer-encoding" in names
                or "content-encoding" in names or headers.defects
                or any("\n" in v or "\r" in v for v in headers.values())):
            raise ValueError
        length = headers.get("Content-Length", "0")
        if not re.fullmatch("[0-9]{1,10}", length):
            raise ValueError
        if self.command == "POST" and self.path == "/share":
            if not 0 < int(length) <= MAX_BODY or headers.get_content_type() != "application/x-www-form-urlencoded":
                raise ValueError
        elif int(length) and headers.get_content_type() != "application/json":
            raise ValueError
        token = None
        if "authorization" in names:
            scheme, _, token = headers["Authorization"].partition(" ")
            if scheme.lower() != "bearer" or not token:
                raise ValueError
        raw = headers.get("Cookie", "")
        for name in (COOKIE, approval.COOKIE):
            if sum(part.partition("=")[0].strip() == name for part in raw.split(";")) > 1:
                raise ValueError
        cookies = SimpleCookie(raw)
        cookie = cookies[COOKIE].value if COOKIE in cookies else None
        forwarded = any(n == "forwarded" or n.startswith("x-forwarded-") for n in names)
        request = Request(headers.get("Origin"), token, cookie, forwarded,
                          self.client_address[0] in self.server.trusted_peers,
                          self.client_address[0] in getattr(self.server, "setup_peers", ()),
                          device=headers.get("X-Device-Id"),
                          claim=cookies[approval.COOKIE].value if approval.COOKIE in cookies else None,
                          family=approval.family(headers.get("User-Agent")))
        return request, int(length)

    def do_GET(self):
        try:
            request, length = self._request()
            if self.command == "POST" and self.path == "/share":
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError
                url = preview(raw, self.headers["Content-Type"], self.server.jobs.inputs.policy)
                page = Path(__file__).with_name("index.html").read_bytes()
                self._reply(200, page.replace(b"<!-- preview -->", html.escape(url).encode()),
                            mime="text/html")
                return
            if self.command == "GET" and not length and self.path in ASSETS:
                name, mime = ASSETS[self.path]
                self._reply(200, Path(__file__).with_name(name).read_bytes(), mime=mime)
                return
            result = account(self.server.jobs.auth, request, self.command, self.path, self.rfile, length,
                             catalogue=getattr(self.server.jobs, "torbox", None) is not None)
            if result:
                self._reply(*result)
                return
        except Denied as exc:
            self._reply(exc.status, {"error": "account-request-denied"})
            return
        except (sqlite3.Error, OSError):
            self._reply(503, {"error": "unavailable"})
            return
        except (ValueError, CookieError):
            self._reply(400, {"error": "bad-request"})
            return
        self._reply(*self.server.jobs.handle(request, self.command, self.path, self.rfile, length))

    do_POST = do_GET
    do_PUT = do_GET
    do_DELETE = do_GET
