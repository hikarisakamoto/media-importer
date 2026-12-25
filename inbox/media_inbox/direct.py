"""Single-worker direct file adapter. Probe metadata never crosses the public API."""

import http.client
import re
import ssl
import sys
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime

from . import security
from .aria2 import Transfer
from .db import Conflict
from .inputs import Resubmit, _direct


class Rejected(Exception):
    pass


class Retry(Exception):
    pass


class Held(Exception):
    pass


# An HTTP date in its one current form (RFC 9110, IMF-fixdate), as a Last-Modified field carries it.
HTTP_DATE = re.compile(r"(Mon|Tue|Wed|Thu|Fri|Sat|Sun), [0-9]{2} (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"
                       r" [0-9]{4} [0-9]{2}:[0-9]{2}:[0-9]{2} GMT")


@dataclass(frozen=True, repr=False)
class Probe:
    status: int
    headers: dict = field(default_factory=dict)

    @property
    def location(self):
        return self.headers.get("location")


def request(method, source, headers):
    conn = security.connection(source)
    try:
        conn.request(method, source.destination.target, headers=dict(headers))
        with conn.getresponse() as response:
            data, dates = {}, []
            for key, value in response.getheaders():
                key = key.lower()
                if key in {"location", "content-length", "content-range", "etag", "retry-after",
                           "content-encoding", "transfer-encoding", "content-type"}:
                    if key in data:
                        raise Rejected("invalid-response")
                    data[key] = value.strip()
                elif key == "last-modified":
                    dates.append(value.strip())
            if len(dates) == 1 and HTTP_DATE.fullmatch(dates[0]):
                # Optional, and never a reason to refuse a reply: sent twice or malformed, it is dropped.
                data["last-modified"] = dates[0]
            if method == "GET" and response.status == 206:
                if ("transfer-encoding" in data or data.get("content-length") != "1"
                        or len(response.read(1)) != 1):
                    raise Rejected("invalid-response")
            return Probe(response.status, data)
    finally:
        conn.close()


def retry_after(value, now):
    if re.fullmatch(r"[0-9]{1,10}", value):
        return int(value)
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo:
            return max(0, date.timestamp() - now)
    except (ValueError, TypeError, OverflowError, OSError):
        pass
    return 0


def check(reply, now):
    status = reply.status
    if status in {401, 403, 410}:
        raise Rejected("link-expired-resubmit")
    if status == 404:
        raise Rejected("object-missing")
    if status in {408, 429} or 500 <= status < 600:
        raise Retry(retry_after(reply.headers.get("retry-after", ""), now))
    if status not in {200, 206}:
        raise Rejected("invalid-response")
    h = reply.headers
    mime = h.get("content-type", "").split(";")[0].strip().lower()
    if ("transfer-encoding" in h or "content-encoding" in h or mime.startswith("text/")
            or mime in {"application/json", "application/vnd.apple.mpegurl", "application/dash+xml"}):
        raise Rejected("invalid-response")


