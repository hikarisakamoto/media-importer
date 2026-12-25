"""A pasted stream add-on link, read down to the torrent it plays.

A playback link of a stream add-on names one torrent, by its info hash, either in the link itself
or in the address the link's host redirects to. `read()` takes the hash, and what the text says
about the file, out of one such text and opens no connection. `ask()` sends the link's host one
request, follows nothing, and returns the address the host redirects to, for `read()`.

Nothing here stores or logs a link, a redirect or a part of one. A `Hint` holds the hash, the
SHA-256 of a file name and two numbers; the hash is used for one lookup and is not kept either.
`tests/vectors/torrent_link_vectors.json` holds the cases this reader and the clients' reader
(`streamTorrent` in stream.js) must decide alike.
"""

import hashlib
import re
import unicodedata
from dataclasses import dataclass
from urllib.parse import parse_qsl, unquote, urlsplit

from . import security
from .inventory import VIDEO

MAX_TEXT = 8192  # characters of a link or of a redirect address
HASH = re.compile(r"[0-9A-Fa-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")
# The episode numbering naming.py reads in a file name; the third group is the end of a range.
EPISODE = re.compile(r"(?i)(?<![a-z0-9])s(\d{1,2})e(\d{1,3})(?:(?:-e?|e)(\d{1,3}))?(?![a-z0-9])")
SCOPE = re.compile(r"(?i)s([0-9]{1,2})e([0-9]{1,3})", re.ASCII)
REDIRECTS = frozenset({301, 302, 303, 307, 308})


class Unresolved(ValueError):
    """A link that names no torrent the inbox can queue; the message is a fixed reason code."""


@dataclass(frozen=True, slots=True)
class Hint:
    """What a link says about its file: the torrent's info hash (40 lower-case hex digits), the
    SHA-256 of the file's name when the link holds exactly one, and its season and episode."""

    hash: str
    name: str | None = None
    episode: tuple[int, int] | None = None


def digest(leaf):
    """The SHA-256 a file name is compared by: of its NFC form, as UTF-8."""
    return hashlib.sha256(unicodedata.normalize("NFC", leaf).encode()).hexdigest()


def episode(leaf):
    """The season and episode in a file name, when it names exactly one episode."""
    found = EPISODE.findall(leaf)
    if any(last for _, _, last in found):
        return None  # a file that holds a range of episodes is nobody's single episode
    numbers = {(int(season), int(number)) for season, number, _ in found}
    return numbers.pop() if len(numbers) == 1 else None


def _named(value):
    value = unicodedata.normalize("NFC", value)
    return (len(value.encode()) <= 255 and value.isprintable() and "/" not in value and "\\" not in value
            and any(len(value) > len(suffix) and value.lower().endswith(suffix) for suffix in VIDEO))


def _numbered(season, number):
    return (int(season), int(number)) if 0 <= int(season) <= 99 and 1 <= int(number) <= 999 else None


def read(text):
    """The Hint in a link or a redirect address, or None when it names no torrent or more than one."""
    if (not isinstance(text, str) or not 0 < len(text) <= MAX_TEXT or not text.isascii()
            or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in text)):
        return None
    # An http(s) address with a host, or a redirect address relative to its host; it is only read.
    if text.startswith("//") or not (text.startswith("/") or re.match(r"(?i)https?://[^/?#]", text)):
        return None
    try:
        parts = urlsplit(text)
        values = [value for _, value in parse_qsl(parts.query, encoding="utf-8", errors="strict",
                                                  max_num_fields=32)]
        segments = [unquote(segment, errors="strict") for segment in parts.path.split("/")[1:]]
    except ValueError:  # includes escapes that are not UTF-8
        return None
    if "[" in parts.netloc or "]" in parts.netloc:
        return None  # no address literals: the clients' reader takes none either
    hashes = {segment.lower() for segment in segments if HASH.fullmatch(segment)}
    if len(hashes) != 1:
        return None
    names = {digest(value) for value in values + segments[-1:] if _named(value)}
    episodes = {_numbered(*match.groups()) for segment in segments if (match := SCOPE.fullmatch(segment))}
    at = [i for i, segment in enumerate(segments) if segment.lower() == "playback"]
    if len(at) == 1 and len(tail := segments[at[0] + 1:]) == 5 and HASH.fullmatch(tail[0]):
        # .../playback/<hash>/<service>/<file index>/<season>/<episode>, numbers or "n" for none
        if re.fullmatch(r"[0-9]{1,2}", tail[3]) and re.fullmatch(r"[0-9]{1,3}", tail[4]):
            episodes.add(_numbered(tail[3], tail[4]))
    episodes.discard(None)
    return Hint(hashes.pop(), names.pop() if len(names) == 1 else None,
                episodes.pop() if len(episodes) == 1 else None)


def ask(link, policy, resolve, send):
    """The address a playback link's host redirects to, from one request that follows nothing.

    Only an https link with a `playback` path segment is asked: that is the route on which a stream
    add-on answers with the address of the add-on that holds the torrent. The destination is parsed
    and vetted like any other, and the connection dials only the vetted addresses."""
    try:
        destination = security.parse(link, policy, addon=True)
    except security.DestinationError:
        raise Unresolved("link-unreadable") from None
    route = unquote(destination.target.split("?", 1)[0]).lower().split("/")
    if destination.scheme != "https" or "playback" not in route:
        raise Unresolved("link-unreadable")
    reply = send("GET", security.vet(destination, resolve), {})
    where = reply.location
    if reply.status not in REDIRECTS or not isinstance(where, str) or not 0 < len(where) <= MAX_TEXT:
        raise Unresolved("link-unreadable")
    return where
