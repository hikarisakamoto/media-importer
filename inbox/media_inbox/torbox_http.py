"""TorBox transport: three fixed reads and one fixed write. No ambient proxies, redirects or
persistent sessions.

The write adds a torrent to the account by its info hash, and only when the provider already holds
it (`add_only_if_cached`). The form has those two fields with exactly those shapes; nothing else
can be posted."""

import http.client
import re
import ssl
from urllib.parse import parse_qsl, urlencode

from . import security
from .direct import Held, Rejected

API = security.parse("https://api.torbox.app/", security.Policy())
MAX_BODY = 1 << 20
CREATE = "/v1/api/torrents/createtorrent"
BOUNDARY = "media-inbox-form-boundary"  # cannot occur in a form of hex digits, "magnet:?xt=urn:btih:" and "true"


def _bearer(headers):
    return (set(headers) == {"Authorization"} and isinstance(headers["Authorization"], str)
            and re.fullmatch(r"Bearer [!-~]{1,2048}", headers["Authorization"]))


def _permitted(target, headers, form=None):
    if not isinstance(target, str) or len(target) > 4096 or not isinstance(headers, dict):
        return False
    if form is not None or target.partition("?")[0] == CREATE:
        return (target == CREATE and isinstance(form, dict) and set(form) == {"magnet", "add_only_if_cached"}
                and isinstance(form["magnet"], str)
                and re.fullmatch(r"magnet:\?xt=urn:btih:[0-9a-f]{40}", form["magnet"])
                and form["add_only_if_cached"] == "true" and _bearer(headers))
    path, _, query = target.partition("?")
    # The account's newest items, or one item by its number: each route takes one fixed query.
    listing = {"/v1/api/torrents/mylist": r"limit=50", "/v1/api/torrents/myitem": r"id=[0-9]{1,19}"}
    if path in listing:
        return re.fullmatch(listing[path], query) and _bearer(headers)
    if path != "/v1/api/torrents/requestdl" or headers:
        return False
    try:
        fields = parse_qsl(query, strict_parsing=True, errors="strict", max_num_fields=3)
    except ValueError:
        return False
    params = dict(fields)
    return (set(params) == {"torrent_id", "file_id", "token"} and urlencode(fields) == query
            and re.fullmatch(r"[!-~]{1,2048}", params["token"])
            and all(re.fullmatch(r"[0-9]{1,19}", params[k]) for k in ("torrent_id", "file_id")))


def _multipart(form):
    parts = "".join(f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
                    for name, value in form.items())
    return (parts + f"--{BOUNDARY}--\r\n").encode("ascii")


class Transport:
    def __init__(self, gate):
        self.gate = gate

    def __call__(self, target, headers, form=None):
        if not _permitted(target, headers, form):
            raise Rejected("unsafe-source")
        if self.gate() is not True:
            raise Held
        vetted = security.vet(API, security.system_resolve)
        if self.gate() is not True:
            raise Held
        conn = security.connection(vetted)
        try:
            if form is None:
                conn.request("GET", target, headers=headers)
            else:
                conn.request("POST", target, body=_multipart(form), headers={
                    **headers, "Content-Type": f"multipart/form-data; boundary={BOUNDARY}"})
            with conn.getresponse() as r:
                lengths = r.headers.get_all("Content-Length", [])
                codings = r.headers.get_all("Transfer-Encoding", [])
                delays = r.headers.get_all("Retry-After", [])
                if (300 <= r.status < 400 or "Content-Encoding" in r.headers
                        or len(delays) > 1 or len(lengths) > 1
                        or (codings and (lengths or codings != ["chunked"]))
                        or (lengths and (not re.fullmatch(r"[0-9]{1,10}", lengths[0])
                                         or int(lengths[0]) > MAX_BODY))):
                    raise Rejected("invalid-response")
                body = r.read(MAX_BODY + 1)
                if len(body) > MAX_BODY or lengths and len(body) != int(lengths[0]):
                    raise Rejected("invalid-response")
                return r.status, delays[0] if delays else None, body
        except ssl.SSLCertVerificationError:
            raise Rejected("unsafe-source") from None
        except (OSError, http.client.HTTPException):
            raise OSError("provider unavailable") from None
        finally:
            conn.close()