class Direct:
    due = {"queued", "resolving", "waiting-space", "link-expired"}
    def __init__(self, inputs, driver, *, resolve=security.system_resolve, send=request):
        self.inputs, self.driver = inputs, driver
        self.queue = inputs.queue
        self.dns, self.send = resolve, send

    @staticmethod
    def matches(job):
        return job["provider"] == "direct"

    def inspect(self, jid, url, method):
        def guarded_dns(host, port):
            if self.driver.gate(jid, 0) is not True:
                raise Held
            return self.dns(host, port)

        def hop(source, headers):
            nonlocal reply
            try:
                _direct(source.destination.url, self.inputs.policy)
            except ValueError:
                raise Rejected("unsafe-source") from None
            if self.driver.gate(jid, 0) is not True:
                raise Held
            reply = self.send(method, source, headers)
            return reply

        reply = None
        headers = {"Range": "bytes=0-0"} if method == "GET" else {}
        source = security.follow(url, self.inputs.policy, hop, guarded_dns, headers)
        return source, reply

    def prepare(self, job):
        try:
            return self.inputs.recover(job["id"])
        except Resubmit:
            raise
        except ValueError:
            # A formerly allowed URL may violate a new transport policy.
            raise Rejected("unsafe-source") from None

    def resolve(self, job):
        url = self.prepare(job).reveal()
        return self.probe(job, url)

    def probe(self, job, url):
        jid = job["id"]
        _, head = self.inspect(jid, url, "HEAD")
        if head.status in {405, 501}:
            head = Probe(200)
        else:
            check(head, self.queue.clock())
            if head.status != 200 or "content-range" in head.headers:
                raise Rejected("invalid-response")
        source, get = self.inspect(jid, url, "GET")
        check(get, self.queue.clock())
        h = get.headers
        ranged = get.status == 206
        if ranged:
            match = re.fullmatch(r"bytes 0-0/([1-9][0-9]{0,18})", h.get("content-range", ""))
            if not match or h.get("content-length") != "1":
                raise Rejected("invalid-response")
            length = match[1]
        else:
            length = h.get("content-length", "")
            if "content-range" in h or not re.fullmatch(r"[1-9][0-9]{0,18}", length):
                raise Rejected("invalid-response")
        tag = h.get("etag")
        if (head.headers.get("content-length", length) != length
                or head.headers.get("etag", tag) != tag):
            raise Rejected("invalid-response")
        if not tag or not re.fullmatch(r'"[!#-~]{1,256}"', tag):
            tag = None
        # One well-formed date that HEAD and GET agree on, else none. It changes nothing for a direct
        # link, whose only validator is a strong ETag.
        modified = h.get("last-modified")
        if (not modified or not HTTP_DATE.fullmatch(modified)
                or head.headers.get("last-modified", modified) != modified):
            modified = None
        # Signed paths, attachment names and query strings can all contain secrets.
        suffix = re.search(r"\.(mkv|mp4|mov|avi|m4v|webm|ts|m2ts)$",
                           source.destination.target.partition("?")[0].lower())
        name = "media" + (suffix[0] if suffix else ".unknown")
        # A strong ETag is scoped to one resource. The driver persists only a digest.
        identity = f"{job['input_sha256']}:{source.destination.url}:{tag}" if tag else None
        return Transfer(source, name, int(length), identity, ranged, tag, modified=modified)

    def tick(self):
        """One pass over matching inputs. Reconcile unknown sends before any new work.

        A conflict that belongs to one job (an unsafe staging folder, a transfer still in the engine,
        metadata the engine would refuse) sends that job to review as `dispatch-refused` and the pass
        goes on with the next job. A gate that closed under the job holds the pass, as `Held` does.
        Engine, storage and database faults still end the pass.
        """
        self.driver.poll()
        for job in self.queue.pending():
            if (not self.matches(job) or job["control"] or job["dispatch_status"] == "unknown"
                    or job["state"] not in self.due):
                continue
            jid = job["id"]
            if not self._open(jid):
                return
            try:
                if not self._attempt(job):
                    return
            except Conflict:
                if not self._open(jid):
                    return
                if self.queue.review_dispatch(jid, "dispatch-refused"):
                    print(f"media-inbox: job {jid} needs review (dispatch-refused)",
                          file=sys.stderr, flush=True)

    def _open(self, jid):
        return self.driver.gate(jid, 0) is True and self.driver.storage.healthy()

    def _attempt(self, job):
        """Resolve and dispatch one job. False when a gate holds the rest of the pass."""
        jid = job["id"]
        if job["state"] != "resolving":
            self.queue.transition(jid, "resolving")
        try:
            transfer = self.resolve(job)
        except Held:
            return False
        except Retry as exc:
            self.queue.fail_attempt(jid, retry_after=exc.args[0])
        except Resubmit:
            self.queue.reject_source(jid, "link-expired-resubmit")
        except Rejected as exc:
            self.queue.reject_source(jid, exc.args[0])
        except security.DestinationError as exc:
            if str(exc) == "dns":
                self.queue.fail_attempt(jid)
            else:
                self.queue.reject_source(jid, "unsafe-source")
        except ssl.SSLCertVerificationError:
            self.queue.reject_source(jid, "unsafe-source")
        except (OSError, http.client.HTTPException):
            self.queue.fail_attempt(jid)
        else:
            if transfer is None:
                return True  # Provider deferred the job before issuing a link.
            if job["last_error_code"] == "recheck-source":
                # A successful probe after a failed full GET is not a free retry.
                self.queue.fail_attempt(jid)
            else:
                self.driver.dispatch(jid, transfer)
        return True
