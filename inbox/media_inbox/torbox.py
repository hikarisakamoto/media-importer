"""TorBox selection and preparation. Requires an explicitly supplied transport."""

import hashlib
import http.client
import json
import re
import struct
import sys
import threading
import unicodedata
from contextlib import contextmanager
from dataclasses import replace
from urllib.parse import unquote, urlencode

from . import providers, security
from .db import Conflict, Duplicate
from .direct import Direct, Held, Rejected, Retry, request, retry_after
from .inputs import torbox_source
from .inventory import VIDEO, sanitise
from .limits import Limits
from .relay import surrogate

RELAY_STREAMS = 4  # relay.Relay.slots: upstream streams the relay serves at once, over every transfer
CATALOGUE_FOR = 30  # seconds one provider listing answers catalogue requests
WINDOW = 65536  # bytes at each end of a file that its OpenSubtitles hash covers


def _safe(value, key):
    for _ in range(5):
        if key in value:
            raise Rejected("provider-key-exposed")
        decoded = unquote(value)
        if value == decoded:
            return
        value = decoded
    raise Rejected("invalid-response")


@contextmanager
def _stage(jid, check):
    """Name, in one log line, the step whose reply was refused as `invalid-response`. The job shows
    only that code; the line holds the job and the step, never a value from the provider."""
    try:
        yield
    except Rejected as refusal:
        if refusal.args[:1] == ("invalid-response",):
            print(f"media-inbox: job {jid} provider reply refused ({check})", file=sys.stderr, flush=True)
        raise


def window(source, start, length, total, modified):
    """`length` bytes from offset `start` of a vetted object of `total` bytes. The reply must be
    exactly that range of an object with that Last-Modified date, unencoded; anything else is
    refused, and a link that no longer answers is tried again."""
    last = start + length - 1
    conn = security.connection(source)
    try:
        conn.request("GET", source.destination.target, headers={"Range": f"bytes={start}-{last}"})
        with conn.getresponse() as reply:
            if reply.status in {401, 403, 404, 408, 410, 429} or 500 <= reply.status < 600:
                raise Retry(0)
            fields = reply.headers
            if (reply.status != 206 or "Transfer-Encoding" in fields or "Content-Encoding" in fields
                    or fields.get_all("Content-Range") != [f"bytes {start}-{last}/{total}"]
                    or fields.get_all("Content-Length") != [str(length)]
                    or fields.get_all("Last-Modified") != [modified]):
                raise Rejected("invalid-response")
            data = reply.read(length + 1)
    except (OSError, http.client.HTTPException):
        raise Retry(0) from None
    finally:
        conn.close()
    if len(data) != length:
        raise Rejected("invalid-response")
    return data


