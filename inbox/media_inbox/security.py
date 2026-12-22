"""Destination validation for every outbound hop.

Every URL the inbox fetches, and every redirect target, is parsed, checked against the
scheme and port policy, resolved, and accepted only if *all* A/AAAA answers are public.
The probe then connects to one of those vetted addresses (never re-resolving the name),
with TLS certificate and hostname checks against the original name. A validated probe
cannot pin aria2's DNS: hand the guarded engine only the final vetted URL, reject
late redirects in the engine, and require the host egress filter on both fetchers.

Errors carry a fixed reason code, never the URL, so they are safe to log and show.
Importing this module performs no I/O.
"""

import http.client
import ipaddress
import re
import socket
import ssl
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from urllib.parse import unquote, urljoin, urlsplit

type Address = ipaddress.IPv4Address | ipaddress.IPv6Address

REDIRECTS = frozenset({301, 302, 303, 307, 308})
# Headers that may follow a request to another origin; everything else (Authorization,
# Cookie and any other credential header) stays with the origin it was bound to.
PORTABLE_HEADERS = frozenset({"accept", "range", "user-agent"})
# Names that never resolve publicly; rejected before any DNS query.
SPECIAL_SUFFIXES = ("localhost", "localdomain", "local", "internal", "lan", "home", "arpa",
                    "onion", "test", "invalid")
# Public Stremio addon hosts and wrappers: their links carry the owner's credentials and
# their terms forbid automated use. Decode such links on the client instead.
ADDON_SUFFIXES = ("elfhosted.com", "stremio.com", "strem.fun")
ADDON_SEGMENTS = frozenset({"playback", "resolve"})
NAT64 = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))
LABEL = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")


class DestinationError(ValueError):
    """A rejected destination; the message is a fixed reason code."""


@dataclass(frozen=True, slots=True)
class Policy:
    allow_http: bool = False
    allowed_ports: frozenset[int] = frozenset({80, 443, 8443})
    max_redirects: int = 5


