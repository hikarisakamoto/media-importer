import io
import json
import secrets
import unittest
from unittest.mock import Mock, patch

from media_inbox import validation
from media_inbox.aria2 import Driver
from media_inbox.auth import Auth, Request
from media_inbox.inputs import Inputs
from media_inbox.organise import Organiser
from media_inbox.server import Jobs
from test_imports import Fixture
from test_validation import clip

# Invented names from the naming corpus (test_naming cases 12 and 27).
EPISODE = "Velvet.Orchard.Detectives.S01E02.1080p.WEB.h264-QUILLGRP"
EDITION = "Paper.Lantern.Harbor.2019.Extended.Edition.1080p.BluRay"


class ReviewTests(Fixture, unittest.TestCase):
    def setUp(self):
        self.origin = "https://inbox.invalid"
        self.key = secrets.token_bytes(32)
        super().setUp()
        auth = self.api.auth
        password = secrets.token_urlsafe()
        auth.setup(Request(self.origin, restricted_setup=True), password)
        cookie = auth.login(Request(self.origin), password=password).split(";")[0].split("=")[1]
        self.owner = Request(self.origin, cookie=cookie)
        self.device = Request(bearer=auth.issue(self.owner, "phone"))

    def restart(self):
        super().restart()
        self.worker = Organiser(self.imports)
        self.api = Jobs(Auth(self.q, self.origin, self.key), Inputs(self.q, self.root / "key"),
                        None, self.settings, organiser=self.worker)

    def post(self, action, data, status, who=None):
        body = json.dumps(data).encode()
        code, result = self.api.handle(who or self.owner, "POST", f"/api/v1/jobs/{self.jid}/{action}",
                                       io.BytesIO(body), len(body))
        self.assertEqual(code, status, result)
        return result

    def test_owner_disposition_binds_one_file_and_expires(self):
        self.complete("run.exe")
        self.post("inspect", {}, 403, self.device)

        def token(name):
            code, body = self.api.handle(self.owner, "POST", f"/api/v1/jobs/{self.jid}/inspect")
            self.assertEqual(code, 200)
            return {"confirm": next(i["confirm"] for i in body["items"] if i["name"] == name)}

        cap = token("run.exe")
        self.post("discard", cap, 403, self.device)
        self.clock += 61
        self.post("discard", cap, 409)
        cap = token("run.exe")
        folder = self.root / "quarantine" / self.jid
        (folder / "run.exe").write_bytes(b"replacement")
        self.post("discard", cap, 409)
        self.post("discard", token("run.exe"), 200)
        self.assertEqual([p.name for p in folder.iterdir()], ["media.mkv"])
        self.post("discard", cap, 409)
        self.post("discard", token("media.mkv"), 200)
        self.assertEqual(self.q.get(self.jid)["state"], "cancelled")

    def complete(self, *extras, unknown=False, name="media.mkv", category=None, label=None, **video):
        self.jid = self.q.submit(f"fixture {name} {label}", submitter="owner")
        self.q.transition(self.jid, "resolving")
        if label is not None:   # as the provider adapter records the catalogue's file label
            with self.q._write() as db:
                db.execute("UPDATE jobs SET provider='torbox', title_hint=? WHERE id=?", (label, self.jid))
        if category:
            with self.q._write() as db:
                db.execute("UPDATE jobs SET category_hint=? WHERE id=?", (category, self.jid))
        directory = self.root / "incoming" / self.jid
        directory.mkdir()
        path = directory / name
        clip(path, **video)
        if unknown:
            path = path.rename(directory / "media.unknown")
        for extra in extras:
            (directory / extra).write_bytes(b"fixture")
        size = path.stat().st_size
        gid = self.q.prepare_dispatch(self.jid, size, name=path.name)
        self.q.reconcile(self.jid, gid, found=True)
        rpc = Mock()
        rpc.snapshot.return_value = {gid: dict(status="complete", dir="/downloads/" + self.jid,
                                               completedLength=size, totalLength=size)}
        driver = Driver(self.q, rpc, storage=self.imports.storage, incoming=directory.parent,
                        clock=self.q.clock, gate=lambda *_: True)
        for _ in range(2):
            driver.poll()
            self.clock += 6
        self.assertEqual(self.q.get(self.jid)["state"], "verifying")
        self.worker.tick()

    def test_auto_single_movie_survives_restart_without_title(self):
        self.worker.auto = True
        self.complete()
        job = self.q.get(self.jid)
        self.assertEqual(job["bytes_done"], job["expected_size"])
        self.restart()
        self.worker.tick()
        self.worker.tick()
        self.assertEqual(self.q.get(self.jid)["state"], "imported")
        self.assertEqual([p.stem for p in self.temp.rglob("*.mkv")], ["Watch Later " + self.jid[-8:]])

    def shown(self, who=None):
        """The job in the list and by itself: both must tell the same about its decision."""
        code, body = self.api.handle(who or self.owner, "GET", "/api/v1/jobs/" + self.jid)
        self.assertEqual(code, 200)
        code, listed = self.api.handle(who or self.owner, "GET", "/api/v1/jobs")
        self.assertEqual(code, 200)
        self.assertEqual([job["decided"] for job in listed["jobs"] if job["id"] == self.jid], [body["decided"]])
        self.assertNotIn("review_action", body)
        return body["state"], body["decided"]

    def inspect(self):
        return self.api.handle(self.owner, "POST", f"/api/v1/jobs/{self.jid}/inspect")[0]

    def test_a_job_accepted_by_the_inbox_is_shown_as_decided_until_it_is_placed(self):
        self.worker.auto = True
        self.complete(label="North Wind 2012")
        self.assertEqual(self.q.get(self.jid)["review_reason"], "confirmation-required")
        self.assertEqual(self.shown(), ("review", True))
        self.assertEqual(self.shown(self.device), ("review", True))
        self.assertEqual(self.inspect(), 409)  # so the page offers no Inspect
        self.worker.tick()
        self.assertEqual(self.shown(), ("organising", False))
        self.worker.tick()
        self.assertEqual(self.shown(), ("imported", False))

    def test_a_job_is_decided_from_the_owners_word_until_it_is_carried_out(self):
        self.complete()
        self.assertEqual(self.shown(), ("review", False))
        self.assertEqual(self.inspect(), 200)
        self.post("fix", {"title": "North Wind", "year": 2012}, 202)
        self.assertEqual(self.shown(), ("review", True))
        self.assertEqual(self.inspect(), 409)
        # The file changed after the decision: the job waits for the owner again and can be inspected.
        path = self.root / "review" / self.jid / "media.mkv"
        copy = path.with_name("copy.mkv")
        copy.write_bytes(path.read_bytes())
        copy.replace(path)
        self.worker.tick()
        self.assertEqual(self.q.get(self.jid)["review_reason"], "changed")
        self.assertEqual(self.shown(), ("review", False))
        self.assertEqual(self.inspect(), 200)

    def test_a_released_quarantine_is_decided_until_it_is_scanned(self):
        self.complete("run.exe")
        self.assertEqual(self.shown(), ("quarantine", False))
        self.post("release", {}, 202)
        self.assertEqual(self.shown(), ("quarantine", True))
        self.assertEqual(self.inspect(), 409)
        self.worker.tick()
        self.assertEqual(self.shown(), ("quarantine", False))
        self.assertEqual(self.inspect(), 200)

    def test_auto_keeps_a_recognisable_name_from_the_provider_label(self):
        self.worker.auto = True
        self.complete(label="Paper Lantern Harbor [2019] {Remux}: Director's Cut!")
        self.worker.tick()
        self.worker.tick()
        self.assertEqual(self.q.get(self.jid)["state"], "imported")
        title = "Paper Lantern Harbor (2019) (Remux) - Director's Cut"
        self.assertEqual([str(p.relative_to(self.temp)) for p in self.temp.rglob("*.mkv")],
                         [f"{title}/{title}.mkv"])

    def placed(self):
        return sorted(str(p.relative_to(self.temp)) for p in self.temp.rglob("*.mkv"))

    def test_auto_gives_a_clear_label_its_short_name(self):
        self.worker.auto = True
        for label, target in (
                ("Paper.Lantern.Harbor.S01E07.The.Long.Tide.1080p.WEB-DL.H.264-GRP",
                 "Paper Lantern Harbor/Season 01/Paper Lantern Harbor S01E07.mkv"),
                ("North Wind: The Quiet Shore 2012 2160p BDRip HEVC",
                 "North Wind - The Quiet Shore (2012)/North Wind - The Quiet Shore (2012).mkv")):
            with self.subTest(label=label):
                before = self.placed()
                self.complete(label=label, seconds=4 + len(before))
                self.restart()  # the decision is stored: the short name survives a restart
                self.worker.tick()
                self.worker.tick()
                self.assertEqual(self.q.get(self.jid)["state"], "imported")
                self.assertEqual(self.placed(), sorted(before + [target]))
                self.assertEqual(self.api.handle(self.owner, "GET", "/api/v1/jobs/" + self.jid)[1]["title"],
                                 target.split("/")[-1][:-4])
                self.worker.auto = True

    def test_auto_holds_a_second_version_of_the_same_episode(self):
        self.worker.auto = True
        self.complete(label="Paper.Lantern.Harbor.S01E07.1080p")
        self.worker.tick()
        self.worker.tick()
        before = self.placed()
        self.complete(label="Paper.Lantern.Harbor.S01E07.2160p", seconds=8)
        for _ in range(3):
            self.worker.tick()
        job = self.q.get(self.jid)
        self.assertEqual((job["state"], job["review_reason"]), ("review", "alternate-version"))
        self.assertEqual(self.shown(), ("review", False))
        self.assertEqual(self.placed(), before)
        # The owner can keep both, under a title that tells them apart.
        self.post("fix", {"title": "Paper Lantern Harbor S01E07 2160p"}, 202)
        for _ in range(3):
            self.worker.tick()
        self.assertEqual(self.q.get(self.jid)["state"], "imported")
        self.assertEqual(len(self.placed()), 2)

    def test_auto_falls_back_when_nothing_of_the_label_is_left(self):
        self.worker.auto = True
        self.complete(label="[!!!] :: {???}")
        self.worker.tick()
        self.worker.tick()
        self.assertEqual([p.stem for p in self.temp.rglob("*.mkv")], ["Watch Later " + self.jid[-8:]])

    def test_auto_does_not_release_quarantine(self):
        self.worker.auto = True
        self.complete("run.exe")
        self.worker.tick()
        self.assertEqual(self.q.get(self.jid)["state"], "quarantine")
        self.assertFalse(list(self.temp.iterdir()))

    def test_extensionless_video_cannot_be_retyped_by_title(self):
        self.worker.auto = True
        self.complete(unknown=True)
        self.assertEqual(self.q.get(self.jid)["review_reason"], "no-video")
        self.post("fix", {"title": "North Wind"}, 422)
        self.post("fix", {"confirm": True}, 422)
        self.assertIsNone(self.q.get(self.jid)["review_action"])
        code, body = self.api.handle(self.owner, "POST", f"/api/v1/jobs/{self.jid}/inspect")
        self.assertEqual(code, 200)
        item, = body["items"]
        self.assertEqual(item["name"], "media.unknown")
        self.post("discard", {"confirm": item["confirm"]}, 200)
        self.assertEqual(self.q.get(self.jid)["state"], "cancelled")

    def test_owner_correction_survives_restart(self):
        self.complete("media.en.srt")
        self.assertEqual(self.q.get(self.jid)["review_reason"], "title")
        self.assertTrue((self.root / "review" / self.jid / "media.mkv").exists())
        fix = {"title": "North Wind", "year": 2012}
        self.post("fix", fix, 403, self.device)
        for invalid in ({"title": "../library"}, {"title": "Name", "season": True, "episode": 1},
                        {"title": "Name", "path": "permanent"}, {"confirm": 1}):
            self.post("fix", invalid, 422)
        self.worker.tick()
        self.assertFalse(list(self.temp.iterdir()))
        self.post("fix", fix, 202)
        self.restart()
        self.post("fix", fix, 202)
        self.worker.tick()
        self.worker.tick()
        self.post("fix", fix, 200)
        with self.q._connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE to_state='imported'").fetchone()[0], 1)
        self.assertEqual(sorted(p.name for p in (self.temp / "North Wind (2012)").iterdir()),
                         ["North Wind (2012).en.srt", "North Wind (2012).mkv"])

    def held(self, jid):
        job = self.q.get(jid)
        return job["state"], job["review_reason"], job["review_action"]

    def library(self):
        return sorted(str(p.relative_to(self.temp)) for p in self.temp.rglob("*") if p.is_file())

    def test_episode_with_subtitles_and_ambiguous_name_wait_for_owner(self):
        # Five minutes at five frames a second: long enough for the series floor, quick to make.
        self.complete(EPISODE + ".en.srt", EPISODE + ".PT.Forced.srt", name=EPISODE + ".mkv",
                      category="series", seconds=301, source="testsrc2=size=160x90:rate=5")
        episode = self.jid
        self.complete(EDITION + ".en.srt", name=EDITION + ".mkv", source="testsrc2=size=128x90:rate=25")
        edition = self.jid
        waiting = {episode: ("review", "confirmation-required", None), edition: ("review", "ambiguous", None)}

        def nothing_moves():
            for _ in range(3):
                self.worker.tick()
            for jid, expected in waiting.items():
                self.assertEqual(self.held(jid), expected)
                self.assertTrue(any((self.root / "review" / jid).iterdir()))

        # Neither job reaches the library by itself, before or after a restart.
        nothing_moves()
        self.restart()
        nothing_moves()
        self.assertEqual(self.library(), [])

        # The episode: only the owner accepts the proposed names, and a film title does not fit it.
        self.jid = episode
        self.post("fix", {"confirm": True}, 403, self.device)
        self.post("fix", {"title": "Velvet Orchard Detectives", "year": 2019}, 422)
        self.assertEqual(self.held(episode), waiting[episode])
        self.post("fix", {"confirm": True}, 202)
        self.restart()
        self.assertEqual(self.library(), [])
        self.worker.tick()
        self.worker.tick()
        self.post("fix", {"confirm": True}, 200)
        show = "Velvet Orchard Detectives/Season 01/Velvet Orchard Detectives S01E02"
        placed = [show + ".en.srt", show + ".mkv", show + ".pt.forced.srt"]
        self.assertEqual(self.library(), placed)
        self.assertFalse(list((self.root / "review" / episode).iterdir()))
        del waiting[episode]
        nothing_moves()

        # The edition: accepting is not enough for an ambiguous name; the owner has to name it.
        self.jid = edition
        self.post("fix", {"confirm": True}, 202)
        self.restart()
        nothing_moves()
        self.assertEqual(self.library(), placed)
        fix = {"title": "Paper Lantern Harbor", "year": 2019}
        self.post("fix", fix, 403, self.device)
        self.post("fix", fix, 202)
        self.restart()
        self.post("fix", fix, 202)
        self.worker.tick()
        self.worker.tick()
        self.post("fix", fix, 200)
        film = "Paper Lantern Harbor (2019)/Paper Lantern Harbor (2019)"
        self.assertEqual(self.library(), [film + ".en.srt", film + ".mkv"] + placed)
        self.assertEqual([self.q.get(jid)["state"] for jid in (episode, edition)], ["imported"] * 2)
        with self.q._connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE to_state='imported'").fetchone()[0], 2)

    def hold(self, reason="tail"):
        """A finished single video that the probes hold for `reason`."""
        with self.probes(reason):
            self.complete(label="North Wind 2012")
        self.assertEqual(self.held(self.jid), ("review", reason, None))

    def probes(self, reason):
        return patch.object(validation, "_check", lambda *args: validation.Validation(reason))

    def test_a_second_look_adds_a_file_that_now_passes(self):
        self.worker.auto = True
        self.hold()
        self.post("recheck", {}, 202, self.device)
        self.post("recheck", {}, 202, self.device)               # pressed twice: still one look
        self.assertEqual(self.shown(self.device), ("review", True))
        self.restart()
        self.worker.auto = True
        for _ in range(3):
            self.worker.tick()
        self.assertEqual(self.q.get(self.jid)["state"], "imported")
        self.assertEqual(self.library(), ["North Wind (2012)/North Wind (2012).mkv"])
        self.post("recheck", {}, 409, self.device)

    def test_a_second_look_that_fails_holds_the_file_again(self):
        self.worker.auto = True
        self.hold()
        self.post("recheck", {}, 202)
        with self.probes("tail"):
            self.worker.tick()
        self.assertEqual(self.held(self.jid), ("review", "tail", None))
        self.assertEqual(self.library(), [])

    def test_a_second_look_waits_for_the_owner_where_the_inbox_accepts_nothing_by_itself(self):
        self.hold()
        self.post("recheck", {}, 202, self.device)
        self.worker.tick()
        self.assertEqual(self.held(self.jid), ("review", "title", None))

    def test_a_second_look_is_refused_where_it_changes_nothing(self):
        self.complete()
        self.assertEqual(self.held(self.jid), ("review", "title", None))
        self.post("recheck", {}, 409)
        self.complete("run.exe", name="other.mkv")
        self.post("recheck", {}, 409)                            # quarantine

    def test_a_second_look_takes_no_title(self):
        self.hold()
        self.post("recheck", {"title": "North Wind"}, 422)
        self.assertEqual(self.held(self.jid), ("review", "tail", None))

    def test_the_owner_alone_adds_a_doubtful_file_anyway(self):
        self.hold()
        fix = {"title": "North Wind", "year": 2012, "anyway": "tail"}
        self.post("fix", fix, 403, self.device)
        for invalid in ({"anyway": "tail"}, {"confirm": True, "anyway": "tail"}, fix | {"anyway": True},
                        fix | {"anyway": "probe"}, fix | {"anyway": "size"}, fix | {"anyway": ["tail"]}):
            self.post("fix", invalid, 422)
        self.post("fix", fix | {"anyway": "head"}, 409)          # not the reason the file is held for
        with self.probes("tail"):
            self.post("fix", {"title": "North Wind"}, 202)       # a title alone does not waive the check
            self.worker.tick()
            self.assertEqual(self.held(self.jid), ("review", "tail", None))
            self.post("fix", fix, 202)
            self.restart()
            self.worker.tick()
            self.worker.tick()
        self.assertEqual(self.library(), ["North Wind (2012)/North Wind (2012).mkv"])

    def test_anyway_waives_one_reason_alone(self):
        self.hold()
        fix = {"title": "North Wind", "anyway": "tail"}
        self.post("fix", fix, 202)
        with self.probes("head"):
            self.worker.tick()
        self.assertEqual(self.held(self.jid), ("review", "head", None))
        self.assertEqual(self.library(), [])

    def test_anyway_does_not_cover_a_file_that_changed(self):
        self.hold()
        path = self.root / "review" / self.jid / "media.mkv"
        path.write_bytes(path.read_bytes()[:-1] + b"x")
        self.post("fix", {"title": "North Wind", "anyway": "tail"}, 202)
        with self.probes("tail"):
            self.worker.tick()
        self.assertEqual(self.held(self.jid), ("review", "changed", None))
        self.assertEqual(self.library(), [])

    def test_quarantine_cannot_be_bypassed(self):
        self.complete("run.exe")
        self.post("release", {}, 403, self.device)
        self.post("release", {}, 202)
        self.worker.tick()
        self.assertEqual(self.q.get(self.jid)["state"], "quarantine")
        self.post("fix", {"title": "Name"}, 409)
        (self.root / "quarantine" / self.jid / "run.exe").unlink()
        self.post("release", {}, 202)
        self.worker.tick()
        self.assertEqual(self.q.get(self.jid)["state"], "review")
        self.assertFalse(list(self.temp.iterdir()))

    def test_changed_review_needs_new_confirmation(self):
        self.complete()
        clip(self.root / "review" / self.jid / "media.mkv", source="testsrc2=size=128x90:rate=25")
        self.post("fix", {"title": "North Wind"}, 202)
        self.worker.tick()
        self.assertEqual(self.q.get(self.jid)["state"], "review")
        self.assertFalse(list(self.temp.iterdir()))

    def test_move_before_commit_and_maintenance(self):
        from media_inbox import organise
        move = organise._move

        def power_loss(*args):
            move(*args)
            raise SystemExit

        with patch.object(organise, "_move", power_loss), self.assertRaises(SystemExit):
            self.complete()
        self.restart()
        self.worker.tick()
        self.assertEqual(self.q.get(self.jid)["state"], "review")
        with self.q._write() as db:
            db.execute("UPDATE jobs SET category_hint='series' WHERE id=?", (self.jid,))
        self.post("fix", {"title": "North Wind", "year": 2012}, 422)
        # A four-second fixture can pass generic video validation, not the series duration floor.
        with self.q._write() as db:
            db.execute("UPDATE jobs SET category_hint='video' WHERE id=?", (self.jid,))
        self.q.maintenance("pause")
        self.post("fix", {"title": "North Wind", "season": 1, "episode": 2}, 202)
        self.worker.tick()
        self.assertEqual(self.q.get(self.jid)["state"], "review")
        self.q.maintenance("resume")
        self.worker.tick()
        self.worker.tick()
        self.assertTrue((self.temp / "North Wind/Season 01/North Wind S01E02.mkv").exists())


