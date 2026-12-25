"""Devices the owner allows without a token. Rows of `settings` only: the schema is unchanged.

A device the inbox does not know may send one item with no sign-in. The item is held, encrypted,
outside the queue, and nothing is done with it until the owner allows it. Allowing it queues the
item by the ordinary path and makes the device a trusted device: an entry in `tokens` whose secret
nobody holds, with a device's rights and no more.

A device is recognised by two things, in this order:

- its device id, an opaque value the reverse proxy puts in the `X-Device-Id` request header
  (`DEVICE_APPROVAL=header`). The inbox stores only a SHA-256 of it;
- a cookie: `__Host-inbox-request` from the first item until the approval is used, then an
  ordinary session.

Rows (`settings.key`), all removed when what they describe ends:

    approval.request.<id>      a held item, JSON: at, name, label, family, claim, device, sealed
    approval.device.<name>     a trusted device, JSON: at, label, family
    approval.id.<digest>       the trusted device a device id belongs to: its name
    approval.claim.<digest>    the trusted device a request cookie opens sessions for, JSON: name, until
    approval.denied.<digest>   until when a denied device id or cookie may not ask again
    approval.recent            JSON list: when the newest items were stored (the rate limit)
"""

import base64
import hashlib
import json
import re
import secrets

WAITING = 8             # held items at once; one more is refused, none is pushed out
LIFETIME = 86400        # a held item, and the request cookie's use after approval
BLOCK = 86400           # how long a denied device may not ask again
IDLE = 90 * 86400       # a trusted device not seen for this long is dropped
RATE = 20, 3600         # new held items over all callers: how many, in how many seconds
COOKIE = "__Host-inbox-request"
DEVICE_ID = re.compile(r"[A-Za-z0-9_-]{16,128}")
CLAIM = re.compile(r"[A-Za-z0-9_-]{43}")
SYSTEMS = (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("Windows", "Windows"),
           ("Macintosh", "Mac"), ("CrOS", "ChromeOS"), ("Linux", "Linux"))
BROWSERS = (("Edg", "Edge"), ("OPR", "Opera"), ("Firefox", "Firefox"), ("FxiOS", "Firefox"),
            ("CriOS", "Chrome"), ("Chrome", "Chrome"), ("Safari", "Safari"))


class Full(Exception):
    """No room for one more held item, or too many were stored in the last hour."""


class Blocked(Exception):
    """The owner denied this device and it may not ask again yet."""


def family(agent):
    """The caller's kind of device and browser, from the fixed lists above; never the header's text."""
    if not isinstance(agent, str):
        return "Unknown"
    found = [next((name for mark, name in table if mark in agent), None) for table in (SYSTEMS, BROWSERS)]
    return " · ".join(name for name in found if name) or "Unknown"


def cookie(value):
    return f"{COOKIE}={value}; Path=/; Max-Age={2 * LIFETIME}; Secure; HttpOnly; SameSite=Strict"


def _digest(kind, value):
    return hashlib.sha256(f"{kind}:{value}".encode()).hexdigest()


def _get(db, key):
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return None if row is None else row[0]


def _put(db, key, value):
    db.execute("INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)", (key, value))


def _drop(db, key):
    db.execute("DELETE FROM settings WHERE key=?", (key,))


def _rows(db, prefix):
    """Every row under a prefix, as (rest of the key, value). The rest is letters, digits, '-' or '_'."""
    return [(key[len(prefix):], value) for key, value in db.execute(
        "SELECT key, value FROM settings WHERE key >= ? AND key < ? ORDER BY key", (prefix, prefix + "\x7f"))]


