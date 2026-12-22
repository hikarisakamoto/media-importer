"""Provider credentials from the Compose secret `/run/secrets/providers`.

On the host the file is `providers.toml`; Compose mounts it as `/run/secrets/providers`, without
the extension. Only the given path is read. A missing mount is reported as `providers:missing`,
or as `providers:mount-name` when a stray `providers.toml` sits where the mount should be.

The file is read again on every `load()`. Nothing here caches a credential, so a rotated file
takes effect on the next load, and an invalid rotated file fails closed instead of falling back
to the old key. Compose binds the file's inode, so a rotation that replaces the file still needs
`docker compose up -d --force-recreate inbox`.

Secrets are wrapped in `Secret`, whose repr, str and format are redacted and which refuses to be
pickled, copied or JSON-encoded. Errors carry fixed codes that name keys, never values, and are
raised with no chained exception (TOMLDecodeError keeps the whole document in `.doc`).
"""

import os
import re
import stat
import tomllib
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

PROVIDERS = Path("/run/secrets/providers")
MAX_BYTES = 64 * 1024
KNOWN = frozenset({"torbox", "tmdb", "auth_profiles"})  # tmdb is no longer used; accepted and ignored
TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
HOST = re.compile(r"(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{0,61}[a-z0-9]")
FORBIDDEN_HEADERS = frozenset({"host", "content-length", "transfer-encoding", "connection", "upgrade",
                               "te", "trailer", "keep-alive", "proxy-connection", "cookie2"})
REDACTED = "[redacted]"


class ProviderError(ValueError):
    """A missing or invalid provider setting; the message is a fixed code, never a value."""


class Secret:
    """A credential value that does not print itself."""

    __slots__ = ("_value", "__weakref__")

    def __init__(self, value: str):
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret(***)"

    __str__ = __repr__

    def __format__(self, spec: str) -> str:
        return repr(self)

    def __reduce_ex__(self, protocol):
        raise TypeError("Secret cannot be serialised")

    def __copy__(self):
        raise TypeError("Secret cannot be copied")

    def __deepcopy__(self, memo):
        raise TypeError("Secret cannot be copied")


@dataclass(frozen=True, slots=True)
class TorBox:
    api_key: Secret

    def headers(self) -> dict[str, str]:
        """Headers for one TorBox API call; use them at once and do not store them."""
        return {"Authorization": f"Bearer {self.api_key.reveal()}"}


@dataclass(frozen=True, slots=True)
class AuthProfile:
    name: str
    host: str
    header: str
    value: Secret


@dataclass(frozen=True, slots=True)
class Providers:
    torbox: TorBox | None
    profiles: tuple[AuthProfile, ...]

    def require_torbox(self) -> TorBox:
        if self.torbox is None:
            raise ProviderError("torbox.api_key")
        return self.torbox

    def headers_for(self, host: str, profile: str) -> dict[str, str]:
        """The named profile's header, only if `host` is exactly the profile's host."""
        host = host.lower().removesuffix(".")
        for item in self.profiles:
            if item.name == profile:
                if item.host != host:
                    raise ProviderError("auth_profiles.host")
                return {item.header: item.value.reveal()}
        raise ProviderError("auth_profiles.name")

    def redact(self, text: str) -> str:
        """Remove every loaded secret, plain or percent-encoded, from a provider message."""
        values = [p.value.reveal() for p in self.profiles]
        if self.torbox is not None:
            values.append(self.torbox.api_key.reveal())
        for value in sorted(values, key=len, reverse=True):
            for form in {value, quote(value, safe=""), quote(value)}:
                text = text.replace(form, REDACTED)
        return text


def _secret(value, key: str) -> Secret:
    if (not isinstance(value, str) or not 16 <= len(value) <= 4096 or not value.isascii()
            or not value.isprintable() or any(c.isspace() for c in value)
            or value.startswith("<") or value.endswith(">")):  # unreplaced README placeholder
        raise ProviderError(key)
    return Secret(value)


def _profile(index: int, item) -> AuthProfile:
    key = f"auth_profiles[{index}]"
    if not isinstance(item, dict) or set(item) != {"name", "host", "header"}:
        raise ProviderError(key)
    name, host, line = item["name"], item["host"], item["header"]
    if not isinstance(name, str) or not TOKEN.fullmatch(name):
        raise ProviderError(f"{key}.name")
    if not isinstance(host, str) or not HOST.fullmatch(host):
        raise ProviderError(f"{key}.host")
    if not isinstance(line, str) or ":" not in line:
        raise ProviderError(f"{key}.header")
    header, _, value = line.partition(":")
    value = value.strip(" \t")
    if not TOKEN.fullmatch(header) or header.lower() in FORBIDDEN_HEADERS:
        raise ProviderError(f"{key}.header")
    if (not value or not value.isascii() or any(c in "\r\n\0" or (ord(c) < 32 and c != "\t") or ord(c) == 127
                                                for c in value) or "<" in value):
        raise ProviderError(f"{key}.header")
    return AuthProfile(name, host, header, Secret(value))


def parse(text: str) -> Providers:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        data = None
    if data is None:  # raised outside the handler: no chained error holding the document
        raise ProviderError("providers:syntax")
    if not set(data) <= KNOWN:
        raise ProviderError("providers:unknown-section")

    torbox = None
    if "torbox" in data:
        section = data["torbox"]
        if not isinstance(section, dict) or set(section) != {"api_key"}:
            raise ProviderError("torbox")
        torbox = TorBox(_secret(section["api_key"], "torbox.api_key"))

    items = data.get("auth_profiles", [])
    if not isinstance(items, list):
        raise ProviderError("auth_profiles")
    profiles = tuple(_profile(i, item) for i, item in enumerate(items))
    if len({p.name for p in profiles}) != len(profiles):
        raise ProviderError("auth_profiles.name")
    return Providers(torbox, profiles)


def load(path: Path = PROVIDERS) -> Providers:
    """Read and parse the mounted file now. Callers load per use and keep nothing."""
    path = Path(path)
    fd: int | None = -1
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        fd = None
    except OSError:
        pass
    if fd == -1:  # every raise sits outside an except block, so no error is chained
        raise ProviderError("providers:unreadable")
    if fd is None:
        stray = path.with_name(path.name + ".toml")
        raise ProviderError("providers:mount-name" if stray.exists() else "providers:missing")
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ProviderError("providers:unreadable")
        if info.st_mode & 0o027:  # group write or any access for others
            raise ProviderError("providers:permissions")
        if info.st_size > MAX_BYTES:
            raise ProviderError("providers:size")
        raw = os.read(fd, MAX_BYTES + 1)
    except OSError:
        raw = None
    finally:
        os.close(fd)
    if raw is None:
        raise ProviderError("providers:unreadable")
    if len(raw) > MAX_BYTES:
        raise ProviderError("providers:size")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = None
    if text is None:
        raise ProviderError("providers:encoding")
    return parse(text)