class Labels(unittest.TestCase):
    """A provider's label becomes a title that every path rule accepts, or no title at all."""

    HOSTILE = ["../../etc/passwd", "..", ".", "...", "/", "a/../b", "..\\..\\windows", "C:\\x", "~root",
               "nul\x00byte", "esc\x1b[31mred\x07", "tab\tnew\nline\r", "\u202eevil\u200b\ufeffname",
               "x" * 300, "word " * 80, "名" * 300, "e\u0301" * 200, " .hidden. ", "-rf --", "$(id) `id`",
               "a\ud800b", "\uff0e\uff0e\uff0fetc", "Ｆｕｌｌ\u3000Ｗｉｄｔｈ", "", "   ", "()[]{}<>", "!!!"]

    def test_examples(self):
        from media_inbox.organise import _label
        for text, title in (("Some.Movie.2010.1080p.BluRay.x264-GRP", "Some.Movie.2010.1080p.BluRay.x264-GRP"),
                            ("Show [1080p] {WEB}", "Show (1080p) (WEB)"),
                            ("Star Trek: The Motion Picture", "Star Trek - The Motion Picture"),
                            ("Wow! Such Film?", "Wow Such Film"),
                            ("../../etc/passwd", "etc passwd"),
                            ("Amélie 東京物語 Ünïcödé", "Amélie 東京物語 Ünïcödé"),
                            ("Ｆｕｌｌ\u3000Ｗｉｄｔｈ", "Full Width"),
                            ("esc\x1b[31mred\x07", "esc (31mred"),
                            ("word " * 80, " ".join(["word"] * 23) + " word"),
                            ("x" * 300, "x" * 120)):
            with self.subTest(text=text):
                self.assertEqual(_label(text), title)
        for empty in ("", "   ", "....", "()[]{}<>", "!!!", ":::", "\x00\x01", "\u200b", None, 42):
            with self.subTest(empty=empty):
                self.assertIsNone(_label(empty))

    def test_the_automatic_form_is_always_one_the_form_accepts(self):
        from media_inbox import inventory, naming
        from media_inbox.organise import _automatic, _fix, _targets
        self.assertEqual(_automatic("[GRP] Paper Lantern S02E03 [1080p]", None),
                         {"title": "Paper Lantern", "season": 2, "episode": 3})
        # An episode submitted as a movie contradicts itself: it keeps its label.
        self.assertEqual(_automatic("Paper.Lantern.S02E03", "movie"), {"title": "Paper.Lantern.S02E03"})
        self.assertEqual(_automatic("North.Wind.2012", "movie"), {"title": "North Wind", "year": 2012})
        marks = ("", " S01E02", " 2012", ".S99E999.", " (2012) ", " S00E00", " S01E02-E03")
        for text in self.HOSTILE + ["x" * 110, "名" * 50]:
            for mark in marks:
                with self.subTest(text=text[:40], mark=mark):
                    fix = _automatic(text + mark, None)
                    if fix is None:
                        continue
                    self.assertEqual(_fix(fix), fix)
                    entry = inventory.Entry(("media.m2ts",), "media.m2ts", "video", None, 1, 1, 1)
                    plan = _targets([entry], fix)
                    self.assertIsNone(plan.reason)
                    for part in plan.paths["media.m2ts"].split("/"):
                        self.assertEqual(part, inventory.sanitise(part))
                        self.assertLessEqual(len(part.encode()), naming.NAME_BYTES)

    def test_every_title_passes_the_path_rules(self):
        from media_inbox import inventory, naming, placement
        from media_inbox.imports import File, _duplicate
        from media_inbox.organise import _fix, _label, _targets
        for text in self.HOSTILE + [c * 3 for c in map(chr, range(0, 0x3000, 7))]:
            with self.subTest(text=text[:40]):
                title = _label(text)
                if title is None:
                    continue
                self.assertEqual(_fix({"title": title}), {"title": title})
                self.assertTrue(1 <= len(title) <= 120 and len(title.encode()) <= 170)
                self.assertNotIn("..", title)
                self.assertFalse(set(title) & set("/\\:\x00"))
                entry = inventory.Entry(("media.m2ts",), "media.m2ts", "video", None, 1, 1, 1)
                plan = _targets([entry], {"title": title})
                self.assertIsNone(plan.reason)
                target = plan.paths["media.m2ts"]
                self.assertEqual(target, f"{title}/{title}.m2ts")
                placement._parts(target)
                for part in target.split("/"):
                    self.assertEqual(part, inventory.sanitise(part))
                    self.assertLessEqual(len(part.encode()), naming.NAME_BYTES)
                self.assertIsNone(_duplicate(_NoRows(), "job", [File("media.m2ts", target, "video", 1, "p", "d", 1, 1)]))


class _NoRows:
    def execute(self, *_):
        return []
