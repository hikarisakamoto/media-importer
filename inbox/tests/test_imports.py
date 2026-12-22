import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from media_inbox.cleanup import Cleanup
from media_inbox.db import Conflict, Queue
from media_inbox.imports import File, Imports, partial
from media_inbox.library import Library, MARKER
from media_inbox.storage import Storage


class Fixture:
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.temp = self.root / "library/temporary"
        self.marker = self.temp.parent / MARKER
        self.clock = 100
        self.settings = SimpleNamespace(max_job_gib=120, downloads_max_gib=150, min_free_gib=200,
                                        library_id=uuid4(), library_soft_gib=350)
        for path in ("incoming", "review", "quarantine", "library/temporary", "library/.importing"):
            (self.root / path).mkdir(parents=True)
        self.marker.write_text(f"library_id={self.settings.library_id}\n")
        self.restart()

    def restart(self):
        self.q = Queue(self.root / "db", clock=lambda: self.clock)
        library = Library(self.q, self.settings, self.temp.parent, self.root)
        library.floor = 0
        storage = Storage(self.q, self.settings, self.root)
        storage.floor = 0
        cleanup = Cleanup(SimpleNamespace(queue=self.q), lambda *_: False, root=self.temp)
        self.imports = Imports(storage, library, cleanup)

    def job(self):
        jid = self.q.submit(str(uuid4()), submitter="owner")
        self.q.transition(jid, "resolving")
        self.q.transition(jid, "review")
        (self.root / "review" / jid).mkdir()
        return jid

    def file(self, jid, name="film.mkv", data=b"feature", role="video"):
        path = self.root / "review" / jid / name
        path.write_bytes(data)
        with path.open("rb") as f:
            sample = partial(f.fileno(), len(data))
        return File(name, "Watch/" + name, role, len(data), sample, hashlib.sha256(data).hexdigest(),
                    path.stat().st_dev, path.stat().st_ino)


class ImportTests(Fixture, unittest.TestCase):
    def test_exact_alternate_and_same_sample_different_full(self):
        from dataclasses import replace
        jid = self.job()
        film = self.file(jid)
        self.imports.confirm(jid, [film])
        self.imports.run(jid)
        self.assertEqual(self.q.get(jid)["state"], "imported")
        other = self.job()
        self.assertEqual(self.imports.confirm(other, [self.file(other, "other.mkv")]), "duplicate")
        new = self.file(other, data=b"edition")
        self.assertEqual(self.imports.confirm(other, [new]), "alternate-version")
        self.assertIsNone(self.imports.confirm(other, [replace(new, target="Watch/new.mkv", partial=film.partial)]))
        self.imports.run(other)
        self.assertEqual((self.temp / film.target).read_bytes(), b"feature")
        self.assertEqual((self.temp / "Watch/new.mkv").read_bytes(), b"edition")

    def test_missing_library_then_partial_pack_restart(self):
        jid = self.job()
        pack = [self.file(jid), self.file(jid, "film.en.srt", b"text", "subtitle"),
                self.file(jid, "film.fr.srt", b"texte", "subtitle")]
        self.imports.confirm(jid, pack)
        self.marker.write_text("wrong")
        self.imports.run(jid)
        self.assertEqual(self.q.get(jid)["state"], "waiting-library")
        self.assertFalse(list(self.temp.iterdir()))
        with self.assertRaises(Conflict):
            self.q.request_control(jid, "cancel")
        self.marker.write_text(f"library_id={self.settings.library_id}\n")
        self.clock += 600
        from media_inbox.placement import place

        def crash(*args, **kwargs):
            place(*args, **kwargs)
            raise SystemExit

        with patch("media_inbox.placement.place", crash), self.assertRaises(SystemExit):
            self.imports.run(jid)
        self.assertEqual(len(list((self.temp / "Watch").iterdir())), 1)
        self.restart()
        self.imports.run(jid)
        self.imports.run(jid)
        with self.q._connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM temporary_files").fetchone()[0], 3)
            self.assertEqual(db.execute("SELECT count(*) FROM events WHERE to_state='imported'").fetchone()[0], 1)
        self.assertFalse(list((self.root / "review" / jid).iterdir()))

    def test_only_video_and_subtitle_roles_are_placed(self):
        jid = self.job()
        for role in ("extra", "sample", "info"):
            with self.subTest(role=role), self.assertRaises(Conflict):
                self.imports.confirm(jid, [self.file(jid), self.file(jid, "trailer.mp4", b"trailer", role)])
        self.assertEqual(self.q.get(jid)["state"], "review")

    def test_external_target_race(self):
        jid = self.job()
        film = self.file(jid)
        self.imports.confirm(jid, [film])
        existing = self.temp / film.target
        existing.parent.mkdir()
        existing.write_bytes(b"permanent")
        self.imports.run(jid)
        self.assertEqual(existing.read_bytes(), b"permanent")
        self.assertEqual(self.q.get(jid)["state"], "review")
        self.assertEqual((self.root / "review" / jid / film.source).read_bytes(), b"feature")

    def test_restart_after_link_before_unlink(self):
        jid = self.job()
        film = self.file(jid)
        self.imports.confirm(jid, [film])
        from media_inbox.placement import _link

        def crash(*args):
            _link(*args)
            raise SystemExit

        with patch("media_inbox.placement._link", crash), self.assertRaises(SystemExit):
            self.imports.run(jid)
        self.assertEqual((self.temp / film.target).stat().st_nlink, 2)
        self.restart()
        self.imports.run(jid)
        self.assertEqual(self.q.get(jid)["state"], "imported")
        self.assertEqual((self.temp / film.target).stat().st_nlink, 1)
