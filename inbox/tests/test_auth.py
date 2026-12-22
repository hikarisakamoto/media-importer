import secrets
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from media_inbox.auth import Auth, Denied, LIFETIME, Request
from media_inbox.db import Queue


ORIGIN = "https://inbox.invalid"
SETUP = Request(ORIGIN, restricted_setup=True)


class AuthTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.now = 100
        self.queue = Queue(Path(temp.name) / "db", clock=lambda: self.now)
        self.auth = Auth(self.queue, ORIGIN, secrets.token_bytes(32))
        self.password = secrets.token_urlsafe()

    def rejected(self, status, fn, *args, **kwargs):
        with self.assertRaises(Denied) as caught:
            fn(*args, **kwargs)
        self.assertEqual(status, caught.exception.status)

    def session(self, **credentials):
        header = self.auth.login(Request(ORIGIN), **credentials)
        self.assertTrue(header.startswith("__Host-inbox="))
        self.assertEqual(header.split("; ")[1:], [
            "Path=/", "Max-Age=2592000", "Secure", "HttpOnly", "SameSite=Strict"])
        return Request(ORIGIN, cookie=header.partition(";")[0].partition("=")[2])

    def owner(self):
        self.auth.setup(SETUP, self.password)
        return self.session(password=self.password)

    def test_setup_race(self):
        self.rejected(403, self.auth.setup, Request(ORIGIN), self.password)
        def claim(password):
            try:
                self.auth.setup(SETUP, password)
                return 201
            except Denied as exc:
                return exc.status
        passwords = [self.password, secrets.token_urlsafe()]
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(claim, passwords))
        self.assertCountEqual(results, [201, 409])
        self.rejected(409, self.auth.setup, SETUP, self.password)
        self.rejected(401, self.session, password=passwords[results.index(409)])
        self.assertEqual("owner", self.auth.authorize(
            self.session(password=passwords[results.index(201)]), "release"))

    def test_device_lifecycle(self):
        owner = self.owner()
        token = self.auth.issue(owner, "phone")
        self.assertNotIn("sha256", self.auth.devices(owner)[0].keys())
        self.rejected(409, self.auth.issue, owner, "phone")
        for rotate in (True, False):
            bearer = Request(bearer=token)
            session = self.session(token=token)
            for req in (bearer, session):
                self.assertEqual("phone", self.auth.authorize(req, "submit"))
                for action in ("fix", "release", "imports", "write-limits", "devices", "cleanup", "unknown"):
                    self.rejected(403, self.auth.authorize, req, action)
            if rotate:
                replacement = self.auth.issue(owner, "phone", rotate=True)
            else:
                self.auth.revoke(owner, "phone")
            self.rejected(401, self.session, token=token)
            for req in (session, bearer):
                self.rejected(401, self.auth.authorize, req, "list")
            token = replacement

    def test_browser_boundary(self):
        owner = self.owner()
        self.rejected(401, self.auth.authorize, Request(), "list")
        for origin in (None, ORIGIN + ".invalid"):
            self.rejected(403, self.auth.authorize, Request(origin, cookie=owner.cookie), "release")
            self.rejected(403, self.auth.login, Request(origin), password=self.password)
        self.rejected(403, self.auth.authorize, Request(ORIGIN, cookie=owner.cookie, forwarded=True), "list")
        self.rejected(401, self.auth.authorize, Request(cookie=owner.cookie + "x"), "list")
        self.assertIn("Max-Age=0", self.auth.logout(owner))
        self.rejected(401, self.auth.authorize, owner, "list")
        fresh = self.session(password=self.password)
        self.now += LIFETIME
        self.rejected(401, self.auth.authorize, fresh, "list")

    def test_bounded_attempts(self):
        for _ in range(10):
            self.rejected(401, self.session, token=secrets.token_urlsafe())
        self.rejected(429, self.session, token=secrets.token_urlsafe())
        self.now += 300
        self.rejected(401, self.session, token=secrets.token_urlsafe())

    def columns(self):
        with self.queue._connection() as db:
            return [tuple(row) for row in db.execute("PRAGMA table_info(login_attempts)")]

    def test_only_refused_attempts_count(self):
        shape = self.columns()
        self.owner()  # a successful setup and sign-in
        for _ in range(10):
            self.session(password=self.password)
        self.session(password=self.password)  # the eleventh success is not refused
        with self.queue._connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM login_attempts").fetchone()[0], 0)
        for _ in range(10):
            self.rejected(401, self.session, password=self.password + "x")
        self.rejected(429, self.session, password=self.password)  # the limit holds for everyone
        with self.queue._connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM login_attempts").fetchone()[0], 10)
        self.now += 300
        self.session(password=self.password)
        self.assertEqual(self.columns(), shape)
        self.assertEqual([column[1:3] for column in shape], [("at", "REAL")])

    def test_refused_setup_counts_and_a_successful_one_does_not(self):
        self.rejected(400, self.auth.setup, SETUP, "short")
        self.auth.setup(SETUP, self.password)
        self.rejected(409, self.auth.setup, SETUP, self.password)
        with self.queue._connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM login_attempts").fetchone()[0], 2)
