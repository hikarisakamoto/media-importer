"""TorBox selection and preparation. Requires an explicitly supplied transport."""

import hashlib
import json
import re
import secrets
import unicodedata
from dataclasses import replace
from urllib.parse import parse_qs, unquote, urlencode

from . import providers, security
from .db import Conflict, Duplicate
from .direct import Direct, Held, Rejected, Retry, request, retry_after
from .inputs import torbox_source
from .inventory import VIDEO, sanitise
from .limits import Limits

RELAY_STREAMS = 4  # relay.Relay.slots: upstream streams the relay serves at once, over every transfer


def _safe(value, key):
    for _ in range(5):
        if key in value:
            raise Rejected("provider-key-exposed")
        decoded = unquote(value)
        if value == decoded:
            return
        value = decoded
    raise Rejected("invalid-response")


class TorBox(Direct):
    due = Direct.due | {"pending-provider"}

    def __init__(self, inputs, driver, settings, *, secret=providers.PROVIDERS,
                 api=None, remote=None, relay=None, resolve=security.system_resolve, send=request):
        super().__init__(inputs, driver, resolve=resolve, send=send)
        self.settings, self.secret, self.api = settings, secret, api
        self.remote = remote
        self.relay = relay

    def tick(self):
        if self.api is not None and self.settings.torbox_auth != "disabled":
            super().tick()
        if self.relay is not None:
            with self.queue._connection() as db:
                active = db.execute("""SELECT id FROM jobs WHERE provider='torbox' AND
                    (state IN ('downloading','paused') OR dispatch_status='unknown')""")
                self.relay.retain({row[0] for row in active})

    @staticmethod
    def matches(job):
        return job["provider"] == "torbox"

    def _allowed(self, jid):
        if self.driver.gate(jid, 0) is not True:
            raise Held
        with self.queue._connection() as db:
            row = db.execute("SELECT value FROM settings WHERE key='torbox.retry'").fetchone()
        if row and float(row[0]) > self.queue.clock():
            raise Held

    def _call(self, jid, account, endpoint, params, *, web=False):
        self._allowed(jid)
        headers = account.headers()
        if endpoint == "requestdl":
            # The transport takes the key for requestdl only as a query parameter.
            params["token"] = account.api_key.reveal()
            headers = {}
        group = "webdl" if web else "torrents"
        target = f"/v1/api/{group}/{endpoint}?" + urlencode(params)
        status, delay, raw = self.api(target, headers)
        if status == 429 or 500 <= status < 600:
            now = self.queue.clock()
            wait = retry_after(delay or "", now)
            if status == 429:
                with self.queue._write() as db:
                    db.execute("INSERT OR REPLACE INTO settings VALUES('torbox.retry',?)",
                               (now + max(60, wait),))
            raise Retry(wait)
        if status == 404:
            raise Rejected("object-missing")
        if status in {401, 402, 403}:
            raise Rejected("provider-denied")
        if status != 200 or not isinstance(raw, bytes) or len(raw) > 1024 * 1024:
            raise Rejected("invalid-response")
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError):
            raise Rejected("invalid-response") from None
        if not isinstance(body, dict) or body.get("success") is not True:
            raise Rejected("provider-denied")
        return body.get("data")

    def _account(self):
        if self.api is None or self.settings.torbox_auth != "query":
            raise Held
        try:
            return providers.load(self.secret).require_torbox()
        except providers.ProviderError:
            raise Rejected("provider-unavailable") from None

    def prepare_remote(self, value, *, confirm=None):
        """Owner only. A reserved but unknown create can only be reconciled by lookup."""
        if self.remote is None:
            raise Held
        if not isinstance(value, str) or not 1 <= len(value) <= 4096:
            raise ValueError
        if value.startswith("magnet:?"):
            query = parse_qs(value[8:], strict_parsing=True)
            xt = query.get("xt", [])
            if len(xt) != 1 or not xt[0].startswith("urn:btih:"):
                raise ValueError
            value = xt[0][9:]  # never forward trackers, names or file indices
        if re.fullmatch("[0-9a-fA-F]{40}", value):
            kind, value = "torrent", value.lower()
        else:
            dest = security.parse(value, self.inputs.policy)
            if dest.origin != ("https", "hoster.example.org", 443):
                raise Rejected("provider-denied")
            kind, value = "webdl", dest.url
        digest = hashlib.sha256(f"{kind}:{value}".encode()).hexdigest()
        account = self._account()
        _safe(value, account.api_key.reveal())
        self._allowed(None)
        with self.queue._connection() as db:
            prior = db.execute("SELECT item FROM provider_creates WHERE digest=?", (digest,)).fetchone()
            if confirm is not None and not prior and not db.execute(
                    "SELECT 1 FROM provider_consent WHERE digest=? AND challenge=? AND expires>?",
                    (digest, confirm, self.queue.clock())).fetchone():
                raise ValueError
        item = prior[0] if prior else None
        if item is None:
            item = self.remote("lookup", kind, value, account.headers())
        if item is None and not prior and confirm is None:
            challenge = secrets.token_hex(24)
            with self.queue._write() as db:
                now = self.queue.clock()
                db.execute("DELETE FROM provider_consent WHERE expires<=?", (now,))
                db.execute("INSERT OR REPLACE INTO provider_consent VALUES(?,?,?)",
                           (digest, challenge, now + 300))
            return {"result": "consent-required", "kind": kind, "confirm": challenge}
        if item is None and not prior:
            self._allowed(None)
            with self.queue._write() as db:
                now = self.queue.clock()
                claimed = db.execute("""
                    INSERT OR IGNORE INTO provider_creates(digest,started)
                    SELECT digest,? FROM provider_consent WHERE digest=? AND challenge=? AND expires>?
                """, (now, digest, confirm, now)).rowcount
                if claimed:
                    db.execute("DELETE FROM provider_consent WHERE digest=?", (digest,))
            if claimed:
                try:
                    item = self.remote("create", kind, value, account.headers())
                except OSError:
                    pass
        if item is None:
            return {"result": "unknown", "kind": kind}
        if type(item) is not int or not 0 <= item < 2**63:
            raise Rejected("invalid-response")
        with self.queue._write() as db:
            db.execute("UPDATE provider_creates SET item=? WHERE digest=? AND item IS NULL", (item, digest))
        return {"result": "found", "source": {"type": "torbox", "kind": kind, "item": item}}

    def _list(self, jid, account, ref):
        data = self._call(jid, account, "mylist", {"id": ref["item"]}, web="webdl" in ref)
        return self._files(data, account, ref["item"])

    @staticmethod
    def _files(data, account, item, *, catalogue=False):
        if data is None and not catalogue:
            raise Rejected("object-missing")  # the one item asked for is gone
        if (not isinstance(data, dict) or type(data.get("id")) is not int
                or data["id"] != item):
            raise Rejected("invalid-response")
        if data.get("download_finished") is False:
            return None
        if data.get("download_finished") is not True:
            raise Rejected("invalid-response")
        present = data.get("download_present", True)
        if present is False:
            # Finished, but no longer held by the provider: nothing to list and nothing to fetch.
            if catalogue:
                return None
            raise Rejected("object-missing")
        files = data.get("files")
        if present is not True or not isinstance(files, list) or not 1 <= len(files) <= 1000:
            raise Rejected("invalid-response")
        result, seen = {}, set()
        for entry in files:
            if not isinstance(entry, dict):
                raise Rejected("invalid-response")
            fid, size, name = (entry.get(k) for k in ("id", "size", "name"))
            if (type(fid) is not int or not 0 <= fid < 2**63 or fid in seen
                    or type(size) is not int or not 0 <= size < 2**63
                    or not isinstance(name, str) or not name.isprintable()
                    or "://" in name or "?" in name or entry.get("infected")):
                raise Rejected("invalid-response")
            seen.add(fid)
            _safe(name, account.api_key.reveal())
            leaf = name.split("/")[-1]
            if not size:
                # An empty extra passes every check above, keeps its id taken and is never listed
                # or selectable. An empty video is a broken item.
                if unicodedata.normalize("NFC", leaf).lower().endswith(tuple(VIDEO)):
                    raise Rejected("invalid-response")
                continue
            result[fid] = {"file": fid, "name": leaf if catalogue else sanitise(leaf), "size": size}
        if not result and not catalogue:
            raise Rejected("object-missing")  # only empty extras: nothing to choose or fetch
        return result

    def catalogue(self):
        """Bounded owner-only comparison page. No input from the paste or download links."""
        account = self._account()
        rows = self._call(None, account, "mylist", {"limit": 50})
        if not isinstance(rows, list) or len(rows) > 50:
            raise Rejected("invalid-response")
        seen, files = set(), []
        for row in rows:
            item = row.get("id") if isinstance(row, dict) else None
            if type(item) is not int or not 0 <= item < 2**53 or item in seen:
                raise Rejected("invalid-response")
            seen.add(item)
            entries = self._files(row, account, item, catalogue=True)
            for fid, entry in (entries or {}).items():
                leaf = unicodedata.normalize("NFC", entry["name"])
                if not leaf.lower().endswith(tuple(VIDEO)):
                    continue
                if (fid >= 2**53 or entry["size"] >= 2**53 or "\\" in leaf
                        or len(leaf.encode()) > 255 or len(files) >= 1000):
                    raise Rejected("invalid-response")
                files.append({"item": item, "file": fid, "size": entry["size"],
                              "digest": hashlib.sha256(leaf.encode()).hexdigest()})
        return {"files": files, "limited": len(rows) == 50}

    def choices(self, jid):
        job = self.queue.get(jid)
        if not self.matches(job) or job["state"] != "pending-selection" or job["control"]:
            raise Conflict("Not selecting")
        ref = self.inputs.recover(jid)
        files = self._list(jid, self._account(), ref)
        if files is None:
            raise Held
        return {"type": "torbox", "kind": "webdl" if "webdl" in ref else "torrent",
                "item": ref["item"], "files": list(files.values())}

    def select(self, jid, source):
        if (not isinstance(source, dict) or set(source) != {"type", "kind", "item", "file"}
                or type(source["item"]) is not int or type(source["file"]) is not int):
            raise ValueError
        listing = self.choices(jid)
        fid = source["file"]
        if (not any(row["file"] == fid for row in listing.pop("files"))
                or source != {**listing, "file": fid}):
            raise ValueError
        canonical = torbox_source(source["kind"], source["item"], fid)
        digest = hashlib.sha256(canonical.encode()).hexdigest()
        with self.queue._write() as db:
            job = self.queue._get(db, jid)
            self.queue._ready(job)
            if job["state"] != "pending-selection":
                raise Conflict("Already selected")
            existing = db.execute("SELECT id FROM jobs WHERE input_sha256=? AND state!='cancelled'"
                                  " AND cleared=0", (digest,)).fetchone()
            if existing:
                raise Duplicate(existing[0])
            ref = json.loads(job["resource_ref"])
            self.queue._move(db, job, "resolving", input_sha256=digest,
                             resource_ref=json.dumps({**ref, "file": fid}))

    def resolve(self, job):
        jid = job["id"]
        ref = self.inputs.recover(jid)
        rows = self.driver.rpc.snapshot()
        slots = Limits(self.queue, self.driver.rpc).get()["max_concurrent"]
        busy = sum(row["status"] in {"active", "waiting"} for row in rows.values())
        if busy >= slots:
            raise Held
        splits = self.settings.torbox_splits
        if self.relay is not None:
            # The engine does not say how many connections a row holds or where they go, so every
            # active or waiting row counts as a full share of the relay's streams.
            splits = min(splits, RELAY_STREAMS - busy * splits)
            if splits < 1:
                raise Held
        account = self._account()
        files = self._list(jid, account, ref)
        if files is None:
            self.queue.wait_provider(jid)
            return
        if "file" not in ref:
            self.queue.transition(jid, "pending-selection")
            return
        selected = files.get(ref["file"])
        if not selected:
            raise Rejected("object-missing")
        size = selected["size"]
        suffix = re.search(r"\.(mkv|mp4|mov|avi|m4v|webm|ts|m2ts)\Z", selected["name"].lower())
        name = "media" + (suffix[0] if suffix else ".unknown")
        with self.queue._connection() as db:
            fits = self.driver.storage.admit(db, jid, name, size)
        if not fits:
            self.queue.transition(jid, "waiting-space")
            return
        latest = self.queue.get(jid)
        if latest["control"] or latest["state"] != "resolving":
            raise Held
        deadline = self.queue.clock() + self.settings.torbox_lifetime
        web = "webdl" in ref
        url = self._call(jid, account, "requestdl",
                         {"web_id" if web else "torrent_id": ref["item"], "file_id": ref["file"]}, web=web)
        if not isinstance(url, str):
            raise Rejected("invalid-response")
        key = account.api_key.reveal()
        dest = security.parse(url, self.inputs.policy)
        if self.relay is None:
            _safe(url, key)
            if dest.host != "cdn.example.org":
                raise Rejected("unsafe-source")
        else:
            # Only requestdl may supply an upstream. Never put a key into DNS or the path.
            _safe(url.partition("?")[0], key)
        if dest.scheme != "https" or dest.port != 443:
            raise Rejected("unsafe-source")

        def guarded(method, source, headers):
            response = self.send(method, source, headers)
            if response.status in security.REDIRECTS:
                raise Rejected("unsafe-source")
            if response.status in {401, 403, 404, 410}:
                raise Retry(0)
            _safe(response.headers.get("etag", ""), key)
            return response

        probe = Direct(self.inputs, self.driver, resolve=self.dns, send=guarded)
        transfer = probe.probe(job, url)
        if transfer.size != size:
            self.queue.transition(jid, "review")
            return
        if self.queue.clock() >= deadline:
            raise Retry(0)
        # The signed URL rotates. Scope the strong tag to the stable item/file IDs.
        identity = f"{job['input_sha256']}:{transfer.etag}" if transfer.etag else None
        if self.relay is not None:
            if not transfer.range_verified or not transfer.etag:
                raise Rejected("invalid-response")
            self._allowed(jid)
            try:
                local = self.relay.issue(jid, transfer.source, size, transfer.etag, deadline)
            except PermissionError:
                # Gate closed between probing the object and issuing the private URL.
                raise Held from None
            except ValueError:
                if self.queue.clock() >= deadline:
                    raise Retry(0) from None  # the link's lifetime ran out just before the grant
                raise Rejected("invalid-response") from None
            transfer = replace(transfer, source=local)
        if getattr(self.settings, "import_auto_accept", False) and suffix:
            # Only the vetted catalogue leaf, never the temporary download URL.
            with self.queue._write() as db:
                db.execute("UPDATE jobs SET title_hint=? WHERE id=? AND state='resolving'",
                           (selected["name"][:suffix.start()], jid))
        return replace(transfer, name=name, validator=identity, splits=splits)
