"""The inbox's one HTTP listener: `JobHandler` behind peer checks and fixed bounds.

    with Listener(("0.0.0.0", 8080), jobs, gateway="10.90.0.2", setup=False) as server:
        server.serve_forever()          # `server.shutdown()` from another thread ends it

Who may connect is decided from the peer address alone, before anything is read:

- the gateway, one exact IPv4 address, is the only trusted peer and reaches every route. With
  `setup=True` it is also the only peer that may create the first account; otherwise nobody may.
- 127.0.0.1, the container's own health check, gets `GET /livez` and `GET /healthz` and a fixed
  403 for any other request line. It is never a trusted peer.
- every other address is closed at accept: no byte read, no handler made, no reply.

A gateway of 127.0.0.1 is for fixtures: that address then has the gateway's rights.

Bounds, as class attributes (seconds or counts):

- `idle`: the longest wait for one read or for one write to finish;
- `budget`: the longest all reads of one request may take together, so a slow drip ends too;
- `workers`: requests from the gateway served at once. One more gets a fixed 503 `busy`, sent
  without reading the request. `probes` is the same for 127.0.0.1, kept apart so that a busy
  gateway cannot make the health check fail;
- `drain`: how long closing waits for requests in flight. Closing ends their reads at once and
  lets a reply that is being written finish; what is still running after `drain` is left to
  die with the process.

A request is run only if its header block arrived whole: one that ends early, because the client
or closing cut it, and one in the headerless HTTP/0.9 form are closed without a reply.

A request that fails unexpectedly prints one line with the exception's type and nothing else: a
traceback could show a URL or a credential. The client then sees the connection close.
"""

import io
import socket
import socketserver
import sys
import threading
import time
from http.server import HTTPServer
from ipaddress import AddressValueError, IPv4Address

from .server import JobHandler

LOOPBACK = "127.0.0.1"
PROBES = frozenset({"/livez", "/healthz"})
BUSY = (b"HTTP/1.0 503 Service Unavailable\r\nContent-Type: application/json; charset=utf-8\r\n"
        b"Content-Length: 16\r\nCache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\n"
        b"Retry-After: 1\r\nConnection: close\r\n\r\n" b'{"error":"busy"}')


class _Reader(io.RawIOBase):
    """Socket reads with one deadline for all of them, besides the wait for each."""

    def __init__(self, connection, idle, budget):
        self.connection, self.idle, self.end = connection, idle, time.monotonic() + budget
        self.ended = False  # the peer's end of stream was read

    def readable(self):
        return True

    def readinto(self, buffer):
        left = self.end - time.monotonic()
        if left <= 0:
            raise TimeoutError("request read budget spent")
        self.connection.settimeout(min(self.idle, left))
        try:
            count = self.connection.recv_into(buffer)
            self.ended = not count
            return count
        finally:
            self.connection.settimeout(self.idle)  # a reply still gets the whole write timeout


class _Handler(JobHandler):
    def setup(self):
        self.timeout = self.server.idle
        super().setup()
        self.rfile.close()
        self.rfile = io.BufferedReader(_Reader(self.connection, self.server.idle, self.server.budget))

    def parse_request(self):
        if not super().parse_request():
            return False
        # Headers are read to a blank line or to the end of the stream, and only the first is a whole request.
        if self.request_version == "HTTP/0.9" or self.rfile.raw.ended:
            return False
        if self.client_address[0] != self.server.gateway and not (self.command == "GET" and self.path in PROBES):
            self._reply(403, {"error": "forbidden"})
            return False
        return True


class Listener(HTTPServer):
    request_queue_size = 16
    idle, budget, workers, probes, drain = 10, 30, 8, 2, 5

    def __init__(self, address, jobs, *, gateway, setup=False):
        try:
            usable = isinstance(gateway, str) and not (IPv4Address(gateway).is_unspecified
                                                       or IPv4Address(gateway).is_multicast)
        except AddressValueError:
            usable = False
        if not usable:
            raise ValueError("gateway must be one IPv4 address")
        if not isinstance(setup, bool):
            raise TypeError("setup must be True or False")
        self.jobs, self.gateway = jobs, gateway
        self.trusted_peers = frozenset({gateway})
        self.setup_peers = self.trusted_peers if setup else frozenset()
        self._slots = {False: threading.BoundedSemaphore(self.workers),
                       True: threading.BoundedSemaphore(self.probes)}
        self._open, self._guard = {}, threading.Lock()  # handler thread -> its connection
        super().__init__(address, _Handler)

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)  # HTTPServer's own asks the resolver for a host name
        self.server_name, self.server_port = self.server_address[:2]

    def verify_request(self, request, client_address):
        return client_address[0] in (self.gateway, LOOPBACK)

    def process_request(self, request, client_address):
        slots = self._slots[client_address[0] != self.gateway]
        if not slots.acquire(blocking=False):
            try:
                request.settimeout(0)
                try:
                    request.recv(65536)  # what has arrived: closing over unread bytes can reset the reply away
                except BlockingIOError:
                    pass
                request.send(BUSY)
            except OSError:
                pass
            self.shutdown_request(request)
            return
        thread = threading.Thread(target=self._serve, args=(slots, request, client_address),
                                  name="inbox-http", daemon=True)
        try:
            with self._guard:  # held over the start, so the thread cannot leave before it is listed
                thread.start()
                self._open[thread] = request
        except BaseException:
            slots.release()
            raise

    def _serve(self, slots, request, client_address):
        try:
            self.finish_request(request, client_address)
        except Exception:
            self.handle_error(request, client_address)
        finally:
            # The slot goes back before the close: a client that has its reply may already be asking again.
            slots.release()
            self.shutdown_request(request)
            with self._guard:
                self._open.pop(threading.current_thread(), None)

    def handle_error(self, request, client_address):
        kind = sys.exc_info()[0]
        if kind is None or not issubclass(kind, (ConnectionError, TimeoutError)):  # a client that left is no news
            print(f"media-inbox: request failed ({kind.__name__ if kind else 'unknown'})", file=sys.stderr, flush=True)

    def server_close(self):
        super().server_close()
        with self._guard:
            running = list(self._open.items())
        for _, connection in running:
            try:
                connection.shutdown(socket.SHUT_RD)
            except OSError:
                pass
        deadline = time.monotonic() + self.drain
        for thread, _ in running:
            thread.join(max(0, deadline - time.monotonic()))
