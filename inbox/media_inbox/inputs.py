"""Stored input boundary. Only direct file submissions use the link key."""

import hashlib
import hmac
import json
import os
import re
from pathlib import Path
from urllib.parse import unquote

from .providers import Secret
from .security import Policy, parse


class Resubmit(ValueError):
    """Keep the partial and await a verified source."""


def torbox_source(item, file):
    """The canonical text of a provider torrent item and file, hashed into `input_sha256`."""
    return f"torbox:{item}:{file}"


def torbox_ref(text):
    """Only explicit numeric references. Never accept a credential-bearing permalink."""
    match = re.fullmatch(
        r"(?:torbox:(?:torrent/)?|https://(?:www\.)?torbox\.app/dashboard/torrents/)"
        r"([0-9]{1,19})(?:/([0-9]{1,19}))?/?", text)
    if match:
        return {"type": "torbox", "item": int(match[1]),
                **({"file": int(match[2])} if match[2] else {})}


def _cipher(path):
    # A TorBox-only workstation probe uses numeric references, never the direct-link key.
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    try:
        key = path.read_bytes().removesuffix(b"\n")
        if re.fullmatch(rb"[0-9a-fA-F]{64}", key):
            return AESGCM(bytes.fromhex(key.decode("ascii")))
    except OSError:
        pass
    raise Resubmit("link-key-unavailable")


def _aad(job_id, digest):
    return f"inbox-link:v1:{job_id}:{digest}".encode()


def _direct(url, policy):
    dest = parse(url, policy)
    route = unquote(dest.target.split("?", 1)[0]).lower().replace("\\", "/")
    if ({"stream", "streams", "stremio", "play", "requestdl"} & set(route.split("/"))
            or dest.host == "torbox.app" or dest.host.endswith(".torbox.app")
            or route.endswith((".m3u8", ".mpd")) or "#" in url):
        raise ValueError("unsupported-source")
    return dest.url


class Inputs:
    def __init__(self, queue, key=Path("/run/secrets/inbox_link_key"), policy=Policy()):
        self.queue = queue
        self.key = key
        self.policy = policy

    def direct(self, url, *, submitter, admission=None):
        canonical = _direct(url, self.policy)
        cipher = _cipher(self.key)

        def seal(job_id, digest):
            nonce = os.urandom(12)
            return nonce + cipher.encrypt(nonce, canonical.encode(), _aad(job_id, digest))

        return self.queue.submit(canonical, submitter=submitter, provider="direct", seal=seal,
                                 admission=admission)

    def check(self, url):
        """What `direct` checks of a link from its text alone. Nothing is resolved or stored."""
        _direct(url, self.policy)

    def seal(self, text, context):
        """Text encrypted under the link key and bound to `context`, for a held item."""
        nonce = os.urandom(12)
        return nonce + _cipher(self.key).encrypt(nonce, text.encode(), context.encode())

    def unseal(self, blob, context):
        from cryptography.exceptions import InvalidTag

        try:
            return _cipher(self.key).decrypt(blob[:12], blob[12:], context.encode()).decode()
        except InvalidTag:
            raise ValueError("invalid-input") from None

    def torbox(self, item, file, *, submitter, admission=None):
        ref = {"item": item}
        if file is not None:
            ref["file"] = file
        if any(type(n) is not int or not 0 <= n < 2**63 for n in ref.values()):
            raise ValueError("invalid-selection")
        return self.queue.submit(torbox_source(item, file), submitter=submitter, admission=admission,
                                 provider="torbox", public_ref=ref)

    def recover(self, job_id, *, supplied=None):
        """Return IDs for fresh resolution or a secret for re-vetting, never dispatch here."""
        with self.queue._connection() as db:
            row = db.execute("""
                SELECT j.*, s.ciphertext FROM jobs j LEFT JOIN secrets s ON s.handle=j.secret_ref
                WHERE j.id=?
            """, (job_id,)).fetchone()
        if row is None or row["state"] in {"cancelled", "imported"}:
            raise Resubmit("inactive-source")
        if row["provider"] == "torbox":
            return json.loads(row["resource_ref"])
        digest = row["input_sha256"]
        if supplied is not None:
            canonical = _direct(supplied, self.policy)
            if hmac.compare_digest(hashlib.sha256(canonical.encode()).hexdigest(), digest):
                return Secret(canonical)
        elif row["provider"] == "direct" and isinstance(blob := row["ciphertext"], bytes) and len(blob) >= 28:
            from cryptography.exceptions import InvalidTag

            try:
                data = _cipher(self.key).decrypt(blob[:12], blob[12:], _aad(job_id, digest))
                return Secret(_direct(data.decode("ascii"), self.policy))
            except InvalidTag:
                pass
        raise Resubmit("verified-resubmission-required")
