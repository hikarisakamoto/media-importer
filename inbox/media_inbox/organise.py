"""Single-worker completion, automatic single-file intake and owner review."""

import ctypes
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import unicodedata
from pathlib import PurePosixPath

from . import naming
from .cleanup import DIRECTORY, _identity, _open
from .db import Conflict
from .imports import File, partial
from .inventory import inventory, sanitise
from .validation import validate


def _move(root, jid, area, target):
    if area == target:
        return
    src = os.open(root / area, DIRECTORY)
    try:
        dst = os.open(root / target, DIRECTORY)
        try:
            name = jid.encode("ascii")
            # Linux RENAME_NOREPLACE; an existing empty directory also wins.
            if ctypes.CDLL(None, use_errno=True).renameat2(src, name, dst, name, 1):
                raise OSError(ctypes.get_errno(), "Staging move failed")
            os.fsync(dst)
            os.fsync(src)
        finally:
            os.close(dst)
    finally:
        os.close(src)


# Reasons of the video probes that a second look may change: the disk was slow, or the inbox was updated.
# Anyone who may add a download may ask for it, since adding the same file again would do no less.
RECHECK = frozenset({"probe", "stream", "duration", "head", "tail", "timeout"})
# Of those, the ones given only after a video picture was found in the file. The owner may add such a
# file all the same ("anyway"); no other check is waived.
ANYWAY = frozenset({"duration", "head", "tail"})
# How a second look is stored in `review_action`: a decision with nothing in it, which an earlier release
# reads as a plain scan.
AGAIN = "{}"


def _fix(data):
    if data == {"confirm": True} and data["confirm"] is True:
        return data
    if "anyway" in data and (not isinstance(data["anyway"], str) or data["anyway"] not in ANYWAY):
        raise ValueError
    if set(data) - {"anyway"} not in ({"title"}, {"title", "year"}, {"title", "season", "episode"}):
        raise ValueError
    title = data["title"]
    if (not isinstance(title, str) or not re.fullmatch(r"[\w '(),&+.-]{1,120}", title)
            or title != sanitise(title) or ".." in title):
        raise ValueError
    for key, low, high in (("year", 1800, 2099), ("season", 1, 99), ("episode", 1, 999)):
        if key in data and (type(data[key]) is not int or not low <= data[key] <= high):
            raise ValueError
    return data


_TITLE = re.compile(r"[\w '(),&+.-]")  # one character of a title _fix accepts
_OPEN, _CLOSE = "[{<", "]}>"
TITLE_BYTES = 170  # leaves room for the extension in a 180-byte file name (inventory.NAME_BYTES)


def _label(text):
    """Turn a provider's file label into a title _fix accepts, or None when nothing usable is left.

    Other brackets become parentheses, a colon becomes " -", a combining mark that did not compose
    with its letter is dropped, and every other character outside the title alphabet (separators,
    controls, format characters, symbols) becomes a space; runs of dots and spaces collapse. The
    result is cut to 120 characters and TITLE_BYTES bytes at a word boundary.
    """
    if not isinstance(text, str):
        return None
    words = []
    for c in unicodedata.normalize("NFKC", text):
        if _TITLE.fullmatch(c):
            words.append(c)
        elif c in _OPEN or c in _CLOSE:
            words.append("(" if c in _OPEN else ")")
        elif unicodedata.category(c).startswith("M"):
            continue  # the title alphabet has no marks; a space would split the word
        else:
            words.append(" -" if c == ":" else " ")
    title = re.sub(r"\.{2,}", " ", "".join(words))
    title = re.sub(r" +", " ", title).strip(" .-")
    while len(title) > 120 or len(title.encode()) > TITLE_BYTES:
        limit = min(120, len(title) - 1)
        head = title[:limit] if title[limit] == " " else title[:limit].rpartition(" ")[0]
        title = (head or title[:limit]).rstrip(" .-")
    if not any(c.isalnum() for c in title):
        return None
    try:
        return _fix({"title": title})["title"]
    except ValueError:
        return None


_GROUP = re.compile(r"\s*\[[^\[\]]*\]")  # a release group in front of the title


def _automatic(text, category):
    """The title form the inbox fills in for a provider's file label: the short name where the label
    reads clearly, else the label itself; None when nothing usable is left of it."""
    label = _label(text)
    if label is None:
        return None
    short = naming.form(_label(_GROUP.sub("", text, count=1) if _GROUP.match(text) else text) or "")
    if short and not (category == "movie" and "season" in short):
        try:
            return _fix(short)
        except ValueError:
            pass  # a number or a title the form does not take
    return {"title": label}