@dataclass(frozen=True, slots=True)
class Destination:
    scheme: str
    host: str
    port: int
    target: str  # path and query, as sent on the request line

    @property
    def origin(self) -> tuple[str, str, int]:
        return self.scheme, self.host, self.port

    @property
    def url(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        default = {"https": 443, "http": 80}[self.scheme]
        netloc = host if self.port == default else f"{host}:{self.port}"
        return f"{self.scheme}://{netloc}{self.target}"


@dataclass(frozen=True, slots=True)
class Vetted:
    destination: Destination
    addresses: tuple[Address, ...]


@dataclass(frozen=True, slots=True)
class Reply:
    status: int
    location: str | None = None


type Resolver = Callable[[str, int], Iterable[str]]
type Requester = Callable[[Vetted, Mapping[str, str]], Reply]


def check_address(address: Address) -> None:
    """Reject anything not plainly public. `is_global` alone accepts IPv4-mapped,
    NAT64, IPv4-compatible, multicast and site-local forms, so test those first."""
    if isinstance(address, ipaddress.IPv6Address) and (
        address.scope_id is not None
        or address.ipv4_mapped is not None
        or address.sixtofour is not None
        or address.teredo is not None
        or address.is_site_local
        or any(address in net for net in NAT64)
    ):
        raise DestinationError("address")
    if (
        address.is_multicast or address.is_reserved or address.is_private
        or address.is_loopback or address.is_link_local or address.is_unspecified
        or not address.is_global
    ):
        raise DestinationError("address")


def _check_host(host: str) -> Address | None:
    """Return the address for a canonical IP literal, None for a valid DNS name."""
    if ":" in host:
        try:
            address = ipaddress.IPv6Address(host)
        except ValueError:
            raise DestinationError("host") from None
        if address.scope_id is not None:
            raise DestinationError("host")
        return address
    try:
        return ipaddress.IPv4Address(host)  # strict: rejects 127.1, 0x7f.0.0.1, 0177.0.0.1
    except ValueError:
        pass
    labels = host.split(".")
    if len(host) > 253 or not all(LABEL.fullmatch(label) for label in labels):
        raise DestinationError("host")
    # A last label starting with a digit is an alternate IPv4 form (2130706433,
    # 0x7f000001, 10.1); no public top-level domain starts with one.
    if labels[-1][0].isdigit():
        raise DestinationError("host")
    if any(host == s or host.endswith("." + s) for s in SPECIAL_SUFFIXES):
        raise DestinationError("host")
    return None


def parse(url: str, policy: Policy) -> Destination:
    """Check the scheme, credentials, host form and port, and reject addon wrappers."""
    if not url.isascii() or any(c.isspace() or c == "\\" or ord(c) < 32 or ord(c) == 127 for c in url):
        raise DestinationError("characters")
    try:
        parts = urlsplit(url)
    except ValueError:
        raise DestinationError("host") from None
    try:
        port = parts.port
    except ValueError:
        raise DestinationError("port") from None
    scheme = parts.scheme.lower()
    if scheme != "https" and not (scheme == "http" and policy.allow_http):
        raise DestinationError("scheme")
    if "@" in parts.netloc:
        raise DestinationError("credentials")
    if parts.netloc.endswith(":"):
        raise DestinationError("port")
    host = (parts.hostname or "").removesuffix(".")
    if not host or ("[" in parts.netloc) != (":" in host):  # brackets only around IPv6
        raise DestinationError("host")
    _check_host(host)
    port = port if port is not None else {"https": 443, "http": 80}[scheme]
    if port not in policy.allowed_ports:
        raise DestinationError("port")
    if any(host == s or host.endswith("." + s) for s in ADDON_SUFFIXES):
        raise DestinationError("addon")
    # Inspect decoded route separators and labels without rewriting signed URLs.
    route = unquote(parts.path).lower().replace("\\", "/")
    if ADDON_SEGMENTS.intersection(route.split("/")):
        raise DestinationError("addon")
    target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    return Destination(scheme, host, port, target)


def system_resolve(host: str, port: int) -> list[str]:
    """All A and AAAA answers for a name, from the system resolver."""
    return [info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]


def vet(destination: Destination, resolve: Resolver = system_resolve) -> Vetted:
    """Resolve once and accept only if every answer is public (mixed answers fail)."""
    literal = _check_host(destination.host)
    if literal is not None:
        answers: list[Address] = [literal]
    else:
        try:
            answers = [ipaddress.ip_address(a) for a in resolve(destination.host, destination.port)]
        except (OSError, ValueError):
            raise DestinationError("dns") from None
    if not answers:
        raise DestinationError("dns")
    for address in answers:
        check_address(address)
    return Vetted(destination, tuple(dict.fromkeys(answers)))


def next_hop(current: Destination, location: str | None, policy: Policy) -> Destination:
    """A redirect target is a new destination: same checks, and never HTTPS to HTTP."""
    if not location or not location.strip() or not location.isascii() or any(
        ord(c) < 32 or ord(c) == 127 for c in location
    ):
        raise DestinationError("redirect")
    try:
        joined = urljoin(current.url, location.strip())
    except ValueError:
        raise DestinationError("redirect") from None
    target = parse(joined, policy)
    if current.scheme == "https" and target.scheme != "https":
        raise DestinationError("downgrade")
    return target


def follow(
    url: str,
    policy: Policy,
    request: Requester,
    resolve: Resolver = system_resolve,
    headers: Mapping[str, str] | None = None,
) -> Vetted:
    """Probe `url`, vetting each hop before `request` is called for it.

    `headers` are bound to the first origin; after the chain leaves it only
    PORTABLE_HEADERS travel, and the others are not restored if it comes back.
    Returns the final vetted destination, whose URL is what aria2 should receive.
    """
    destination = parse(url, policy)
    bound = destination.origin
    sent = dict(headers or {})
    for hop in range(policy.max_redirects + 1):
        if destination.origin != bound:
            sent = {k: v for k, v in sent.items() if k.lower() in PORTABLE_HEADERS}
        vetted = vet(destination, resolve)
        reply = request(vetted, sent)
        if reply.status not in REDIRECTS:
            return vetted
        if hop == policy.max_redirects:
            break
        destination = next_hop(destination, reply.location, policy)
    raise DestinationError("redirects")


def tls_context() -> ssl.SSLContext:
    context = ssl.create_default_context()  # CERT_REQUIRED and check_hostname
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def _pinned_connect(addresses: tuple[Address, ...]) -> Callable[..., socket.socket]:
    def connect(name_and_port, timeout, source_address=None):
        error = OSError("no address")
        for address in addresses:
            try:
                return socket.create_connection((str(address), name_and_port[1]), timeout, source_address)
            except OSError as caught:
                error = caught
        raise error
    return connect


def connection(vetted: Vetted, timeout: float = 15.0) -> http.client.HTTPConnection:
    """An HTTP(S) connection that dials only the vetted addresses. The name is still used
    for the Host header, SNI and certificate hostname check, so DNS is never asked again."""
    d = vetted.destination
    if d.scheme == "https":
        conn: http.client.HTTPConnection = http.client.HTTPSConnection(
            d.host, d.port, timeout=timeout, context=tls_context())
    else:
        conn = http.client.HTTPConnection(d.host, d.port, timeout=timeout)
    conn._create_connection = _pinned_connect(vetted.addresses)
    return conn


def head_request(vetted: Vetted, headers: Mapping[str, str]) -> Reply:
    """Default Requester: a HEAD probe over a pinned connection, no automatic redirects."""
    conn = connection(vetted)
    try:
        conn.request("HEAD", vetted.destination.target, headers=dict(headers))
        response = conn.getresponse()
        return Reply(response.status, response.getheader("Location"))
    finally:
        conn.close()
