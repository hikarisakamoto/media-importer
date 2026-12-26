import io
import json
import secrets
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from media_inbox.auth import Auth, Denied, Request
from media_inbox.cleanup import Cleanup
from media_inbox.db import Conflict, Duplicate, Queue
from media_inbox.server import Jobs

# Anything but the two booleans is "not known": absent, null, and values that only look like one.
UNKNOWN = ({}, {"active": None, "played": None}, {"active": 0, "played": 0}, {"active": 1, "played": 1},
           {"active": "false", "played": "true"}, {"active": "", "played": ""}, {"active": [], "played": []},
           {"active": 0.0, "played": 1.0})


class WatchLater(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.root = base / "temporary"
        self.directory = self.root / "series"
        self.directory.mkdir(parents=True)
        self.permanent = base / "permanent"
        self.permanent.write_bytes(b"keep")
        self.now = 100
        self.q = Queue(base / "queue", clock=lambda: self.now)
        origin = "https://inbox.invalid"
        auth = Auth(self.q, origin, secrets.token_bytes(32))
        password = secrets.token_urlsafe()
        auth.setup(Request(origin, restricted_setup=True), password)
        cookie = auth.login(Request(origin), password=password).split(";", 1)[0].split("=", 1)[1]
        self.owner = Request(origin, cookie=cookie)
        self.device = Request(origin, bearer=auth.issue(self.owner, "phone"))
        self.status = {"active": False, "played": True}
        self.present = True  # the library is mounted
        self.answers = {}  # per relative path, for a test that needs the two files to differ
        self.service = Cleanup(auth, lambda relative: self.answers.get(relative, self.status), root=self.root,
                               present=lambda: self.present)
        self.job = self.q.submit("show", submitter="owner")
        self.q.transition(self.job, "resolving")
        self.q.reconcile(self.job, self.q.prepare_dispatch(self.job, 10), found=True)
        self.q.transition(self.job, "verifying")
        self.q.transition(self.job, "organising")
        with self.q._write() as db:
            for name in ("one", "two"):
                (self.directory / name).write_bytes(b"video")
                self.service.register(db, self.job, name, "series/" + name)
        self.q.transition(self.job, "imported")
        self.file = self.directory / "one"

    def select(self, name="one"):
        return self.service.select(self.owner, self.job, name)["confirm"]

    def post(self, action, data=None):
        api = Jobs(self.service.auth, SimpleNamespace(queue=self.q), None, None, cleanup=self.service)
        raw = b"" if data is None else json.dumps(data).encode()
        return api.handle(self.owner, "POST", "/api/v1/cleanup/" + action, io.BytesIO(raw), len(raw))

    def untouched(self):
        """Both files are on disk and still listed: nothing was removed or marked removed."""
        return (all((self.directory / name).read_bytes() == b"video" for name in ("one", "two"))
                and [item["source"] for item in self.service.items(self.owner)] == ["one", "two"])

    def test_owner_routes(self):
        api = Jobs(self.service.auth, SimpleNamespace(queue=self.q), None, None, cleanup=self.service)

        def post(action, data=None, actor=self.owner):
            raw = b"" if data is None else json.dumps(data).encode()
            return api.handle(actor, "POST", "/api/v1/cleanup/" + action, io.BytesIO(raw), len(raw))

        self.assertEqual(post("items", actor=self.device)[0], 403)
        self.assertEqual(len(post("items")[1]["items"]), 2)
        status, body = post("select", {"job_id": self.job, "source": "one"})
        self.assertEqual(status, 200)
        confirm = {"confirm": body["confirm"]}
        self.assertEqual(post("confirm", confirm, self.device)[0], 403)
        self.assertTrue(self.file.exists())
        self.assertEqual(post("confirm", confirm), (200, {"removed": True}))
        self.assertFalse(self.file.exists())
        self.assertEqual(post("confirm", confirm)[0], 409)

    def test_explicit_cleanup_and_reacquisition(self):
        self.assertTrue(all(i["played"] for i in self.service.items(self.owner)))
        token = self.select()
        self.assertTrue(self.file.exists())
        with self.assertRaises(Denied):
            self.service.confirm(self.device, token)
        self.service.confirm(self.owner, token)
        self.assertFalse(self.file.exists())
        with self.assertRaises(Conflict):
            self.service.confirm(self.owner, token)
        with self.assertRaises(Duplicate):
            self.q.submit("show", submitter="owner")
        self.service.confirm(self.owner, self.select("two"))
        self.assertNotEqual(self.job, self.q.submit("show", submitter="owner"))
        self.assertEqual(self.q.get(self.job)["state"], "imported")
        self.assertEqual(self.permanent.read_bytes(), b"keep")

    def test_fail_closed(self):
        with self.assertRaises(Denied):
            self.service.select(self.device, self.job, "one")
        with self.assertRaises(Conflict):
            self.select("../permanent")
        token = self.select()
        self.now += 60
        with self.assertRaises(Conflict):
            self.service.confirm(self.owner, token)
        for active in (True, None):
            self.status["active"] = active
            with self.assertRaises(Conflict):
                self.service.confirm(self.owner, self.select())
        self.assertTrue(self.file.exists())

    def test_swapped_file(self):
        token = self.select()
        self.file.unlink()
        self.file.write_bytes(b"other")
        with self.assertRaises(Conflict):
            self.service.confirm(self.owner, token)
        self.assertEqual(self.file.read_bytes(), b"other")

    def test_links(self):
        token = self.select()
        (self.root / "alias").hardlink_to(self.file)
        with self.assertRaises(Conflict):
            self.service.confirm(self.owner, token)
        token = self.select("two")
        self.directory.rename(self.root / "old")
        self.directory.symlink_to(self.root / "old")
        with self.assertRaises(OSError):
            self.service.confirm(self.owner, token)
        self.assertTrue((self.directory / "two").exists())

    def test_items_report_true_false_or_null(self):
        for status, expected in (({"played": True, "active": False}, (True, False)),
                                 ({"played": False, "active": True}, (False, True)),
                                 ({"played": True}, (True, None)), ({"active": False}, (None, False)),
                                 *((status, (None, None)) for status in UNKNOWN)):
            with self.subTest(status=status):
                self.status = status
                items = self.service.items(self.owner)
                self.assertEqual([(i["job_id"], i["source"], i["relative"]) for i in items],
                                 [(self.job, "one", "series/one"), (self.job, "two", "series/two")])
                for item in items:
                    self.assertIs(item["played"], expected[0])  # assertIs: 0 and 1 equal False and True
                    self.assertIs(item["active"], expected[1])

    def test_items_report_each_file_by_itself(self):
        self.answers = {"series/one": {"played": True, "active": False}, "series/two": {"played": 0}}
        status, body = self.post("items")
        self.assertEqual(status, 200)
        self.assertEqual([(i["source"], i["played"], i["active"]) for i in body["items"]],
                         [("one", True, False), ("two", None, None)])
        self.assertEqual(json.dumps([[i["played"], i["active"]] for i in body["items"]]),  # as the phone gets it
                         "[[true, false], [null, null]]")

    def test_select_refuses_unless_inactive(self):
        for status in ({"active": True, "played": True}, {"played": True}, *UNKNOWN):
            with self.subTest(status=status):
                self.status = status
                with self.assertRaises(Conflict):
                    self.service.select(self.owner, self.job, "one")
                status, body = self.post("select", {"job_id": self.job, "source": "one"})
                self.assertEqual(status, 409)
                self.assertNotIn("confirm", body)
        self.assertTrue(self.untouched())
        self.status = {"active": False, "played": True}
        self.assertEqual(self.service.select(self.owner, self.job, "one")["relative"], "series/one")

    def test_select_judges_the_selected_file_only(self):
        self.answers = {"series/one": {"active": True, "played": False}}
        with self.assertRaises(Conflict):
            self.select("one")
        self.service.confirm(self.owner, self.select("two"))  # the other file is not being played
        self.assertTrue(self.file.exists())
        self.assertFalse((self.directory / "two").exists())

    def test_confirm_rechecks_what_select_saw(self):
        for status in ({"active": True, "played": True}, {"played": True}, *UNKNOWN):
            with self.subTest(status=status):
                self.status = {"active": False, "played": True}
                token = self.select()
                self.status = status  # playback starts, or can no longer be checked, after the selection
                with self.assertRaises(Conflict):
                    self.service.confirm(self.owner, token)
                self.assertTrue(self.untouched())
                self.status = {"active": False, "played": True}
                confirm = self.post("select", {"job_id": self.job, "source": "one"})[1]["confirm"]
                self.status = status
                self.assertEqual(self.post("confirm", {"confirm": confirm})[0], 409)
                self.assertTrue(self.untouched())
        with self.assertRaises(Duplicate):  # and the job was never marked cleared
            self.q.submit("show", submitter="owner")

    def test_confirm_succeeds_once_playback_has_ended(self):
        token = self.select()
        self.status = {"active": True, "played": True}
        with self.assertRaises(Conflict):
            self.service.confirm(self.owner, token)
        self.status = {"active": False, "played": True}
        self.service.confirm(self.owner, self.select())
        self.assertFalse(self.file.exists())
        self.assertEqual([item["source"] for item in self.service.items(self.owner)], ["two"])

    def listed(self):
        return [item["source"] for item in self.service.items(self.owner)]

    def test_removal_takes_the_folder_it_empties_and_nothing_else(self):
        self.service.confirm(self.owner, self.select())
        self.assertTrue(self.directory.is_dir())  # the second file is still in it
        self.service.confirm(self.owner, self.select("two"))
        self.assertFalse(self.directory.exists())
        self.assertTrue(self.root.is_dir())

    def test_removal_keeps_a_folder_with_a_file_of_someone_elses(self):
        (self.directory / "notes").write_bytes(b"keep")
        self.service.confirm(self.owner, self.select())
        self.service.confirm(self.owner, self.select("two"))
        self.assertEqual([path.name for path in self.directory.iterdir()], ["notes"])

    def test_a_file_deleted_elsewhere_leaves_the_list_and_frees_its_source(self):
        self.assertFalse(self.service.sweep())
        self.file.unlink()
        self.assertEqual(self.listed(), ["two"])
        with self.assertRaises(Duplicate):  # one file of the job is still there
            self.q.submit("show", submitter="owner")
        (self.directory / "two").unlink()
        self.directory.rmdir()  # as a media server deletes the whole folder
        self.assertTrue(self.service.sweep())
        self.assertFalse(self.service.sweep())
        self.assertEqual(self.listed(), [])
        self.assertEqual(self.q.get(self.job)["state"], "imported")
        self.assertNotEqual(self.job, self.q.submit("show", submitter="owner"))

    def test_an_absent_library_makes_nothing_look_gone(self):
        self.present = False
        self.file.unlink()
        self.assertFalse(self.service.sweep())
        self.assertEqual(self.listed(), ["one", "two"])
        self.present = True
        self.root.rename(self.root.with_name("elsewhere"))
        self.assertFalse(self.service.sweep())
        self.assertEqual(self.listed(), ["one", "two"])

    def test_a_library_that_goes_away_during_the_sweep_changes_nothing(self):
        self.file.unlink()
        answers = iter((True, False))
        self.service.present = lambda: next(answers)
        self.assertFalse(self.service.sweep())
        self.service.present = lambda: False
        self.assertEqual(self.listed(), ["one", "two"])

    def test_only_an_empty_path_counts_as_gone(self):
        self.file.write_bytes(b"another file, same path")
        (self.directory / "two").unlink()
        (self.directory / "two").symlink_to("nowhere")
        self.assertFalse(self.service.sweep())
        self.directory.rename(self.root / "old")
        self.directory.symlink_to(self.root / "old")  # cannot be followed, so it cannot be judged
        self.assertFalse(self.service.sweep())
        self.assertEqual(self.listed(), ["one", "two"])

    def test_a_submission_refused_as_duplicate_is_tried_again_when_the_file_is_gone(self):
        api = Jobs(self.service.auth, SimpleNamespace(queue=self.q), None, None, cleanup=self.service)
        api._admit = lambda name, data, canary: (201, {"id": self.q.submit(data["url"], submitter=name)})
        with self.assertRaises(Duplicate):
            api._submit("owner", {"url": "show"})
        shutil.rmtree(self.directory)
        status, body = api._submit("owner", {"url": "show"})
        self.assertEqual(status, 201)
        self.assertNotEqual(body["id"], self.job)
        with self.assertRaises(Duplicate):  # the new job holds the source now
            api._submit("owner", {"url": "show"})