class Approval:
    def __init__(self, queue, inputs, *, header=False):
        self.queue, self.inputs, self.header = queue, inputs, header

    def _ids(self, request):
        """The digests a caller is known by: its device id (only when the proxy names devices) and
        its request cookie. Either may be None."""
        device = (_digest("device", request.device)
                  if self.header and isinstance(request.device, str) and DEVICE_ID.fullmatch(request.device)
                  else None)
        claim = (_digest("claim", request.claim)
                 if isinstance(request.claim, str) and CLAIM.fullmatch(request.claim) else None)
        return device, claim

    def _live(self, db, name, now):
        row = db.execute("SELECT coalesce(last_used_at, created_at) FROM tokens WHERE name=? AND revoked_at IS NULL",
                         (name,)).fetchone()
        return row is not None and row[0] + IDLE > now

    def _sweep(self, db, now):
        for request_id, value in _rows(db, "approval.request."):
            if json.loads(value)["at"] + LIFETIME <= now:
                _drop(db, "approval.request." + request_id)
        for mark, until in _rows(db, "approval.denied."):
            if float(until) <= now:
                _drop(db, "approval.denied." + mark)
        for mark, value in _rows(db, "approval.claim."):
            if json.loads(value)["until"] <= now:
                _drop(db, "approval.claim." + mark)
        for name, _ in _rows(db, "approval.device."):
            if not self._live(db, name, now):
                db.execute("UPDATE tokens SET revoked_at=? WHERE name=? AND revoked_at IS NULL", (now, name))
                db.execute("DELETE FROM sessions WHERE device=?", (name,))
                self.forget(db, name)

    @staticmethod
    def _own(db, device, claim):
        """The held item of this caller: by its device id first, then by its cookie."""
        held = [(request_id, json.loads(value)) for request_id, value in _rows(db, "approval.request.")]
        for key, mark in (("device", device), ("claim", claim)):
            for request_id, record in held:
                if mark is not None and record[key] == mark:
                    return request_id
        return None

    @staticmethod
    def _name(db, label):
        """A device name nobody has: the label in the alphabet of device names, and four hex digits."""
        stem = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")[:40] or "device"
        taken = {json.loads(value)["name"] for _, value in _rows(db, "approval.request.")}
        while True:
            name = f"{stem}-{secrets.token_hex(2)}"
            if name not in taken and not db.execute("SELECT 1 FROM tokens WHERE name=?", (name,)).fetchone():
                return name

    def ask(self, request, data, label, kind):
        """Hold one item of an unknown device. Returns the cookie to set, or None.

        A caller whose item already waits gets the same answer and nothing more is stored."""
        device, claim = self._ids(request)
        value = None
        if claim is None:
            value = secrets.token_urlsafe(32)
            claim = _digest("claim", value)
        request_id = secrets.token_hex(8)
        sealed = self.inputs.seal(json.dumps(data), f"inbox-request:v1:{request_id}")
        with self.queue._write() as db:
            now = self.queue.clock()
            self._sweep(db, now)
            if any(mark and _get(db, "approval.denied." + mark) for mark in (device, claim)):
                raise Blocked
            if self._own(db, device, claim) is not None:
                return None
            recent = [at for at in json.loads(_get(db, "approval.recent") or "[]") if at > now - RATE[1]]
            if len(recent) >= RATE[0] or len(_rows(db, "approval.request.")) >= WAITING:
                raise Full
            _put(db, "approval.request." + request_id, json.dumps({
                "at": now, "name": self._name(db, label), "label": label, "family": kind,
                "claim": claim, "device": device, "sealed": base64.b64encode(sealed).decode("ascii")}))
            _put(db, "approval.recent", json.dumps(recent + [now]))
        return cookie(value) if value else None

    def state(self, request):
        """What an unknown caller may know of its own item: "waiting", "denied" or "none"."""
        device, claim = self._ids(request)
        with self.queue._write() as db:
            self._sweep(db, self.queue.clock())
            if self._own(db, device, claim) is not None:
                return "waiting"
            if any(mark and _get(db, "approval.denied." + mark) for mark in (device, claim)):
                return "denied"
        return "none"

    def _open(self, request_id, record):
        return json.loads(self.inputs.unseal(base64.b64decode(record["sealed"]), f"inbox-request:v1:{request_id}"))

    def pending(self):
        """The held items, for the owner: oldest first, with what was typed beside each."""
        with self.queue._write() as db:
            self._sweep(db, self.queue.clock())
            rows = _rows(db, "approval.request.")
        items = []
        for request_id, value in rows:
            record = json.loads(value)
            try:
                data = self._open(request_id, record)
            except ValueError:
                data = {}  # sealed under another key: it can only be denied
            items.append({"id": request_id, "at": record["at"], "label": record["label"],
                          "family": record["family"], "category": data.get("category"),
                          "title": data.get("title"), "network": record["device"] is not None})
        return sorted(items, key=lambda item: item["at"])

    def count(self):
        with self.queue._connection() as db:
            now = self.queue.clock()
            return sum(json.loads(value)["at"] + LIFETIME > now for _, value in _rows(db, "approval.request."))

    def held(self, request_id):
        """The device name reserved for a held item, and the item itself."""
        with self.queue._write() as db:
            self._sweep(db, self.queue.clock())
            value = _get(db, "approval.request." + request_id)
        if value is None:
            raise KeyError(request_id)
        record = json.loads(value)
        return record["name"], self._open(request_id, record)

    def trust(self, request_id):
        """Make the device of a held item a trusted device and drop the item. Returns its name."""
        with self.queue._write() as db:
            now = self.queue.clock()
            value = _get(db, "approval.request." + request_id)
            if value is None:
                raise KeyError(request_id)
            record = json.loads(value)
            name = record["name"]
            if db.execute("SELECT 1 FROM tokens WHERE name=?", (name,)).fetchone():
                name = self._name(db, record["label"])
            # A device entry like any other; nobody holds a token for this digest.
            db.execute("INSERT INTO tokens(sha256, created_at, name) VALUES(?, ?, ?)",
                       (hashlib.sha256(secrets.token_bytes(32)).hexdigest(), now, name))
            _put(db, "approval.device." + name,
                 json.dumps({"at": now, "label": record["label"], "family": record["family"]}))
            if record["device"]:
                _put(db, "approval.id." + record["device"], name)
            _put(db, "approval.claim." + record["claim"], json.dumps({"name": name, "until": now + LIFETIME}))
            _drop(db, "approval.request." + request_id)
        return name

    def deny(self, request_id):
        with self.queue._write() as db:
            value = _get(db, "approval.request." + request_id)
            if value is None:
                raise KeyError(request_id)
            record = json.loads(value)
            for mark in (record["device"], record["claim"]):
                if mark:
                    _put(db, "approval.denied." + mark, str(self.queue.clock() + BLOCK))
            _drop(db, "approval.request." + request_id)

    def known(self, db, request, now):
        """The trusted device the proxy's device id names, or None."""
        device, _ = self._ids(request)
        name = _get(db, "approval.id." + device) if device else None
        return name if name is not None and self._live(db, name, now) else None

    def claimed(self, db, request, now):
        """The trusted device this caller's request cookie was approved as, or None."""
        _, claim = self._ids(request)
        value = _get(db, "approval.claim." + claim) if claim else None
        if value is None:
            return None
        record = json.loads(value)
        return record["name"] if record["until"] > now and self._live(db, record["name"], now) else None

    def trusted(self, db, name):
        return _get(db, "approval.device." + name) is not None

    def bind(self, db, request, name):
        """A trusted device that proved itself by a cookie and comes with a device id nobody has:
        that id is now its own too."""
        device, _ = self._ids(request)
        if device and _get(db, "approval.id." + device) is None:
            _put(db, "approval.id." + device, name)

    def forget(self, db, name):
        """Everything a trusted device was known by. Its `tokens` entry is the caller's."""
        _drop(db, "approval.device." + name)
        db.execute("DELETE FROM settings WHERE key >= 'approval.id.' AND key < ? AND value=?",
                   ("approval.id.\x7f", name))
        for mark, value in _rows(db, "approval.claim."):
            if json.loads(value)["name"] == name:
                _drop(db, "approval.claim." + mark)

    def described(self, db):
        return {name: json.loads(value) for name, value in _rows(db, "approval.device.")}
