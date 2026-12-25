"""Devices allowed without a token: a first item held for the owner, then a trusted device.

What must hold: a device the inbox does not know learns nothing; nothing is done with its item before
the owner allows it; allowing queues it once; denying and expiry leave nothing; the list is bounded; a
trusted device is a device and no more; revoking makes it unknown again; and a device is recognised
by the proxy's device id first and by a cookie second.
"""

import io
import json
import secrets
import socket
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from media_inbox import approval
from media_inbox.approval import Approval, family
from media_inbox.auth import Auth, COOKIE, Denied, LIFETIME, Request
from media_inbox.db import Queue
from media_inbox.inputs import Inputs
from media_inbox.limits import DEFAULTS, Limits
from media_inbox.providers import Providers, Secret, TorBox
from media_inbox.server import JobHandler, Jobs, account

ORIGIN = "https://inbox.invalid"
URL = "https://files.example.org/video.mkv?token=CANARY"
ADDON = "https://aio.example.org/playback/opaque-canary/second?name=Show-canary"
PHONE, TABLET = "phone-" + "a" * 20, "tablet-" + "b" * 20


def value(cookie):
    """The value a Set-Cookie string carries."""
    return cookie.split(";")[0].split("=", 1)[1]


class Fixture(unittest.TestCase):
    header = True

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.key = Path(tmp.name) / "key"
        self.key.write_text(secrets.token_hex(32))
        self.path = Path(tmp.name) / "db"
        self.signing = secrets.token_bytes(32)
        self.now = 1000.0
        self.build()
        password = secrets.token_urlsafe()
        self.auth.setup(Request(ORIGIN, restricted_setup=True), password)
        self.owner = Request(ORIGIN, cookie=value(self.auth.login(Request(ORIGIN), password=password)))
        self.token = Request(bearer=self.auth.issue(self.owner, "laptop"))

    def build(self, **settings):
        """The inbox's parts over the same database and keys, as after a restart."""
        self.queue = Queue(self.path, clock=lambda: self.now)
        self.auth = Auth(self.queue, ORIGIN, self.signing)
        self.inputs = Inputs(self.queue, self.key)
        self.approval = self.auth.approval = Approval(self.queue, self.inputs, header=self.header)
        limits = SimpleNamespace(max_queue=100, submissions_per_hour=60) if not settings else SimpleNamespace(**settings)
        self.api = Jobs(self.auth, self.inputs, Providers(TorBox(Secret("CANARY"))), limits,
                        resolve=lambda *_: ["1.1.1.1"], approval=self.approval)

    def call(self, request, method, path, data=None):
        raw = json.dumps(data).encode() if data is not None else b""
        return self.api.handle(request, method, "/api/v1/" + path, io.BytesIO(raw), len(raw))

    def ask(self, device=None, url=URL, claim=None, **more):
        """Send a first item. Returns the reply and the caller as it comes back afterwards."""
        reply = self.call(Request(ORIGIN, device=device, claim=claim), "POST", "requests", {"url": url, **more})
        if len(reply) == 3 and reply[2]:
            self.assertTrue(reply[2].startswith(approval.COOKIE + "="))
            self.assertIn("Secure; HttpOnly; SameSite=Strict", reply[2])
            claim = value(reply[2])
        return reply, Request(ORIGIN, device=device, claim=claim)

    def waiting(self):
        status, body = self.call(self.owner, "GET", "requests")
        self.assertEqual(status, 200)
        return body["requests"]

    def allow(self, index=0):
        return self.call(self.owner, "POST", f"requests/{self.waiting()[index]['id']}/allow")

    def session(self, request):
        return account(self.auth, request, "GET", "/api/v1/session", None, 0)

    def rows(self, prefix="approval."):
        with self.queue._connection() as db:
            return {key: text for key, text in db.execute("SELECT key, value FROM settings") if key.startswith(prefix)}

    def jobs(self):
        with self.queue._connection() as db:
            return [dict(row) for row in db.execute("SELECT id, submitter, state FROM jobs ORDER BY seq")]

    def trusted(self, device=PHONE, **more):
        """A device the owner allowed. Returns its name and the caller."""
        _, caller = self.ask(device, **more)
        status, body = self.allow()
        self.assertEqual(status, 200)
        return body["device"], caller


