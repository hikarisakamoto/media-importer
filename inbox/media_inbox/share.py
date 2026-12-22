"""Untrusted preview of a Web Share Target POST (`manifest.webmanifest` beside this file).

Android posts the fields `url`, `text` and `title` to `/share` as a cross-site navigation, with no
trusted Origin. `preview()` only reads that body and returns the one ordinary HTTPS URL it holds, in
the canonical form `inputs._direct` gives. It opens no connection, resolves no name, stores nothing
and creates no job: the page shows the result and the person confirms it with a fresh authenticated
same-origin `POST /api/v1/jobs`. Anything that is not exactly one such URL is a ValueError whose
text is a short code, never the input. Stream links belong on the local paste field only.
"""

import re
from urllib.parse import parse_qsl

from .inputs import _direct

MAX_BYTES = 8192
FIELDS = frozenset({"url", "text", "title"})
# A whitespace-separated word that claims to be a link: any scheme with "//", or a scheme that
# never names an ordinary file. Each one must pass `_direct`, so only https survives.
LINK = re.compile(r"(?:[a-z][a-z0-9+.-]*://|(?:magnet|stremio|torbox|intent|data|javascript):)", re.I)
# For the iOS Shortcut ("Match Text", ICU syntax, case-insensitive), which sends to the API itself
# and has no preview step. The Shortcut first requires the input to begin with https://; then a
# match of this pattern means "do not send, open the paste page". It is a convenience in front of
# the server's own checks, which stay the control.
SHORTCUT_REFUSE = (r"[\s#@\\]|^[^?]*%(?!20)|^https://([^/]*\.)?(torbox\.app|stremio\.com|strem\.fun|elfhosted\.com)\.?(:|/|$)"
                   r"|/(stream|streams|stremio|play|playback|resolve|requestdl)(/|\?|$)|\.(m3u8|mpd)(\?|$)")
ORIGIN = re.compile(r"https://[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?(:[0-9]{1,5})?")


def preview(raw: bytes, content_type: str, policy) -> str:
    """Return the single ordinary HTTPS URL in an Android share body, or raise ValueError."""
    kind, _, parameter = content_type.partition(";")
    if (kind.strip().lower() != "application/x-www-form-urlencoded"
            or parameter.replace(" ", "").lower() not in ("", "charset=utf-8")):
        raise ValueError("content-type")
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_BYTES:
        raise ValueError("size")
    try:
        pairs = parse_qsl(raw.decode("ascii"), keep_blank_values=True, strict_parsing=True,
                          encoding="utf-8", errors="strict", max_num_fields=len(FIELDS))
    except ValueError:  # includes bytes outside ASCII and escapes that are not UTF-8
        raise ValueError("form") from None
    fields = dict(pairs)
    if len(fields) != len(pairs) or not fields.keys() <= FIELDS:
        raise ValueError("field")
    found = set()
    for name, value in fields.items():
        if any(ord(c) == 127 or (ord(c) < 32 and c not in "\t\n\r") for c in value):
            raise ValueError("characters")
        words = value.split()
        links = [word for word in words if LINK.match(word)]
        # A link glued to other text ("(https://…)", "see:https://…") or a `url` field that holds
        # more than the link would need a guess about where the link ends.
        if any("://" in word for word in words if word not in links) or (name == "url" and len(words) > len(links)):
            raise ValueError("ambiguous")
        for link in links:
            if not link.lower().startswith("https://"):
                raise ValueError("unsupported")
            if link.count("://") != 1 or link[-1] in ".,;:!?)]}>\"'":
                raise ValueError("ambiguous")
            try:
                found.add(_direct(link, policy))
            except ValueError:
                raise ValueError("unsupported") from None
    if len(found) != 1:
        raise ValueError("ambiguous" if found else "no-url")
    return found.pop()


def bookmarklet(origin: str) -> str:
    """A link for the bookmarks bar that opens the blank paste page: no token, no page URL, no query."""
    if not ORIGIN.fullmatch(origin):
        raise ValueError("origin")
    return f"javascript:void(window.open('{origin}/','_blank','noopener'))"
