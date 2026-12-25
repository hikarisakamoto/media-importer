"""Configuration boundary for the inbox. Errors identify keys, never values."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from ipaddress import IPv4Address
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from . import backup, rpc

# The HTTP listener's port inside the container. Fixed: Compose maps or proxies to it, and the
# egress check uses it as its positive control.
LISTEN_PORT = 8080


class ConfigError(ValueError):
    """A missing or invalid field, safe to report at startup."""


def positive(key: str, value: str, maximum: int = 2**31 - 1) -> int:
    if not (value.isascii() and value.isdecimal() and len(value) <= 10):
        raise ConfigError(key)
    number = int(value)
    if not 1 <= number <= maximum:
        raise ConfigError(key)
    return number


def address(env: Mapping[str, str], key: str) -> str:
    """One IPv4 address literal: no name, no prefix length, not 0.0.0.0 and not multicast."""
    try:
        value = IPv4Address(env.get(key, ""))
    except ValueError:
        raise ConfigError(key) from None
    if value.is_unspecified or value.is_multicast:
        raise ConfigError(key)
    return str(value)


def flag(env: Mapping[str, str], key: str) -> bool:
    value = env.get(key, "false").lower()
    if value not in ("true", "false"):
        raise ConfigError(key)
    return value == "true"


@dataclass(frozen=True, slots=True)
class Settings:
    """The inbox's settings. Keys it does not read, including retired ones, are ignored."""

    library_id: UUID
    public_origin: str
    min_free_gib: int
    downloads_max_gib: int
    library_soft_gib: int
    max_job_gib: int
    max_queue: int
    submissions_per_hour: int
    allow_http: bool
    allowed_ports: frozenset[int]
    import_auto_accept: bool
    device_approval: str = "off"
    torbox_lifetime: int = 0
    torbox_auth: str = "disabled"
    torbox_splits: int = 1
    relay_bind: str | None = None
    relay_peer: str | None = None
    rpc_host: str = rpc.HOST
    rpc_port: int = rpc.PORT
    backup_at: tuple[int, int] = backup.SLOT
    backup_grace: int = backup.GRACE

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Settings:
        try:
            library_id = UUID(env.get("LIBRARY_ID", ""))
        except ValueError:
            raise ConfigError("LIBRARY_ID") from None

        origin = env.get("PUBLIC_ORIGIN", "")
        try:
            url = urlsplit(origin)
            valid = (
                url.scheme == "https" and url.hostname and url.username is None
                and url.port != 0 and not url.netloc.endswith(":")
                and origin == f"https://{url.netloc}"
                and not any(c.isspace() or c == "\\" for c in origin)
            )
        except ValueError:
            valid = False
        if not valid:
            raise ConfigError("PUBLIC_ORIGIN")

        budget = positive("MEDIA_DOWNLOADS_MAX_GIB", env.get("MEDIA_DOWNLOADS_MAX_GIB", "150"))
        auth = env.get("TORBOX_AUTH", "disabled")
        if auth not in {"disabled", "query"}:
            raise ConfigError("TORBOX_AUTH")
        lifetime = (positive("TORBOX_LIFETIME_SECONDS", env.get("TORBOX_LIFETIME_SECONDS", ""), 86400)
                    if auth != "disabled" else 0)
        # The provider's relay listens on RELAY_BIND and serves only RELAY_PEER, the engine.
        relay = ((address(env, "RELAY_BIND"), address(env, "RELAY_PEER"))
                 if auth != "disabled" else (None, None))
        approval = env.get("DEVICE_APPROVAL", "off")
        if approval not in {"off", "cookie", "header"}:
            raise ConfigError("DEVICE_APPROVAL")
        rpc_host = env.get("ARIA2_RPC_HOST", rpc.HOST)
        if not rpc.NAME.fullmatch(rpc_host):
            raise ConfigError("ARIA2_RPC_HOST")
        at = re.fullmatch(r"([01][0-9]|2[0-3]):([0-5][0-9])",
                          env.get("BACKUP_SLOT_UTC", "{:02}:{:02}".format(*backup.SLOT)))
        if not at:
            raise ConfigError("BACKUP_SLOT_UTC")
        return cls(
            library_id=library_id,
            public_origin=origin,
            min_free_gib=positive("MEDIA_MIN_FREE_GIB", env.get("MEDIA_MIN_FREE_GIB", "200")),
            downloads_max_gib=budget,
            library_soft_gib=positive("MEDIA_LIBRARY_SOFT_GIB", env.get("MEDIA_LIBRARY_SOFT_GIB", "350")),
            max_job_gib=positive("MAX_JOB_GIB", env.get("MAX_JOB_GIB", "120"), budget),
            max_queue=positive("MAX_QUEUE", env.get("MAX_QUEUE", "100")),
            submissions_per_hour=positive("SUBMISSIONS_PER_HOUR", env.get("SUBMISSIONS_PER_HOUR", "60")),
            allow_http=flag(env, "ALLOW_HTTP"),
            allowed_ports=frozenset(
                positive("ALLOWED_PORTS", port.strip(), 65535)
                for port in env.get("ALLOWED_PORTS", "80,443,8443").split(",")
            ),
            import_auto_accept=flag(env, "IMPORT_AUTO_ACCEPT"),
            device_approval=approval,
            torbox_lifetime=lifetime, torbox_auth=auth,
            torbox_splits=positive("TORBOX_SPLITS", env.get("TORBOX_SPLITS", "1"), 4),
            relay_bind=relay[0], relay_peer=relay[1],
            rpc_host=rpc_host,
            rpc_port=positive("ARIA2_RPC_PORT", env.get("ARIA2_RPC_PORT", str(rpc.PORT)), 65535),
            backup_at=(int(at[1]), int(at[2])),
            backup_grace=positive("BACKUP_GRACE_SECONDS", env.get("BACKUP_GRACE_SECONDS", str(backup.GRACE)), 86400),
        )


def check_mounts(root: Path) -> None:
    for name in ("aria2_rpc_secret", "providers", "inbox_secret_key", "inbox_link_key"):
        path = root / name
        try:
            if not path.is_file():
                raise ConfigError(name)
            with path.open("rb") as stream:
                if not stream.read(1):
                    raise ConfigError(name)
        except OSError:
            raise ConfigError(name) from None