class UnknownDevice(Fixture):
    def test_the_reply_is_the_same_whatever_the_queue_holds(self):
        queued, imported = URL + "&n=1", URL + "&n=2"
        for url in (queued, imported):
            status, body = self.call(self.token, "POST", "jobs", {"url": url})
            self.assertEqual(status, 201)
        with self.queue._write() as db:
            db.execute("UPDATE jobs SET state='imported' WHERE id=?", (body["id"],))
        replies = [self.ask(f"device-{n}-" + "c" * 16, url)[0] for n, url in enumerate((URL, queued, imported))]
        self.assertEqual([reply[:2] for reply in replies], [(202, {"waiting": True})] * 3)
        self.assertEqual(len({len(reply[2]) for reply in replies}), 1)
        self.assertEqual(len(self.jobs()), 2)

    def test_nothing_is_resolved_looked_up_or_queued_before_the_owner_allows_it(self):
        self.api.resolve = Mock(side_effect=AssertionError)
        self.api.torbox = Mock()
        self.api.torbox.locate.side_effect = AssertionError
        self.api.driver = Mock(side_effect=AssertionError)
        for device, url in ((PHONE, URL), (TABLET, ADDON), ("third-" + "d" * 20, "torbox:42/5")):
            self.assertEqual(self.ask(device, url, title="Typed-canary", category="series")[0][:2],
                             (202, {"waiting": True}))
        self.assertEqual(self.jobs(), [])
        self.api.torbox.locate.assert_not_called()
        self.api.driver.control.assert_not_called()
        # The item is held encrypted: no link, host, title or device id is stored in the clear.
        with self.queue._connection() as db:
            stored = "\n".join(db.iterdump()).lower()
        for part in ("canary", "example.org", "playback", "torbox:42", PHONE, TABLET):
            self.assertNotIn(part.lower(), stored)
        # The owner, and nobody else, sees what was typed.
        self.assertEqual([(item["category"], item["title"], item["network"]) for item in self.waiting()],
                         [("series", "Typed-canary", True)] * 3)
        self.assertEqual(self.call(self.token, "GET", "requests")[0], 403)

    def test_the_text_of_a_first_item_is_checked_and_nothing_else(self):
        for data, reason in (({"url": "ftp://files.example.org/a.mkv"}, "scheme"),
                             ({"url": "https://user:pw@files.example.org/a.mkv"}, "credentials"),
                             ({"url": ADDON}, "addon"),  # no provider on this inbox
                             ({"url": "https://files.example.org/stream/a.m3u8"}, "unsupported-source"),
                             ({"url": URL, "category": "music"}, "invalid-input"),
                             ({"url": URL, "label": "x" * 41}, "invalid-input"),
                             ({"url": URL, "label": "https://example.org"}, "invalid-input"),
                             ({"source": {"type": "torbox", "item": 1}}, "invalid-input")):
            with self.subTest(data=data):
                reply = self.call(Request(ORIGIN, device=PHONE), "POST", "requests", data)
                self.assertEqual(reply, (422, {"error": "unsupported", "reason": reason}))
        self.assertEqual(self.rows(), {})
        # A write from another site, or with a token, is not a first item.
        self.assertEqual(self.call(Request("https://other.invalid", device=PHONE), "POST", "requests", {"url": URL})[0], 403)
        self.assertEqual(self.call(Request(device=PHONE), "POST", "requests", {"url": URL})[0], 403)
        self.assertEqual(self.call(self.token, "POST", "requests", {"url": URL})[0], 400)
        self.assertEqual(self.call(self.owner, "POST", "requests", {"url": URL})[0], 409)
        self.assertEqual(self.rows(), {})

    def test_a_waiting_device_gets_no_route_but_its_own_state(self):
        reply, caller = self.ask(PHONE)
        self.assertEqual(self.call(caller, "GET", "request"), (200, {"state": "waiting"}))
        nobody = Request(ORIGIN)
        self.assertEqual(self.call(nobody, "GET", "request"), (200, {"state": "none"}))
        for method, path, data in (("GET", "jobs", None), ("GET", "status", None), ("GET", "requests", None),
                                   ("POST", "jobs", {"url": URL}),
                                   ("GET", "jobs/" + "0" * 26, None)):
            with self.subTest(path=path):
                self.assertEqual(self.call(caller, method, path, data), self.call(nobody, method, path, data))
                self.assertEqual(self.call(caller, method, path, data)[0], 401)
        with self.assertRaises(Denied):
            self.session(caller)

    def test_one_item_for_each_device_and_eight_in_all(self):
        callers = [self.ask(f"device-{n}-" + "c" * 16)[1] for n in range(approval.WAITING)]
        ids = [item["id"] for item in self.waiting()]
        self.assertEqual(len(ids), approval.WAITING)
        # A second item of a waiting device is answered like the first and not stored, by id or by cookie.
        self.assertEqual(self.ask(callers[0].device, URL + "&again=1")[0], (202, {"waiting": True}, None))
        self.assertEqual(self.ask(None, URL + "&again=2", claim=callers[1].claim)[0], (202, {"waiting": True}, None))
        # One more device is refused, and no waiting item makes room for it.
        self.assertEqual(self.ask("ninth-" + "e" * 20)[0], (429, {"error": "requests-full"}, None))
        self.assertEqual([item["id"] for item in self.waiting()], ids)
        self.assertEqual(self.call(self.owner, "GET", "status")[1]["requests"], approval.WAITING)
        self.assertNotIn("requests", self.call(self.token, "GET", "status")[1])

    def test_new_items_are_limited_over_all_callers(self):
        for n in range(approval.RATE[0]):
            self.assertEqual(self.ask(f"device-{n}-" + "c" * 16)[0][0], 202)
            self.call(self.owner, "POST", f"requests/{self.waiting()[0]['id']}/deny")
        self.assertEqual(self.waiting(), [])
        self.assertEqual(self.ask("late-" + "f" * 20)[0], (429, {"error": "requests-full"}, None))
        self.now += approval.RATE[1] + 1
        self.assertEqual(self.ask("late-" + "f" * 20)[0][0], 202)

    def test_a_held_item_expires_and_leaves_nothing(self):
        _, caller = self.ask(PHONE)
        held = self.waiting()[0]["id"]
        self.now += approval.LIFETIME
        self.assertEqual(self.call(caller, "GET", "request"), (200, {"state": "none"}))
        self.assertEqual(self.call(self.owner, "POST", f"requests/{held}/allow"), (404, {"error": "not-found"}))
        self.assertEqual([key for key in self.rows() if key != "approval.recent"], [])
        self.assertEqual(self.jobs(), [])
        # The same link from the same device is a new item.
        self.assertEqual(self.ask(PHONE, claim=caller.claim)[0][:2], (202, {"waiting": True}))
        self.assertEqual(self.allow()[0], 200)
        self.assertEqual(len(self.jobs()), 1)

    def test_deny_drops_the_item_and_refuses_the_device_for_a_day(self):
        _, caller = self.ask(PHONE, title="Typed-canary")
        held = self.waiting()[0]["id"]
        self.assertEqual(self.call(self.owner, "POST", f"requests/{held}/deny"), (204, None))
        self.assertEqual(self.call(self.owner, "POST", f"requests/{held}/deny")[0], 404)
        self.assertEqual(self.call(self.owner, "POST", f"requests/{held}/allow")[0], 404)
        self.assertEqual({key.rsplit(".", 1)[0] for key in self.rows()}, {"approval.denied", "approval"})
        self.assertNotIn("sealed", json.dumps(self.rows()))
        self.assertEqual(self.jobs(), [])
        # Both ways the device is known by are refused: its id, and its cookie alone.
        for again in (caller, Request(ORIGIN, device=PHONE), Request(ORIGIN, claim=caller.claim)):
            self.assertEqual(self.call(again, "GET", "request"), (200, {"state": "denied"}))
            self.assertEqual(self.call(again, "POST", "requests", {"url": URL}), (403, {"error": "not-accepted"}, None))
        self.assertEqual(self.ask(TABLET)[0][0], 202)  # another device is not held back
        self.now += approval.BLOCK
        self.assertEqual(self.call(caller, "GET", "request"), (200, {"state": "none"}))
        self.assertEqual(self.ask(PHONE, claim=caller.claim)[0][:2], (202, {"waiting": True}))


