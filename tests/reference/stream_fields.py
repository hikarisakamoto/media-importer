#!/usr/bin/env python3
"""Offline stream field viewer: the reference decoder for the shared stream-link vectors.

Reads ONE copied stream link from stdin, never from the command line, and reports which known
fields it carries: presence only, never values. It never opens a connection, resolves a name,
writes a file or prints the input or anything decoded from it.

Known shapes: a Stremio Web player link (`https://web.stremio.com/#/player/<base64 zlib JSON>`),
inline stream JSON, AIOStreams playback paths, Torrentio resolve and Comet playback paths, proxy
links, the local streaming server, magnet and stremio:// links. Anything else is `unknown`.
Only a valid torrent hash plus a file index (or a provider item id) gives `selection: hints`,
and even then the owner confirms the file. Everything else needs manual selection, and every
malformed, oversize or nested input is rejected without printing what was decoded.

    python3 -I stream_fields.py            # paste, then Ctrl-D
    python3 -I stream_fields.py --check ../vectors/stream_vectors.json
"""

import base64
import binascii
import json
import re
import sys
import zlib
from urllib.parse import parse_qsl, unquote, urlsplit

MAX_INPUT = 8192          # characters of the pasted line
MAX_DECODED = 16 * 1024   # bytes after base64 and zlib
MAX_DEPTH = 8
MAX_ITEMS = 256
HASH = re.compile(r"[0-9a-fA-F]{40}|[A-Za-z2-7]{32}")
B64 = re.compile(r"[A-Za-z0-9+/_-]+={0,2}")
PUBLIC_HOSTS = ("elfhosted.com", "strem.fun", "stremio.com")
FIELDS = ("hash", "index", "service_item", "filename", "size", "metadata_id", "credential")


class Reject(Exception):
    """Fail closed; the argument is a fixed code."""


def _b64(text: str) -> bytes:
    text = unquote(text)
    if not text or len(text) > MAX_INPUT or not B64.fullmatch(text):
        raise Reject("base64")
    text = text.replace("-", "+").replace("_", "/")
    try:
        return base64.b64decode(text + "=" * (-len(text) % 4), validate=True)
    except (binascii.Error, ValueError):
        raise Reject("base64") from None


def _inflate(data: bytes) -> bytes:
    inflater = zlib.decompressobj()
    try:
        out = inflater.decompress(data, MAX_DECODED + 1)
    except zlib.error:
        raise Reject("zlib") from None
    if len(out) > MAX_DECODED or inflater.unconsumed_tail:
        raise Reject("oversize")
    if not inflater.eof or inflater.unused_data:
        raise Reject("zlib")
    return out


def _json(data: bytes | str):
    if len(data) > MAX_DECODED:
        raise Reject("oversize")
    try:
        value = json.loads(data)
    except (ValueError, RecursionError):
        raise Reject("json") from None
    stack, items = [(value, 1)], 0
    while stack:
        node, depth = stack.pop()
        if depth > MAX_DEPTH:
            raise Reject("depth")
        children = node.values() if isinstance(node, dict) else node if isinstance(node, list) else ()
        for child in children:
            items += 1
            if items > MAX_ITEMS:
                raise Reject("oversize")
            stack.append((child, depth + 1))
    if not isinstance(value, dict):
        raise Reject("json")
    return value


def _flag(valid: bool | None) -> str:
    return "absent" if valid is None else "present" if valid else "invalid"


def _hash(value) -> str:
    return _flag(None if value is None else isinstance(value, str) and bool(HASH.fullmatch(value)))


def _int(value, low=0, high=100_000) -> str:
    if value is None:
        return "absent"
    if isinstance(value, str) and value.isdecimal():
        value = int(value)
    return _flag(type(value) is int and low <= value <= high)


def _text(value) -> str:
    return _flag(None if value is None else isinstance(value, str) and 0 < len(value) <= 255)


def _segment(value: str | None) -> str:
    return _flag(None if value is None else bool(value))


def _public(host: str) -> bool:
    return any(host == h or host.endswith("." + h) for h in PUBLIC_HOSTS)


def _report(shape, fields=None, inner=None, public=False):
    full = dict.fromkeys(FIELDS, "absent") | (fields or {})
    usable = (full["hash"] == "present" and full["index"] == "present") or full["service_item"] == "present"
    return {"shape": shape, "inner": inner, "public_instance": public, "fields": full,
            "selection": "hints" if usable else "manual", "error": None}


def _stream(obj: dict, depth: int) -> dict:
    """A Stremio stream object: report its fields and classify its URL (one level only)."""
    hints = obj.get("behaviorHints") if isinstance(obj.get("behaviorHints"), dict) else {}
    fields = {"hash": _hash(obj.get("infoHash")), "index": _int(obj.get("fileIdx")),
              "filename": _text(hints.get("filename")), "size": _int(hints.get("videoSize"), 1, 1 << 50)}
    url = obj.get("url")
    inner, public = None, False
    if url is not None:
        if not isinstance(url, str):
            raise Reject("json")
        nested = _url(url, depth + 1)
        inner, public = nested["shape"], nested["public_instance"]
        for key, value in nested["fields"].items():
            if fields.get(key, "absent") == "absent":
                fields[key] = value
    return {"fields": fields, "inner": inner, "public": public}