class TorBox(Direct):
    due = Direct.due | {"pending-provider"}

    def __init__(self, inputs, driver, settings, *, relay, secret=providers.PROVIDERS,
                 api=None, resolve=security.system_resolve, send=request, read=window):
        super().__init__(inputs, driver, resolve=resolve, send=send)
        self.settings, self.secret, self.api, self.read = settings, secret, api, read
        # Every download goes through the relay; the engine never sees the provider's link.
        self.relay = relay
        self._listing, self._listed = threading.Lock(), None    # the catalogue kept for CATALOGUE_FOR

    def tick(self):
        if self.api is not None and self.settings.torbox_auth != "disabled":
            super().tick()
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

    def _call(self, jid, account, endpoint, params):
        self._allowed(jid)
        headers = account.headers()
        if endpoint == "requestdl":
            # The transport takes the key for requestdl only as a query parameter.
            params["token"] = account.api_key.reveal()
            headers = {}
        target = f"/v1/api/torrents/{endpoint}?" + urlencode(params)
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

    def _list(self, jid, account, ref, hashes=None):
        if "webdl" in ref:
            # An older database may hold a web download. Its item number is not a torrent's,
            # so never look it up as one.
            raise Rejected("unsafe-source")
        # One item by its number. The provider deprecated `mylist?id=` for this route.
        data = self._call(jid, account, "myitem", {"id": ref["item"]})
        return self._files(data, account, ref["item"], hashes=hashes)

    @staticmethod
    def _files(data, account, item, *, catalogue=False, hashes=None):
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
            if hashes is not None:
                # The provider's OpenSubtitles hash of the file, when it gives a well-formed one.
                digest = entry.get("opensubtitles_hash")
                hashes[fid] = (digest if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{16}", digest)
                               else None)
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
        """Bounded comparison page. No input from the paste or download links.

        One provider listing answers every request for CATALOGUE_FOR seconds, whoever asks, so an open
        page or a script cannot use up the provider's rate limit. A refusal or a fault is not kept, and
        the gates are asked on every request.
        """
        account = self._account()
        self._allowed(None)
        with self._listing:    # requests that arrive together share one provider call
            now = self.queue.clock()
            if self._listed is None or not 0 <= now - self._listed[0] < CATALOGUE_FOR:
                self._listed = now, self._list_all(account)
            return self._listed[1]

    def _list_all(self, account):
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
        return {"type": "torbox", "kind": "torrent", "item": ref["item"], "files": list(files.values())}

    def select(self, jid, source):
        if (not isinstance(source, dict) or set(source) != {"type", "kind", "item", "file"}
                or type(source["item"]) is not int or type(source["file"]) is not int):
            raise ValueError
        listing = self.choices(jid)
        fid = source["file"]
        if (not any(row["file"] == fid for row in listing.pop("files"))
                or source != {**listing, "file": fid}):
            raise ValueError
        canonical = torbox_source(source["item"], fid)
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

    def _content(self, jid, source, size, modified, expected):
        """Whether the object behind the link is the file the provider lists, as far as the
        provider's OpenSubtitles hash can tell: the length plus the 64-bit sums of the first and
        the last 64 KiB. It says nothing about the bytes between. True without a hash to compare,
        or for a file too short to have two whole windows."""
        if expected is None or size < 2 * WINDOW:
            return True
        total = size
        for start in (0, size - WINDOW):
            self._allowed(jid)
            total += sum(struct.unpack(f"<{WINDOW // 8}Q", self.read(source, start, WINDOW, size, modified)))
        return f"{total & 0xFFFFFFFFFFFFFFFF:016x}" == expected

    def resolve(self, job):
        jid = job["id"]
        ref = self.inputs.recover(jid)
        rows = self.driver.rpc.snapshot()
        slots = Limits(self.queue, self.driver.rpc).get()["max_concurrent"]
        busy = sum(row["status"] in {"active", "waiting"} for row in rows.values())
        if busy >= slots:
            raise Held
        # The engine does not say how many connections a row holds or where they go, so every
        # active or waiting row counts as a full share of the relay's streams.
        splits = self.settings.torbox_splits
        splits = min(splits, RELAY_STREAMS - busy * splits)
        if splits < 1:
            raise Held
        account = self._account()
        hashes = {}
        with _stage(jid, "item"):
            files = self._list(jid, account, ref, hashes)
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
        with _stage(jid, "link"):
            url = self._call(jid, account, "requestdl", {"torrent_id": ref["item"], "file_id": ref["file"]})
            if not isinstance(url, str):
                raise Rejected("invalid-response")
        key = account.api_key.reveal()
        dest = security.parse(url, self.inputs.policy)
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
        with _stage(jid, "probe"):
            transfer = probe.probe(job, url)
        if transfer.size != size:
            self.queue.transition(jid, "review")
            return
        if self.queue.clock() >= deadline:
            raise Retry(0)
        tag, modified = transfer.etag, None
        with _stage(jid, "validator"):
            if not transfer.range_verified:
                raise Rejected("invalid-response")
            if not tag:
                # The provider's file server may send no ETag. The object's length and its
                # Last-Modified date then stand in for it: the relay requires that date on every
                # upstream reply and gives the engine a tag made from both.
                modified = transfer.modified
                if not modified:
                    raise Rejected("invalid-response")
                tag = surrogate(size, modified)
        if modified:
            with _stage(jid, "content"):
                same = self._content(jid, transfer.source, size, modified, hashes.get(ref["file"]))
            if not same:
                # The link does not lead to the file the provider lists: nothing is downloaded.
                print(f"media-inbox: job {jid} needs review (provider content differs)",
                      file=sys.stderr, flush=True)
                self.queue.transition(jid, "review")
                return
            if self.queue.clock() >= deadline:
                raise Retry(0)
        # The signed URL rotates. Scope the strong tag to the stable item/file IDs.
        identity = f"{job['input_sha256']}:{tag}"
        self._allowed(jid)
        try:
            local = self.relay.issue(jid, transfer.source, size, tag, deadline, modified)
        except PermissionError:
            # Gate closed between probing the object and issuing the private URL.
            raise Held from None
        except ValueError:
            if self.queue.clock() >= deadline:
                raise Retry(0) from None  # the link's lifetime ran out just before the grant
            with _stage(jid, "grant"):
                raise Rejected("invalid-response") from None
        transfer = replace(transfer, source=local, etag=tag)
        if getattr(self.settings, "import_auto_accept", False) and suffix:
            # Only the vetted catalogue leaf, never the temporary download URL.
            with self.queue._write() as db:
                db.execute("UPDATE jobs SET title_hint=? WHERE id=? AND state='resolving'",
                           (selected["name"][:suffix.start()], jid))
        return replace(transfer, name=name, validator=identity, splits=splits)