class Release(Fixture):
    def test_allow_queues_the_item_once_and_trusts_the_device(self):
        _, caller = self.ask(PHONE, title="Typed-canary", category="series", label="Kitchen tablet")
        held = self.waiting()[0]
        self.assertEqual((held["label"], held["family"]), ("Kitchen tablet", "Unknown"))
        status, body = self.call(self.owner, "POST", f"requests/{held['id']}/allow")
        self.assertEqual(status, 200)
        self.assertRegex(body["device"], r"^kitchen-tablet-[0-9a-f]{4}$")
        job = self.queue.get(body["job"])
        self.assertEqual((job["submitter"], job["state"], job["category_hint"], job["title_hint"]),
                         (body["device"], "queued", "series", "Typed-canary"))
        # A second press, and one from another owner page, find nothing to release.
        self.assertEqual(self.call(self.owner, "POST", f"requests/{held['id']}/allow"), (404, {"error": "not-found"}))
        self.assertEqual(len(self.jobs()), 1)
        self.assertEqual(self.waiting(), [])
        self.assertEqual(self.call(caller, "GET", "request"), (200, {"state": "none"}))
        devices = {device["name"]: device for device in account(self.auth, self.owner, "GET", "/api/v1/devices", None, 0)[1]["devices"]}
        self.assertEqual({key: devices[body["device"]].get(key) for key in ("approved", "label", "family", "revoked_at")},
                         {"approved": True, "label": "Kitchen tablet", "family": "Unknown", "revoked_at": None})
        self.assertNotIn("approved", devices["laptop"])

    def test_an_allow_whose_last_step_was_lost_still_gives_one_job(self):
        self.ask(PHONE)
        real = self.approval.trust
        self.approval.trust = Mock(side_effect=sqlite3.OperationalError)
        self.assertEqual(self.allow(), (503, {"error": "unavailable"}))
        self.assertEqual(len(self.jobs()), 1)
        self.assertEqual(len(self.waiting()), 1)
        self.build()  # a restart in between
        status, body = self.allow()
        self.assertEqual((status, body["refused"], body["duplicate_of"]), (200, "duplicate", self.jobs()[0]["id"]))
        self.assertEqual(len(self.jobs()), 1)
        self.assertEqual(self.waiting(), [])
        self.assertEqual(self.session(Request(ORIGIN, device=PHONE))[0:2][1]["name"], body["device"])
        self.assertIsNotNone(real)

    def test_an_item_survives_a_restart(self):
        _, caller = self.ask(PHONE)
        self.build()
        self.assertEqual(self.call(caller, "GET", "request"), (200, {"state": "waiting"}))
        status, body = self.allow()
        self.assertEqual((status, len(self.jobs())), (200, 1))
        self.assertEqual(self.jobs()[0]["submitter"], body["device"])

    def test_a_refusal_that_stands_queues_nothing_and_still_trusts_the_device(self):
        self.assertEqual(self.call(self.token, "POST", "jobs", {"url": URL})[0], 201)
        self.ask(PHONE)
        status, body = self.allow()
        self.assertEqual((status, body["refused"], body["duplicate_of"]), (200, "duplicate", self.jobs()[0]["id"]))
        self.build(max_queue=1, submissions_per_hour=60)
        self.ask(TABLET, URL + "&other=1")
        status, full = self.allow()
        self.assertEqual((status, full["refused"]), (200, "queue-full"))
        self.assertEqual(len(self.jobs()), 1)
        self.assertEqual(self.waiting(), [])
        for device, name in ((PHONE, body["device"]), (TABLET, full["device"])):
            self.assertEqual(self.call(Request(ORIGIN, device=device), "GET", "jobs")[0], 200)
            self.assertEqual(self.session(Request(ORIGIN, device=device))[1]["name"], name)

    def test_a_refusal_that_may_pass_changes_nothing(self):
        _, caller = self.ask(PHONE)
        self.api.resolve = lambda *_: []
        self.assertEqual(self.allow(), (422, {"error": "unsupported", "reason": "dns"}))
        self.assertEqual((len(self.waiting()), self.jobs()), (1, []))
        self.assertEqual(self.call(caller, "GET", "jobs")[0], 401)
        self.api.resolve = lambda *_: ["1.1.1.1"]
        self.assertEqual(self.allow()[0], 200)
        self.assertEqual(len(self.jobs()), 1)

    def test_an_addon_link_is_read_at_release_and_then_forgotten(self):
        self.api.torbox = Mock()
        self.api.torbox.locate.return_value = (42, 5)
        self.ask(PHONE, ADDON)
        self.api.torbox.locate.assert_not_called()
        status, body = self.allow()
        self.assertEqual(status, 200)
        self.api.torbox.locate.assert_called_once_with(ADDON)
        self.assertEqual(json.loads(self.queue.get(body["job"])["resource_ref"]), {"item": 42, "file": 5})
        self.assertNotIn("sealed", json.dumps(self.rows()))

    def test_an_item_sealed_under_another_key_can_only_be_denied(self):
        self.ask(PHONE, title="Typed")
        self.key.write_text(secrets.token_hex(32))
        held = self.waiting()[0]
        self.assertEqual((held["category"], held["title"]), (None, None))
        self.assertEqual(self.call(self.owner, "POST", f"requests/{held['id']}/allow")[0], 422)
        self.assertEqual(self.call(self.owner, "POST", f"requests/{held['id']}/deny")[0], 204)

    def test_only_the_owner_allows_and_denies(self):
        name, _ = self.trusted(TABLET, url=URL + "&other=1")
        self.ask(PHONE)
        held = self.waiting()[0]["id"]
        for caller in (self.token, Request(ORIGIN, device=TABLET), Request(ORIGIN), Request(ORIGIN, device=PHONE)):
            for action in ("allow", "deny"):
                self.assertIn(self.call(caller, "POST", f"requests/{held}/{action}")[0], (401, 403))
        self.assertEqual(self.call(Request("https://other.invalid", cookie=self.owner.cookie), "POST",
                                   f"requests/{held}/allow")[0], 403)
        self.assertEqual(len(self.waiting()), 1)
        self.assertEqual(name, self.session(Request(ORIGIN, device=TABLET))[1]["name"])