def _playback(parts: list[str], at: int) -> dict:
    """AIOStreams `/playback/<auth>[/<fallback>]/<fileInfo>/<metadataId>/<filename>`."""
    rest = parts[at + 1:]
    if len(rest) == 5:
        auth, _fallback, info, meta, name = rest
    elif len(rest) == 4:
        auth, info, meta, name = rest
    else:
        raise Reject("shape")
    fields = {"credential": _segment(auth), "metadata_id": _segment(meta), "filename": _segment(name)}
    try:
        decoded = _json(_b64(info))
    except Reject:
        decoded = None  # an opaque cache key: nothing to read offline
    if decoded is not None:
        fields |= {"hash": _hash(decoded.get("hash")),
                   "index": _int(decoded.get("index", decoded.get("fileIndex"))),
                   "service_item": _int(decoded.get("serviceItemId"), 0, 1 << 40)}
    return fields


def _url(text: str, depth: int = 0) -> dict:
    if depth > 1:
        raise Reject("nested")
    if text.startswith("{"):
        if depth:
            raise Reject("nested")
        found = _stream(_json(text), depth)
        return _report("inline-json", found["fields"], found["inner"], found["public"])
    try:
        url = urlsplit(text)
        host = (url.hostname or "").lower()
    except ValueError:
        raise Reject("url") from None
    scheme = url.scheme.lower()
    if scheme == "magnet":
        topics = [v for k, v in parse_qsl(url.query) if k == "xt" and v.lower().startswith("urn:btih:")]
        return _report("magnet", {"hash": _hash(topics[0][9:] if topics else None)})
    if scheme == "stremio":
        return _report("stremio-deeplink")
    if scheme not in ("http", "https"):
        raise Reject("scheme")
    parts = [unquote(p) for p in url.path.split("/")[1:]]
    public = _public(host)
    # Hosted opaque chunks are not fileInfo, even when one happens to parse as JSON.
    if (host == "aiostreams.elfhosted.com" and len(parts) >= 4
            and parts[0] == "playback" and parts[-2] == "elfmagic"):
        return _report("aiostreams-playback", {"credential": "present",
                                               "filename": _segment(parts[-1])}, public=True)

    if host == "web.stremio.com" and url.fragment.startswith("/player/"):
        if depth:
            raise Reject("nested")
        data = url.fragment[len("/player/"):].split("/")[0]
        found = _stream(_json(_inflate(_b64(data))), depth)  # a wrapper inside fails in _url: depth > 0
        return _report("stremio-player", found["fields"], found["inner"], found["public"])
    if scheme == "http" and host in ("127.0.0.1", "localhost") and url.port == 11470:
        return _report("local-streaming-server", {"hash": _hash(parts[0] if parts else None),
                                                  "index": _int(parts[1] if len(parts) > 1 else None)})
    if "resolve" in parts:  # Torrentio /resolve/<service>/<key>/<hash>/<entry>/<index>/<filename>
        rest = parts[parts.index("resolve") + 1:]
        if len(rest) != 6:
            raise Reject("shape")
        return _report("torrentio-resolve", {"credential": _segment(rest[1]), "hash": _hash(rest[2]),
                                             "index": _int(rest[4]), "filename": _segment(rest[5])}, public=public)
    if "playback" in parts:
        at = parts.index("playback")
        after = parts[at + 1:]
        if after and HASH.fullmatch(after[0]) and at >= 1:  # Comet /<config>/playback/<hash>/<svc>/<index>/...
            if len(after) != 5:
                raise Reject("shape")
            return _report("comet-playback", {"credential": _segment(parts[at - 1]), "hash": "present",
                                              "index": _int(after[2])}, public=public)
        return _report("aiostreams-playback", _playback(parts, at), public=public)
    if "proxy" in parts or any(k in ("d", "api_password") for k, _ in parse_qsl(url.query)):
        return _report("proxy", {"credential": _flag(any(k == "api_password" for k, _ in parse_qsl(url.query))
                                                     or None)}, public=public)
    return _report("unknown", public=public)


def inspect(raw: str) -> dict:
    """Classify one pasted value; never returns or raises anything that contains it."""
    try:
        text = raw.strip()
        if not text:
            raise Reject("empty")
        if len(text) > MAX_INPUT:
            raise Reject("too-long")
        if "\n" in text or "\r" in text:
            raise Reject("multiline")
        if not text.isprintable():
            raise Reject("characters")
        return _url(text)
    except Reject as reason:
        code = str(reason)
    except Exception:  # noqa: BLE001 - fail closed without a message that could hold data
        code = "internal"
    return {"shape": None, "inner": None, "public_instance": False, "fields": dict.fromkeys(FIELDS, "absent"),
            "selection": "reject", "error": code}


def check(path: str) -> int:
    """Run the vector corpus; print only ids and pass/fail, never inputs."""
    with open(path, encoding="utf-8") as stream:
        vectors = json.load(stream)["vectors"]
    failed = []
    for vector in vectors:
        result = inspect(vector["input"])
        expected = vector["expect"]
        rendered = json.dumps(result)
        ok = all(result.get(k) == v for k, v in expected.items() if k != "fields")
        ok = ok and all(result["fields"][k] == v for k, v in expected.get("fields", {}).items())
        ok = ok and not any(s in rendered for s in vector["forbidden"])
        if not ok:
            failed.append(vector["id"])
    print(json.dumps({"vectors": len(vectors), "failed": failed}))
    return 1 if failed else 0


def main(argv: list[str]) -> int:
    if argv[:1] == ["--check"] and len(argv) == 2:
        return check(argv[1])
    if argv:
        print("usage: stream_fields.py < pasted-link   (never pass the link as an argument)", file=sys.stderr)
        return 2
    data = sys.stdin.buffer.read(MAX_INPUT * 4 + 1)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = None
    result = inspect(text) if text is not None and len(data) <= MAX_INPUT * 4 else {
        **inspect(""), "error": "encoding" if text is None else "too-long"}
    print(json.dumps(result, sort_keys=True))
    return 0 if result["selection"] != "reject" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