def _targets(entries, fix):
    if "title" not in fix:
        return naming.plan([e.path for e in entries])
    videos = [e for e in entries if e.role == "video"]
    if len(videos) != 1:
        return naming.Plan("pack", {})
    title = fix["title"]
    if "year" in fix:
        title += f" ({fix['year']})"
    base = f"{title}/{title}"
    if "season" in fix:
        season = fix["season"]
        base = f"{title}/Season {season:02}/{title} S{season:02}E{fix['episode']:02}"
    video = PurePosixPath(videos[0].path)
    paths = {str(video): base + video.suffix.lower()}
    for e in entries:
        if e.role == "subtitle":
            sub = PurePosixPath(e.path)
            tags = sub.stem[len(video.stem):].lower()
            if (e.sidecar_of != str(video) or not sub.stem.startswith(video.stem)
                    or not naming._LANG.fullmatch(tags)):
                return naming.Plan("sidecar", {})
            paths[e.path] = base + tags + sub.suffix.lower()
    if any(p != sanitise(p) for target in paths.values() for p in target.split("/")):
        return naming.Plan("length", {})
    return naming.Plan(None, paths)


class Organiser:
    def __init__(self, imports, *, auto=False):
        self.auto = auto
        self.imports, self.queue = imports, imports.queue
        self.root = imports.storage.root
        self._key = secrets.token_bytes(32)

    def held(self, jid, confirm=None):
        """One short-lived removal capability per safe file, never a caller-supplied path."""
        with self.queue._write() as db:
            job = self.queue._get(db, jid)
            self.queue._ready(job)
            area = job["state"]
            if (area not in {"review", "quarantine"} or not job["review_snapshot"]
                    or job["review_action"] or self._area(jid) != area
                    or db.execute("SELECT 1 FROM files WHERE job_id=? AND final_path IS NOT NULL",
                                  (jid,)).fetchone()):
                raise Conflict("Not held")
            now = int(self.queue.clock())
            expiry = now + 60
            if confirm is not None:
                if not isinstance(confirm, str) or not re.fullmatch(r"[0-9]{1,12}:[0-9a-f]{64}", confirm):
                    raise ValueError
                expiry = int(confirm.split(":")[0])
                if not now < expiry <= now + 60:
                    raise Conflict("Expired")
            root = self.root / area
            entries = inventory(root, jid).entries
            items = []
            for entry in entries:
                item = dict(name=entry.path, role=entry.role, size=entry.size)
                items.append(item)
                if entry.role == "rejected" or "/".join(entry.parts) != entry.path:
                    continue
                with _open(root, jid + "/" + entry.path) as (parent, name, identity):
                    if identity[:3] != (entry.device, entry.inode, entry.size):
                        raise Conflict("Changed")
                    payload = json.dumps([jid, area, entry.path, identity, expiry]).encode()
                    tag = hmac.digest(self._key, payload, "sha256").hex()
                    item["confirm"] = f"{expiry}:{tag}"
                    if confirm and hmac.compare_digest(confirm, item["confirm"]):
                        if _identity(parent, name) != identity:
                            raise Conflict("Changed")
                        os.unlink(name, dir_fd=parent)
                        os.fsync(parent)
                        if len(entries) == 1 and not inventory(root, jid).entries:
                            self.queue._move(db, job, "cancelled")
                            return {"state": "cancelled"}
                        self.queue._move(db, job, area, review_reason="changed")
                        return {"state": area}
            if confirm is not None:
                raise Conflict("Changed")
            return {"items": items}

    def request(self, jid, action, data):
        if action == "release":
            if data:
                raise ValueError
            payload = "release"
        elif action == "recheck":
            if data:
                raise ValueError
            payload = AGAIN
        else:
            payload = json.dumps(_fix(data), sort_keys=True)
        with self.queue._write() as db:
            job = self.queue._get(db, jid)
            self.queue._ready(job)
            if action == "fix" and job["state"] in {"organising", "waiting-library", "imported"}:
                return job["state"]
            if (job["state"] != ("quarantine" if action == "release" else "review")
                    or job["review_action"] not in (None, payload) or not job["review_snapshot"]):
                raise Conflict("Not awaiting this action")
            if action == "recheck" and job["review_reason"] not in RECHECK:
                raise Conflict("Another look changes nothing")
            if action == "fix" and data.get("anyway", job["review_reason"]) != job["review_reason"]:
                raise Conflict("Held for another reason")  # not the one the owner saw
            if action == "fix" and job["review_reason"] == "no-video":
                raise ValueError  # A title cannot establish a file's type.
            if action == "fix" and "title" in data:
                category = job["category_hint"]
                if ((category == "movie" and "season" in data)
                        or (category == "series" and "season" not in data)):
                    raise ValueError
            db.execute("UPDATE jobs SET review_action=? WHERE id=?", (payload, jid))
            return job["state"]

    def _area(self, jid):
        areas = []
        for area in ("incoming", "review", "quarantine"):
            try:
                info = (self.root / area / jid).lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(info.st_mode):
                raise Conflict("Unsafe staging path")
            areas.append(area)
        if len(areas) != 1:
            raise Conflict("Ambiguous staging directory")
        return areas[0]

    def _scan(self, job, area, fix):
        jid = job["id"]
        parent = self.root / area
        inv = inventory(parent, jid)
        if inv.decision != "proceed":
            return inv.decision, inv.reasons[0], []
        if any(e.role not in {"video", "subtitle"} or "/".join(e.parts) != e.path for e in inv.entries):
            return "review", "unsupported", []
        videos = [e for e in inv.entries if e.role == "video"]
        if job["transfer_name"]:
            if len(videos) != 1 or videos[0].path != job["transfer_name"] or not job["expected_size"]:
                return "review", "size", []
        elif sum(e.size for e in inv.entries) != job["expected_size"]:
            return "review", "size", []
        files, failed = [], None
        for e in inv.entries:
            with _open(parent, jid + "/" + e.path) as (folder, name, identity):
                if identity[:3] != (e.device, e.inode, e.size) or not e.size:
                    return "review", "changed", []
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
                try:
                    info = os.fstat(fd)
                    if (info.st_dev, info.st_ino) != identity[:2]:
                        return "review", "changed", []
                    if e.role == "video":
                        result = validate(fd, e, expected_size=job["expected_size"] if job["transfer_name"]
                                          else e.size, category=job["category_hint"] or "video",
                                          largest_size=max(v.size for v in videos))
                        if result.reason and result.reason != fix.get("anyway"):
                            if not result.sha256:
                                return "review", result.reason, []
                            failed = failed or result.reason
                        digest = result.sha256
                    else:
                        with os.fdopen(os.dup(fd), "rb") as stream:
                            digest = hashlib.file_digest(stream, "sha256").hexdigest()
                    files.append((e, partial(fd, e.size), digest))
                finally:
                    os.close(fd)
        plan = _targets(inv.entries, fix)
        reason = failed or plan.reason
        if not reason and not fix.get("title") and any(PurePosixPath(v.path).stem == "media" for v in videos):
            reason = "title"
        return "review", reason or "confirmation-required", [
            File(e.path, plan.paths.get(e.path, ""), e.role, e.size, sample, digest, e.device, e.inode)
            for e, sample, digest in files]

    def _process(self, job):
        jid, action = job["id"], job["review_action"]
        area = self._area(jid)
        fix = json.loads(action) if action and action != "release" else {}
        first = job["state"] == "verifying" and not action
        automatic = (self.auto and (first or (job["state"] == "review" and action == AGAIN))
                     and job["transfer_name"] and job["category_hint"] != "series"
                     and PurePosixPath(job["transfer_name"]).stem == "media")
        if automatic:
            # Only the provider's label is read, never the link: signed paths are private.
            fix = ((_automatic(job["title_hint"], job["category_hint"]) if job["provider"] == "torbox" else None)
                   or {"title": "Watch Later " + jid[-8:]})
        target, reason, files = self._scan(job, area, fix)
        snapshot = hashlib.sha256(json.dumps(sorted(
            (f.source, f.device, f.inode, f.digest) for f in files)).encode()).hexdigest()
        if fix and not automatic and reason == "confirmation-required":
            if snapshot == job["review_snapshot"] and area == "review":
                self.imports.confirm(jid, files, action=action)
                return
            reason = "changed"
        with self.queue._write() as db:
            current = self.queue._get(db, jid)
            self.queue._ready(current)
            if (current["state"], current["review_action"]) != (job["state"], action):
                raise Conflict("Stale review")
            _move(self.root, jid, area, target)
            # Reuse the durable review handoff. The next pass checks the snapshot
            # again before placement, including after a worker restart.
            accept = automatic and reason == "confirmation-required" and len(files) == 1
            self.queue._move(db, current, target, review_reason=reason,
                             review_action=json.dumps(fix, sort_keys=True) if accept else None,
                             review_snapshot=snapshot)

    def tick(self):
        """One job per pass; idle and unconfirmed reviews never open the library."""
        with self.queue._connection() as db:
            hold = self.queue._maintenance(db)
            job = db.execute("""SELECT * FROM jobs WHERE control IS NULL AND
                (?=0 OR id=? OR state IN ('verifying','organising','quarantine')) AND
                (state='organising' OR state='verifying' OR review_action IS NOT NULL
                 OR (state='waiting-library' AND next_attempt_at<=?))
                 ORDER BY state='organising' DESC, state='verifying' DESC, seq LIMIT 1""",
                             (hold["paused"], hold["canary"], self.queue.clock())).fetchone()
        if not job:
            return
        if job["state"] in {"organising", "waiting-library"}:
            self.imports.run(job["id"])
        else:
            self._process(job)