class TrustedDevice(Fixture):
    def test_it_has_a_device_s_rights_and_no_more(self):
        name, _ = self.trusted(title="Typed-canary")
        device = Request(ORIGIN, device=PHONE)
        status, body = self.call(device, "GET", "jobs")
        self.assertEqual(status, 200)
        self.assertNotIn("title", body["jobs"][0])
        self.assertEqual(self.call(self.owner, "GET", "jobs")[1]["jobs"][0]["title"], "Typed-canary")
        status, job = self.call(device, "POST", "jobs", {"url": URL + "&more=1"})
        self.assertEqual((status, self.queue.get(job["id"])["submitter"]), (201, name))
        self.assertEqual(self.call(device, "POST", f"jobs/{job['id']}/cancel")[0], 202)
        self.assertNotIn("requests", self.call(device, "GET", "status")[1])
        for method, path in (("GET", "requests"), ("POST", "imports/pause"), ("POST", f"jobs/{job['id']}/forget")):
            with self.subTest(path=path):
                self.assertEqual(self.call(device, method, path)[0], 403)
        for path, method in (("/api/v1/devices", "GET"), (f"/api/v1/devices/{name}", "DELETE")):
            with self.assertRaises(Denied) as refused:
                account(self.auth, device, method, path, None, 0)
            self.assertEqual(refused.exception.status, 403)
        # The owner cannot give it a token either: it never had one.
        with self.assertRaises(Denied) as refused:
            account(self.auth, self.owner, "POST", f"/api/v1/devices/{name}/rotate", None, 0)
        self.assertEqual(refused.exception.status, 409)

    def test_a_write_by_device_id_needs_the_inbox_s_own_origin(self):
        self.trusted()
        for origin in (None, "https://other.invalid", "null"):
            with self.subTest(origin=origin):
                self.assertEqual(self.call(Request(origin, device=PHONE), "POST", "jobs", {"url": URL + "&x=1"})[0], 403)
        self.assertEqual(len(self.jobs()), 1)
        self.assertEqual(self.call(Request(None, device=PHONE), "GET", "jobs")[0], 200)

    def test_the_device_id_comes_first_and_a_cookie_second(self):
        name, caller = self.trusted()
        # Known by its id alone, in a browser that holds no cookie; the first session call gives it one.
        status, body, cookie = self.session(Request(ORIGIN, device=PHONE))
        self.assertEqual((status, body), (200, {"name": name, "approved": True}))
        self.assertTrue(cookie.startswith(COOKIE + "="))
        # That cookie alone is enough when the proxy names no device.
        alone = Request(ORIGIN, cookie=value(cookie))
        self.assertEqual(self.session(alone), (200, {"name": name, "approved": True}, None))
        self.assertEqual(self.call(alone, "GET", "jobs")[0], 200)
        # The browser that asked is known by its request cookie too, which opens a session and nothing else.
        asked = Request(ORIGIN, claim=caller.claim)
        self.assertEqual(self.call(asked, "GET", "jobs")[0], 401)
        status, body, opened = self.session(asked)
        self.assertEqual((status, body["name"]), (200, name))
        self.assertEqual(self.call(Request(ORIGIN, cookie=value(opened)), "GET", "jobs")[0], 200)

    def test_a_cookie_brings_a_new_device_id_to_the_same_device(self):
        name, _ = self.trusted()
        cookie = value(self.session(Request(ORIGIN, device=PHONE))[2])
        changed = "phone-new-" + "g" * 20
        self.assertEqual(self.call(Request(ORIGIN, device=changed), "GET", "jobs")[0], 401)
        # Jobs routes do not bind; the session call, with the cookie, does.
        self.assertEqual(self.call(Request(ORIGIN, device=changed, cookie=cookie), "GET", "jobs")[0], 200)
        self.assertEqual(self.call(Request(ORIGIN, device=changed), "GET", "jobs")[0], 401)
        self.assertEqual(self.session(Request(ORIGIN, device=changed, cookie=cookie))[1]["name"], name)
        for device in (changed, PHONE):
            self.assertEqual(self.session(Request(ORIGIN, device=device))[1]["name"], name)
        # An id that already belongs to a device is not taken over.
        other, _ = self.trusted(TABLET, url=URL + "&other=1")
        self.assertEqual(self.session(Request(ORIGIN, device=TABLET, cookie=cookie))[1]["name"], name)
        self.assertEqual(self.session(Request(ORIGIN, device=TABLET))[1]["name"], other)

    def test_the_owner_s_session_comes_before_the_device_id(self):
        self.trusted()
        owner = Request(ORIGIN, cookie=self.owner.cookie, device=PHONE)
        self.assertEqual(self.session(owner), (200, {"name": "owner"}, None))
        self.assertEqual(self.call(owner, "GET", "requests")[0], 200)
        # A token is itself, whatever device id comes with it; its sessions are not renewed.
        self.assertEqual(self.session(Request(bearer=self.token.bearer, device=PHONE)), (200, {"name": "laptop"}, None))
        cookie = value(self.auth.login(Request(ORIGIN), token=self.token.bearer))
        self.now += LIFETIME / 2 + 1
        self.assertEqual(self.session(Request(ORIGIN, cookie=cookie)), (200, {"name": "laptop"}, None))

    def test_a_session_in_use_is_renewed_past_half_its_life(self):
        name, _ = self.trusted()
        cookie = value(self.session(Request(ORIGIN, device=PHONE))[2])
        alone = Request(ORIGIN, cookie=cookie)
        self.now += LIFETIME / 2 - 1
        self.assertIsNone(self.session(alone)[2])
        self.now += 2
        renewed = self.session(alone)[2]
        self.assertTrue(renewed.startswith(COOKIE + "="))
        self.assertEqual(self.call(alone, "GET", "jobs")[0], 401)  # the old one ended
        self.now += LIFETIME - 10
        self.assertEqual(self.session(Request(ORIGIN, cookie=value(renewed)))[1]["name"], name)

    def test_a_malformed_or_foreign_device_id_names_nobody(self):
        self.trusted()
        for device in ("short", PHONE + " x", PHONE + "é", "x" * 129, 7, PHONE.upper()):
            with self.subTest(device=device):
                self.assertEqual(self.call(Request(ORIGIN, device=device), "GET", "jobs")[0], 401)

    def test_revoking_makes_the_device_unknown_again(self):
        name, caller = self.trusted()
        cookie = value(self.session(Request(ORIGIN, device=PHONE))[2])
        self.assertEqual(account(self.auth, self.owner, "DELETE", f"/api/v1/devices/{name}", None, 0)[0], 204)
        for again in (Request(ORIGIN, device=PHONE), Request(ORIGIN, cookie=cookie), Request(ORIGIN, claim=caller.claim)):
            self.assertEqual(self.call(again, "GET", "jobs")[0], 401)
            with self.assertRaises(Denied):
                self.session(again)
        self.assertEqual([key for key in self.rows() if key != "approval.recent"], [])
        self.assertEqual(len(self.jobs()), 1)  # its past job stays
        self.assertEqual(self.call(caller, "GET", "request"), (200, {"state": "none"}))
        self.assertEqual(self.ask(PHONE, URL + "&again=1")[0][0], 202)

    def test_a_device_not_seen_for_ninety_days_is_dropped(self):
        name, _ = self.trusted()
        self.now += approval.IDLE - 1
        self.assertEqual(self.call(Request(ORIGIN, device=PHONE), "GET", "jobs")[0], 200)  # use counts
        self.now += approval.IDLE - 1
        self.assertEqual(self.call(Request(ORIGIN, device=PHONE), "GET", "jobs")[0], 200)
        self.now += approval.IDLE
        self.assertEqual(self.call(Request(ORIGIN, device=PHONE), "GET", "jobs")[0], 401)
        self.assertEqual(self.call(Request(ORIGIN, device=PHONE), "GET", "request"), (200, {"state": "none"}))
        self.assertEqual([key for key in self.rows() if key != "approval.recent"], [])
        with self.queue._connection() as db:
            self.assertIsNotNone(db.execute("SELECT revoked_at FROM tokens WHERE name=?", (name,)).fetchone()[0])
            self.assertIsNone(db.execute("SELECT revoked_at FROM tokens WHERE name='laptop'").fetchone()[0])

    def test_the_schema_is_unchanged_and_other_readers_of_settings_are_not_disturbed(self):
        self.trusted()
        self.ask(TABLET, URL + "&other=1")
        with self.queue._connection() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 7)
        self.assertEqual(Limits(self.queue, Mock()).get(), DEFAULTS)


