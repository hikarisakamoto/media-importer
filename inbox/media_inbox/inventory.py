"""Inventory a finished job directory without letting any entry escape it.

The walk uses directory file descriptors only: every child is opened relative to its
parent's descriptor with O_NOFOLLOW, then its fstat must match the lstat seen when the
directory was listed (same device and inode, a regular file with one link). A symlink,
special file, hard-link alias, mount crossing or swap during the walk is never followed
or read; it is recorded and quarantines the job. Nothing is moved, modified or deleted
here; the result says what the organiser should do with the job as a whole.

Decisions: `quarantine` (executables, shortcuts, spoofed names, links, special files,
races) wins over `review` (archives, unknown files, unsafe names, unmatched sidecars,
limits, no video), which wins over `proceed`. Mixed packs are never split here: one
dangerous file holds back every file of the job.
"""

import os
import re
import stat
import unicodedata
from collections import Counter
from dataclasses import dataclass

VIDEO = frozenset({".mkv", ".mp4", ".m4v", ".mov", ".avi", ".ts", ".m2ts", ".webm"})
SUBTITLE = frozenset({".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".sup"})
INFO = frozenset({".nfo", ".sfv", ".md5", ".txt"})
IMAGE = frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"})
ARCHIVE = frozenset({".rar", ".zip", ".zipx", ".7z", ".tar", ".tgz", ".tbz2", ".txz", ".gz", ".bz2", ".xz",
                     ".zst", ".lz", ".lzh", ".arj", ".cab", ".iso", ".img"})
ARCHIVE_VOLUME = re.compile(r"\.(r\d{2,3}|\d{3}|part\d+\.rar|7z\.\d{3}|zip\.\d{3}|z\d{2})$")
EXECUTABLE = frozenset({".exe", ".msi", ".bat", ".cmd", ".com", ".scr", ".pif", ".ps1", ".vbs", ".vbe", ".js",
                        ".jse", ".wsf", ".wsh", ".hta", ".jar", ".sh", ".bash", ".py", ".pl", ".apk", ".dll",
                        ".reg", ".appimage", ".deb", ".rpm", ".cpl", ".msc", ".dmg", ".pkg", ".run", ".bin"})
SHORTCUT = frozenset({".lnk", ".url", ".webloc", ".desktop", ".scf", ".inf"})
EXECUTABLE_MAGIC = (b"MZ", b"\x7fELF", b"#!", b"\xca\xfe\xba\xbe", b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe")
ARCHIVE_MAGIC = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08", b"Rar!\x1a\x07", b"7z\xbc\xaf\x27\x1c",
                 b"\x1f\x8b", b"\xfd7zXZ\x00", b"BZh", b"\x28\xb5\x2f\xfd", b"MSCF")
SAMPLE = re.compile(r"(^|[\W_])sample([\W_]|$)", re.IGNORECASE)
NAME_BYTES = 180

QUARANTINE = frozenset({"executable", "shortcut", "spoof", "symlink", "special", "hardlink", "race", "mount"})
REVIEW = frozenset({"archive", "unknown", "name", "unmatched", "limit", "empty", "no-video", "unreadable"})


class InventoryError(OSError):
    """The job directory itself cannot be opened safely; the message is a reason code."""


@dataclass(frozen=True, slots=True)
class Entry:
    parts: tuple[str, ...]      # raw names from the job directory down; open only via directory fds
    path: str                   # sanitised display path, never used to open anything
    role: str                   # video, sample, subtitle, info, image, archive, executable, shortcut, unknown, rejected
    reason: str | None          # why it holds the job back, if it does
    size: int
    device: int
    inode: int
    sidecar_of: str | None = None   # display path of the matching video, for subtitles


@dataclass(frozen=True, slots=True)
class Inventory:
    decision: str               # proceed, review or quarantine
    reasons: tuple[str, ...]
    entries: tuple[Entry, ...]

    @property
    def event(self) -> dict:
        """A summary for the job's event log: codes and counts, no file names."""
        return {
            "decision": self.decision,
            "reasons": list(self.reasons),
            "roles": dict(sorted(Counter(e.role for e in self.entries).items())),
            "files": len(self.entries),
            "bytes": sum(e.size for e in self.entries),
        }


def _folded(name: str) -> str:
    """Compatibility-folded lower-case name for classification: full-width and other
    look-alike forms collapse, trailing dots and spaces (ignored by Windows) go."""
    return unicodedata.normalize("NFKC", name).casefold().rstrip(". ")


def _spoofed(name: str) -> bool:
    # Bidi overrides, zero-width and other format characters disguise extensions.
    return any(unicodedata.category(c) == "Cf" for c in name)


def _unsafe(name: str) -> bool:
    return (
        name in ("", ".", "..") or "/" in name or "\\" in name
        or any(unicodedata.category(c) in ("Cc", "Cs") for c in name)  # Cs: undecodable bytes
    )


def sanitise(name: str, limit: int = NAME_BYTES) -> str:
    """NFC, no control/format characters or separators, collapsed spaces, no leading dots,
    at most `limit` UTF-8 bytes; a short ASCII extension is kept."""
    text = unicodedata.normalize("NFC", name)
    text = "".join(" " if c.isspace() else c for c in text
                   if c not in "/\\" and unicodedata.category(c) not in ("Cc", "Cf", "Cs"))
    text = re.sub(r" +", " ", text).strip(" ").lstrip(".").rstrip(". ") or "file"
    stem, dot, extension = text.rpartition(".")
    if not (dot and stem and extension.isascii() and extension.isalnum() and len(extension) <= 8):
        stem, extension = text, ""
    suffix = f".{extension}" if extension else ""
    stem = stem.encode()[: limit - len(suffix.encode())].decode(errors="ignore").rstrip(". ") or "file"
    return stem + suffix


def _classify(name: str, head: bytes) -> tuple[str, str | None]:
    folded = _folded(name)
    extension = os.path.splitext(folded)[1]
    if head.startswith(EXECUTABLE_MAGIC):
        return "executable", "executable"
    if extension in EXECUTABLE:
        return "executable", "executable"
    if extension in SHORTCUT:
        return "shortcut", "shortcut"
    if (head.startswith(ARCHIVE_MAGIC) or head[257:262] == b"ustar" or extension in ARCHIVE
            or ARCHIVE_VOLUME.search(folded) or ".tar." in folded):
        return "archive", "archive"
    if extension in VIDEO:
        return "video", None
    if extension in SUBTITLE:
        return "subtitle", None
    if extension in INFO:
        return "info", None
    if extension in IMAGE:
        return "image", None
    return "unknown", "unknown"


class _Walk:
    def __init__(self, max_entries: int, max_depth: int):
        self.max_entries, self.max_depth = max_entries, max_depth
        self.entries: list[Entry] = []
        self.reasons: set[str] = set()
        self.seen = 0
        self.device = -1

    def reject(self, parts, reason, info=None):
        self.reasons.add(reason)
        self.entries.append(Entry(
            tuple(parts), "/".join(sanitise(p) for p in parts), "rejected", reason,
            info.st_size if info and stat.S_ISREG(info.st_mode) else 0,
            info.st_dev if info else 0, info.st_ino if info else 0))

    def directory(self, fd: int, parts: tuple[str, ...]) -> None:
        try:
            listing = sorted(os.scandir(fd), key=lambda e: e.name)
        except OSError:
            self.reasons.add("unreadable")
            return
        for item in listing:
            self.seen += 1
            if self.seen > self.max_entries:
                self.reasons.add("limit")
                return
            name, here = item.name, (*parts, item.name)
            if _spoofed(name):
                self.reasons.add("spoof")
            elif _unsafe(name):
                self.reasons.add("name")
            try:
                listed = item.stat(follow_symlinks=False)
            except OSError:
                self.reject(here, "race")
                continue
            if stat.S_ISLNK(listed.st_mode):
                self.reject(here, "symlink", listed)
            elif stat.S_ISDIR(listed.st_mode):
                if len(here) > self.max_depth:
                    self.reasons.add("limit")
                    continue
                child = self.open(here, name, fd, listed, os.O_DIRECTORY)
                if child is not None:
                    try:
                        self.directory(child, here)
                    finally:
                        os.close(child)
            elif stat.S_ISREG(listed.st_mode):
                self.file(here, name, fd, listed)
            else:
                self.reject(here, "special", listed)

    def open(self, parts, name, parent, listed, kind) -> int | None:
        """Open a listed child through its parent's fd; any difference from the listing
        means the entry was swapped, and nothing of the new object is read."""
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NOCTTY | os.O_NONBLOCK | os.O_CLOEXEC | kind
        try:
            fd = _open(name, flags, parent)
        except OSError:
            self.reject(parts, "race", listed)
            return None
        opened = os.fstat(fd)
        reason = None
        if (opened.st_dev, opened.st_ino) != (listed.st_dev, listed.st_ino):
            reason = "race"
        elif opened.st_dev != self.device:
            reason = "mount"
        elif kind == 0 and not stat.S_ISREG(opened.st_mode):
            reason = "special"
        elif kind == 0 and opened.st_nlink != 1:
            reason = "hardlink"
        if reason:
            os.close(fd)
            self.reject(parts, reason, opened)
            return None
        return fd

    def file(self, parts, name, parent, listed) -> None:
        fd = self.open(parts, name, parent, listed, 0)
        if fd is None:
            return
        try:
            head = os.pread(fd, 512, 0)
            size = os.fstat(fd).st_size
        except OSError:
            self.reject(parts, "unreadable", listed)
            return
        finally:
            os.close(fd)
        role, reason = _classify(name, head)
        if role == "video" and (SAMPLE.search(_folded(name))
                                or any(_folded(p) in ("sample", "samples") for p in parts[:-1])):
            role = "sample"
        if reason:
            self.reasons.add(reason)
        self.entries.append(Entry(tuple(parts), "/".join(sanitise(p) for p in parts), role, reason,
                                  size, listed.st_dev, listed.st_ino))


def _open(name: str, flags: int, dir_fd: int) -> int:
    return os.open(name, flags, dir_fd=dir_fd)


def _match_sidecars(entries: list[Entry]) -> tuple[list[Entry], bool]:
    """Pair each subtitle with the video in the same folder whose stem it extends
    (`Film.mkv` ← `Film.en.forced.srt`); the longest matching stem wins."""
    videos = {}
    for e in entries:
        if e.role in ("video", "sample"):
            folder, stem = e.parts[:-1], os.path.splitext(_folded(e.parts[-1]))[0]
            videos.setdefault(folder, []).append((stem, e.path))
    result, unmatched = [], False
    for e in entries:
        if e.role == "subtitle":
            stem = os.path.splitext(_folded(e.parts[-1]))[0]
            matches = [(len(v), path) for v, path in videos.get(e.parts[:-1], ())
                       if stem == v or stem.startswith(v + ".")]
            if matches:
                e = Entry(e.parts, e.path, e.role, None, e.size, e.device, e.inode, max(matches)[1])
            else:
                e = Entry(e.parts, e.path, e.role, "unmatched", e.size, e.device, e.inode)
                unmatched = True
        result.append(e)
    return result, unmatched


def inventory(parent: str | os.PathLike, job: str, *, max_entries: int = 1000, max_depth: int = 6) -> Inventory:
    """Inventory `parent/job`. `job` must be one plain name (the job id); `parent` is the
    inbox's own downloads directory, never a submitted path."""
    if _unsafe(job) or _spoofed(job):
        raise InventoryError("job")
    walk = _Walk(max_entries, max_depth)
    try:
        base = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        raise InventoryError("parent") from None
    try:
        try:
            root = _open(job, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, base)
        except OSError:
            raise InventoryError("job") from None
    finally:
        os.close(base)
    try:
        walk.device = os.fstat(root).st_dev
        walk.directory(root, ())
    finally:
        os.close(root)

    entries, unmatched = _match_sidecars(walk.entries)
    reasons = walk.reasons | ({"unmatched"} if unmatched else set())
    if not entries:
        reasons.add("empty")
    elif not any(e.role == "video" for e in entries):
        reasons.add("no-video")
    decision = "quarantine" if reasons & QUARANTINE else "review" if reasons else "proceed"
    return Inventory(decision, tuple(sorted(reasons)), tuple(entries))
