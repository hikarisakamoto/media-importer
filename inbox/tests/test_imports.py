import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from media_inbox.cleanup import Cleanup
from media_inbox.db import Conflict, Duplicate, Queue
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


class StuckPlacement(Fixture, unittest.TestCase):
    """A placement that keeps failing has an exit unless it is a storage fault or something was placed."""

    def confirmed(self):
        jid = self.job()
        film = self.file(jid)
        with self.q._write() as db:   # as the organiser leaves a reviewed job
            db.execute("UPDATE jobs SET review_snapshot='fixture-snapshot' WHERE id=?", (jid,))
        self.imports.confirm(jid, [film])
        return jid, film

    def tries(self, jid, count):
        for _ in range(count):
            self.imports.run(jid)
            self.clock += 600

    def test_a_source_that_changed_ends_in_review_and_can_be_discarded(self):
        from media_inbox import imports
        from media_inbox.organise import Organiser
        jid, film = self.confirmed()
        (self.root / "review" / jid / film.source).write_bytes(b"changed")   # same size, other bytes
        self.tries(jid, imports.PLACEMENT_TRIES - 1)
        self.assertEqual(self.q.get(jid)["state"], "waiting-library")
        self.restart()                                    # the count is durable
        self.tries(jid, 1)
        row = self.q.get(jid)
        self.assertEqual((row["state"], row["review_reason"]), ("review", "placement-failed"))
        with self.q._connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM files WHERE job_id=?", (jid,)).fetchone()[0], 0)
        self.assertFalse(list(self.temp.iterdir()))
        organiser = Organiser(self.imports)
        [item] = organiser.held(jid)["items"]
        self.assertEqual(organiser.held(jid, item["confirm"]), {"state": "cancelled"})
        self.assertFalse((self.root / "review" / jid).exists() and list((self.root / "review" / jid).iterdir()))

    def test_a_fresh_confirmation_starts_a_new_count(self):
        from media_inbox import imports
        jid, film = self.confirmed()
        source = self.root / "review" / jid / film.source
        source.write_bytes(b"changed")
        self.tries(jid, imports.PLACEMENT_TRIES)
        self.assertEqual(self.q.get(jid)["state"], "review")
        self.imports.confirm(jid, [self.file(jid, data=b"changed")])
        self.tries(jid, 1)
        self.assertEqual(self.q.get(jid)["state"], "imported")

    def test_storage_faults_keep_retrying(self):
        from media_inbox import imports
        jid, _ = self.confirmed()
        with patch("media_inbox.placement.place", side_effect=OSError(5, "I/O error")):
            self.tries(jid, imports.PLACEMENT_TRIES * 2)
        self.assertEqual(self.q.get(jid)["state"], "waiting-library")
        self.tries(jid, 1)
        self.assertEqual(self.q.get(jid)["state"], "imported")

    def test_a_conflict_after_a_link_was_recorded_keeps_retrying(self):
        from media_inbox import imports
        jid, _ = self.confirmed()
        with self.q._write() as db:
            db.execute("UPDATE files SET state='linking', published_device=1, published_inode=2 WHERE job_id=?",
                       (jid,))
        with patch("media_inbox.placement.place", side_effect=Conflict("Source changed")):
            self.tries(jid, imports.PLACEMENT_TRIES * 2)
        row = self.q.get(jid)
        self.assertEqual((row["state"], row["review_reason"]), ("waiting-library", "placement-held"))


class ForgottenImport(Fixture, unittest.TestCase):
    """The owner removed an imported file by hand and pressed Forget: the same source imports again."""

    SOURCE = "https://files.example.org/forgotten.mkv"

    def imported(self, data=b"feature"):
        jid = self.q.submit(self.SOURCE, submitter="owner")
        self.q.transition(jid, "resolving")
        self.q.transition(jid, "review")
        (self.root / "review" / jid).mkdir()
        film = self.file(jid, data=data)
        self.assertIsNone(self.imports.confirm(jid, [film]))
        self.imports.run(jid)
        self.assertEqual(self.q.get(jid)["state"], "imported")
        return jid, film

    def again(self, data=b"feature", name="film.mkv"):
        jid = self.q.submit(self.SOURCE, submitter="owner")
        self.q.transition(jid, "resolving")
        self.q.transition(jid, "review")
        (self.root / "review" / jid).mkdir()
        return jid, self.file(jid, name, data)

    def records(self):
        with self.q._connection() as db:
            return db.execute("SELECT job_id, relative, removed IS NULL FROM temporary_files "
                              "ORDER BY rowid").fetchall()

    def test_a_removed_file_forgotten_by_the_owner_imports_again(self):
        first, film = self.imported()
        with self.assertRaises(Duplicate):                 # 409 before Forget
            self.q.submit(self.SOURCE, submitter="owner")
        (self.temp / film.target).unlink()                 # removed by other means
        self.q.forget(first)
        second, copy = self.again()
        self.assertIsNone(self.imports.confirm(second, [copy]))
        self.imports.run(second)
        self.assertEqual(self.q.get(second)["state"], "imported")
        self.assertEqual((self.temp / film.target).read_bytes(), b"feature")
        # The old record gave its path to the new one; the old job is still imported and listed.
        self.assertEqual([tuple(row) for row in self.records()],
                         [(first, film.target, 0), (second, film.target, 1)])
        self.assertEqual(self.q.get(first)["state"], "imported")

    def test_a_forgotten_file_still_in_the_library_is_a_duplicate(self):
        first, _ = self.imported()
        self.q.forget(first)
        second, copy = self.again()
        self.assertEqual(self.imports.confirm(second, [copy]), "duplicate")
        edition = self.file(second, data=b"edition")      # other content for the same name
        self.assertEqual(self.imports.confirm(second, [edition]), "alternate-version")
        self.assertEqual(self.q.get(second)["state"], "review")

    def test_another_file_at_the_forgotten_path_still_blocks_placement(self):
        first, film = self.imported()
        target = self.temp / film.target
        target.unlink()
        target.write_bytes(b"the owner's own")             # not the file the inbox placed
        # A file system may give the new file the deleted one's inode number: make the record say so.
        with self.q._write() as db:
            db.execute("UPDATE temporary_files SET device=?, inode=? WHERE job_id=?",
                       (target.stat().st_dev, target.stat().st_ino, first))
        self.q.forget(first)
        second, copy = self.again()
        self.assertIsNone(self.imports.confirm(second, [copy]))
        self.imports.run(second)
        row = self.q.get(second)
        self.assertEqual((row["state"], row["review_reason"]), ("review", "alternate-version"))
        self.assertEqual(target.read_bytes(), b"the owner's own")
        self.assertEqual([tuple(r) for r in self.records()], [(first, film.target, 1)])

    def test_a_record_that_is_not_forgotten_still_counts_when_its_file_is_gone(self):
        first, film = self.imported()
        (self.temp / film.target).unlink()
        with self.q._write() as db:                        # as if the same file came from another source
            db.execute("UPDATE jobs SET input_sha256='other' WHERE id=?", (first,))
        second, copy = self.again()
        self.assertEqual(self.imports.confirm(second, [copy]), "duplicate")