class CookieOnly(Fixture):
    header = False

    def test_without_a_device_id_the_cookie_is_the_device(self):
        reply, caller = self.ask(PHONE)
        self.assertEqual(reply[:2], (202, {"waiting": True}))
        self.assertFalse(self.waiting()[0]["network"])
        # The id is not used: the same id with no cookie is another caller.
        self.assertEqual(self.call(Request(ORIGIN, device=PHONE), "GET", "request"), (200, {"state": "none"}))
        status, body = self.allow()
        self.assertEqual(status, 200)
        self.assertEqual(self.call(Request(ORIGIN, device=PHONE), "GET", "jobs")[0], 401)
        with self.assertRaises(Denied):
            self.session(Request(ORIGIN, device=PHONE))
        status, who, cookie = self.session(caller)
        self.assertEqual((status, who), (200, {"name": body["device"], "approved": True}))
        self.assertEqual(self.call(Request(ORIGIN, cookie=value(cookie)), "GET", "jobs")[0], 200)
        self.assertEqual([key for key in self.rows() if key.startswith("approval.id.")], [])
        # The request cookie stops opening sessions a day after the approval.
        self.now += approval.LIFETIME
        with self.assertRaises(Denied):
            self.session(Request(ORIGIN, claim=caller.claim))


class Adapter(Fixture):
    """The HTTP adapter: where the device id and the request cookie come from."""

    def send(self, method, path, *, data=None, headers=()):
        body = json.dumps(data).encode() if data is not None else b""
        lines = "".join(f"{line}\r\n" for line in headers)
        server = SimpleNamespace(jobs=self.api, trusted_peers={"127.0.0.1"})
        client, peer = socket.socketpair()
        with client, peer:
            client.sendall((f"{method} {path} HTTP/1.1\r\nHost: inbox.invalid\r\n{lines}"
                            f"Content-Length: {len(body)}\r\nContent-Type: application/json\r\n\r\n").encode() + body)
            client.shutdown(socket.SHUT_WR)
            JobHandler(peer, ("127.0.0.1", 1), server)
            peer.shutdown(socket.SHUT_WR)
            response = client.makefile("rb").read()
        head, raw = response.split(b"\r\n\r\n", 1)
        return int(head.split()[1]), head.decode(), json.loads(raw) if raw else None

    def test_the_device_id_header_is_read_only_where_the_proxy_sets_it(self):
        agent = "User-Agent: Mozilla/5.0 (Linux; Android 16) AppleWebKit/537.36 Chrome/150.0 Mobile Safari/537.36"
        status, head, body = self.send("POST", "/api/v1/requests", data={"url": URL},
                                       headers=(f"Origin: {ORIGIN}", f"X-Device-Id: {PHONE}", agent))
        self.assertEqual((status, body), (202, {"waiting": True}))
        self.assertIn(f"Set-Cookie: {approval.COOKIE}=", head)
        held = self.waiting()[0]
        self.assertEqual((held["family"], held["network"]), ("Android · Chrome", True))
        self.assertEqual(self.send("GET", "/api/v1/request", headers=(f"X-Device-Id: {PHONE}",))[2], {"state": "waiting"})
        self.assertEqual(self.send("GET", "/api/v1/request")[2], {"state": "none"})
        self.allow()
        status, head, body = self.send("GET", "/api/v1/session", headers=(f"X-Device-Id: {PHONE}",))
        self.assertEqual((status, body["approved"]), (200, True))
        self.assertIn(f"Set-Cookie: {COOKIE}=", head)
        self.assertEqual(self.send("GET", "/api/v1/session")[0], 401)
        # With DEVICE_APPROVAL=cookie the header is whatever a client sent, and is not read.
        self.approval.header = False
        self.assertEqual(self.send("GET", "/api/v1/session", headers=(f"X-Device-Id: {PHONE}",))[0], 401)
        self.assertEqual(self.send("POST", "/api/v1/requests", data={"url": URL})[0], 403)  # no Origin

    def test_without_approval_the_routes_do_not_exist_and_the_header_means_nothing(self):
        self.trusted()
        self.api.approval = self.auth.approval = None
        self.assertEqual(self.send("GET", "/api/v1/session", headers=(f"X-Device-Id: {PHONE}",))[0], 401)
        for method, path in (("GET", "/api/v1/request"), ("GET", "/api/v1/requests"), ("POST", "/api/v1/requests")):
            status, _, body = self.send(method, path,
                                        headers=(f"Origin: {ORIGIN}", f"Cookie: {COOKIE}={self.owner.cookie}"))
            self.assertEqual((status, body), (404, {"error": "not-found"}))

    def test_two_request_cookies_are_refused(self):
        twice = f"Cookie: {approval.COOKIE}={'a' * 43}; {approval.COOKIE}={'b' * 43}"
        self.assertEqual(self.send("GET", "/api/v1/request", headers=(twice,))[0], 400)


class Family(unittest.TestCase):
    def test_a_fixed_name_and_never_the_header_s_text(self):
        for agent, name in (
                ("Mozilla/5.0 (iPhone; CPU iPhone OS 19_0 like Mac OS X) AppleWebKit/605.1.15 Version/19.0 Mobile/15E148 Safari/604.1", "iPhone · Safari"),
                ("Mozilla/5.0 (Linux; Android 16; Pixel) AppleWebKit/537.36 Chrome/150.0.0.0 Mobile Safari/537.36", "Android · Chrome"),
                ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/150.0.0.0 Safari/537.36 Edg/150.0", "Windows · Edge"),
                ("Mozilla/5.0 (X11; Linux x86_64; rv:150.0) Gecko/20100101 Firefox/150.0", "Linux · Firefox"),
                ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Version/19.0 Safari/605.1.15", "Mac · Safari"),
                ("curl/8.0 <script>alert(1)</script>", "Unknown"), ("", "Unknown"), (None, "Unknown")):
            with self.subTest(agent=agent):
                self.assertEqual(family(agent), name)


if __name__ == "__main__":
    unittest.main()
