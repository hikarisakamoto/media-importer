"""Authentication boundary for the inbox API. No HTTP listener or secret file access."""

import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass

from .db import Queue


LIFETIME = 30 * 86400
COOKIE = "__Host-inbox"
DEVICE_ACTIONS = frozenset({"submit", "list", "details", "pause", "resume", "retry",
                            "cancel", "status"})
OWNER_ACTIONS = DEVICE_ACTIONS | {"fix", "release", "write-limits", "imports", "devices", "cleanup", "provider"}


class Denied(Exception):
    def __init__(self, status=401):
        self.status = status
        super().__init__(f"Authentication rejected ({status})")


@dataclass(frozen=True, repr=False)
class Request:
    """Values from the HTTP adapter. Trust flags come only from transport configuration."""
    origin: str | None = None
    bearer: str | None = None
    cookie: str | None = None
    forwarded: bool = False
    trusted_peer: bool = False
    restricted_setup: bool = False


def _digest(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", value):
        raise Denied()
    return hashlib.sha256(value.encode()).hexdigest()


def _hash(password, salt):
    if not isinstance(password, str) or not 12 <= len(password) <= 1024:
        raise Denied(400)
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 600_000)


def _cookie(value, age=LIFETIME):
    return f"{COOKIE}={value}; Path=/; Max-Age={age}; Secure; HttpOnly; SameSite=Strict"


class Auth:
    def __init__(self, queue: Queue, origin: str, signing_key: bytes):
        if len(signing_key) < 32:
            raise ValueError("Weak session key")
        self.queue = queue
        self.origin = origin
        self.key = signing_key

    def _check(self, request, *, write=True):
        if request.forwarded and not request.trusted_peer:
            raise Denied(403)
        if request.cookie is not None and request.bearer is not None:
            raise Denied(400)
        if write and request.bearer is None and request.origin != self.origin:
            raise Denied(403)

    def _attempt(self, request):
        """Reserve one of the ten sign-in attempts per five minutes, shared by every caller.

        The reservation is committed before verification, so a refused attempt still counts after
        a restart and parallel attempts cannot overrun the limit. A successful attempt gives its
        reservation back (`_release`): only refusals use up the limit.
        """
        self._check(request)
        if request.bearer is not None or request.cookie is not None:
            raise Denied(400)
        with self.queue._write() as db:
            now = self.queue.clock()
            db.execute("DELETE FROM login_attempts WHERE at <= ?", (now - 300,))
            if db.execute("SELECT count(*) FROM login_attempts").fetchone()[0] >= 10:
                raise Denied(429)
            return db.execute("INSERT INTO login_attempts VALUES(?)", (now,)).lastrowid, now

    @staticmethod
    def _release(db, attempt):
        db.execute("DELETE FROM login_attempts WHERE rowid=? AND at=?", attempt)

    def setup(self, request, password):
        if not request.restricted_setup:
            raise Denied(403)
        attempt = self._attempt(request)
        salt = secrets.token_bytes(32)
        verifier = _hash(password, salt)
        with self.queue._write() as db:
            if not db.execute("INSERT OR IGNORE INTO owner VALUES(1,?,?)", (salt, verifier)).rowcount:
                raise Denied(409)
            self._release(db, attempt)

    def _signature(self, value):
        return hmac.digest(self.key, b"inbox-session:" + value.encode(), "sha256").hex()

    def _session_digest(self, request):
        if not request.cookie:
            raise Denied()
        value, _, signature = request.cookie.partition(".")
        digest = _digest(value)
        if not signature.isascii() or not hmac.compare_digest(self._signature(value), signature):
            raise Denied()
        return digest

    def _device(self, db, token):
        row = db.execute("SELECT name FROM tokens WHERE sha256=? AND revoked_at IS NULL",
                         (_digest(token),)).fetchone()
        if not row:
            raise Denied()
        db.execute("UPDATE tokens SET last_used_at=? WHERE name=?", (self.queue.clock(), row[0]))
        return row[0]

    def login(self, request, *, password=None, token=None):
        attempt = self._attempt(request)
        if (password is None) == (token is None):
            raise Denied(400)
        if password is not None:
            with self.queue._connection() as db:
                owner = db.execute("SELECT salt,verifier FROM owner").fetchone()
            if not owner or not hmac.compare_digest(_hash(password, owner["salt"]), owner["verifier"]):
                raise Denied()
        with self.queue._write() as db:
            device = self._device(db, token) if token is not None else None
            now = self.queue.clock()
            db.execute("DELETE FROM sessions WHERE expires <= ?", (now,))
            value = secrets.token_urlsafe(32)
            db.execute("INSERT INTO sessions VALUES(?,?,?)", (_digest(value), device, now + LIFETIME))
            self._release(db, attempt)
            return _cookie(f"{value}.{self._signature(value)}")

    def _authorize(self, db, request, action):
        self._check(request, write=action not in {"list", "details", "status"})
        if request.bearer is not None:
            device = self._device(db, request.bearer)
        else:
            row = db.execute("""
                SELECT device FROM sessions LEFT JOIN tokens ON device=name
                WHERE digest=? AND expires>? AND (device IS NULL OR (name IS NOT NULL AND revoked_at IS NULL))
            """, (self._session_digest(request), self.queue.clock())).fetchone()
            if not row:
                raise Denied()
            device = row[0]
        if action not in (OWNER_ACTIONS if device is None else DEVICE_ACTIONS):
            raise Denied(403)
        return device or "owner"

    def authorize(self, request, action):
        with self.queue._write() as db:
            return self._authorize(db, request, action)

    def devices(self, request):
        with self.queue._write() as db:
            # Same-origin GET normally has no Origin header.
            if self._authorize(db, request, "status") != "owner":
                raise Denied(403)
            return db.execute("SELECT name,created_at,last_used_at,revoked_at FROM tokens ORDER BY name").fetchall()

    def issue(self, request, name, *, rotate=False):
        with self.queue._write() as db:
            self._authorize(db, request, "devices")
            if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", name) or name == "owner":
                raise Denied(400)
            token = secrets.token_urlsafe(32)
            values = (_digest(token), self.queue.clock(), name)
            if rotate:
                if not db.execute("""UPDATE tokens SET sha256=?,created_at=?,last_used_at=NULL
                                     WHERE name=? AND revoked_at IS NULL""", values).rowcount:
                    raise Denied(404)
                db.execute("DELETE FROM sessions WHERE device=?", (name,))
            elif not db.execute("INSERT OR IGNORE INTO tokens(sha256,created_at,name) VALUES(?,?,?)",
                                values).rowcount:
                raise Denied(409)
            return token

    def revoke(self, request, name):
        with self.queue._write() as db:
            self._authorize(db, request, "devices")
            if not db.execute("UPDATE tokens SET revoked_at=? WHERE name=? AND revoked_at IS NULL",
                              (self.queue.clock(), name)).rowcount:
                raise Denied(404)
            db.execute("DELETE FROM sessions WHERE device=?", (name,))

    def logout(self, request):
        self._check(request)
        with self.queue._write() as db:
            db.execute("DELETE FROM sessions WHERE digest=?", (self._session_digest(request),))
        return _cookie("", 0)
