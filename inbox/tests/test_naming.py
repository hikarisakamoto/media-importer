"""Synthetic Watch Later naming cases. Every title, group and path below is invented. Raw inputs
(INPUTS) and labels (EXPECTED) are kept apart and joined by case number.

Contract under test: `media_inbox.naming.plan(paths)` takes the raw job-relative paths of the videos and
sidecars of one job and returns a Plan. Success: `reason is None` and `paths` maps every input to
its Watch Later target. Review: `reason` is a non-empty string and `paths` is empty. Planning
never touches the filesystem and never imports anything by itself.
"""

import os
import tempfile
import unicodedata
import unittest

try:
    import guessit  # noqa: F401  (the planner's parser; installed in the inbox image)
except ImportError:
    guessit = None

naming = None
if guessit is not None:
    from media_inbox import naming

REVIEW = "review"

# Raw inputs: case number -> the job's relative paths, exactly as inventoried.
INPUTS = {
    # Films with a year, release tags dropped
    1: ["Paper.Lantern.Harbor.2019.1080p.BluRay.x264-QUILLGRP.mkv"],
    2: ["Velvet Orchard (2021)/Velvet.Orchard.2021.720p.WEB-DL.AAC.H264-QUILLGRP.mkv"],
    3: ["Tin Kite Expedition (2015).mp4"],
    # Films without a year
    4: ["Copper Meadow Lighthouse.mp4"],
    5: ["Marble.Owl.Railway.1080p.WEB-DL.mkv"],
    # Source title language and script preserved
    6: ["Château Brumeux (2012).mkv"],
    7: ["Montaña Plateada (2010).mkv"],
    8: ["Медный Маяк (2014).mkv"],
    9: ["灯台の庭 (2016).mkv"],
    # Film with sidecars: exact stem plus optional language, forced and SDH, kept lower case
    10: ["Paper.Lantern.Harbor.2019.1080p.mkv",
         "Paper.Lantern.Harbor.2019.1080p.srt",
         "Paper.Lantern.Harbor.2019.1080p.en.srt",
         "Paper.Lantern.Harbor.2019.1080p.EN.Forced.srt",
         "Paper.Lantern.Harbor.2019.1080p.fr.sdh.srt",
         "Paper.Lantern.Harbor.2019.1080p.ja.ass"],
    11: ["Tin Kite Expedition (2015)/Tin.Kite.Expedition.2015.720p.mkv",
         "Tin Kite Expedition (2015)/Tin.Kite.Expedition.2015.720p.idx",
         "Tin Kite Expedition (2015)/Tin.Kite.Expedition.2015.720p.sub",
         "Tin Kite Expedition (2015)/Tin.Kite.Expedition.2015.720p.de.vtt"],
    # Single episodes
    12: ["Velvet.Orchard.Detectives.S01E02.1080p.WEB.h264-QUILLGRP.mkv"],
    13: ["Velvet.Orchard.Detectives.S01E05.The.Missing.Teapot.720p.WEB.mkv"],
    14: ["Glass.Kettle.Society.S10E11.720p.HDTV.x264-QUILLGRP.mkv"],
    15: ["[Lumenworks] Starlit Kettle Brigade - S01E03 [1080p].mkv",
         "[Lumenworks] Starlit Kettle Brigade - S01E03 [1080p].ja.ass"],
    # Consecutive multi-episode files
    16: ["Glass.Kettle.Society.S02E03E04.720p.WEB.mkv"],
    17: ["Glass.Kettle.Society.S02E05-E06.720p.WEB.mkv"],
    # Same-show pack with sidecars
    18: ["Glass Kettle Society S01/Glass.Kettle.Society.S01E01.720p.WEB.mkv",
         "Glass Kettle Society S01/Glass.Kettle.Society.S01E01.720p.WEB.en.srt",
         "Glass Kettle Society S01/Glass.Kettle.Society.S01E02.720p.WEB.mkv",
         "Glass Kettle Society S01/Glass.Kettle.Society.S01E02.720p.WEB.en.forced.srt",
         "Glass Kettle Society S01/Glass.Kettle.Society.S01E03.720p.WEB.mkv"],
    19: ["Velvet.Orchard.Detectives.S02E01.1080p.WEB.mkv",
         "Velvet.Orchard.Detectives.S02E02.1080p.WEB.mkv"],

    # --- Review: ambiguous years
    20: ["Copper.Meadow.1987.2004.1080p.mkv"],
    21: ["Velvet Orchard (2021)/Velvet.Orchard.2020.720p.mkv"],
    # Review: absolute numbering and episodes without a season
    22: ["[Lumenworks] Starlit Kettle Brigade - 137 [1080p].mkv"],
    23: ["Starlit Kettle Brigade - 012 [720p].mkv"],
    24: ["Velvet.Orchard.Detectives.E05.720p.mkv"],
    # Review: non-consecutive multi-episode
    25: ["Glass.Kettle.Society.S02E01E03.720p.WEB.mkv"],
    # Review: editions
    26: ["Paper.Lantern.Harbor.2019.Directors.Cut.1080p.BluRay.mkv"],
    27: ["Paper.Lantern.Harbor.2019.Extended.Edition.1080p.BluRay.mkv"],
    28: ["Paper.Lantern.Harbor.2019.Remastered.1080p.BluRay.mkv"],
    # Review: extras and samples, alone or beside the main file
    29: ["Paper Lantern Harbor (2019)/Paper.Lantern.Harbor.2019.1080p.mkv",
         "Paper Lantern Harbor (2019)/Extras/Behind.the.Lanterns.mkv"],
    30: ["Paper Lantern Harbor (2019)/Paper.Lantern.Harbor.2019.1080p.mkv",
         "Paper Lantern Harbor (2019)/Featurettes/Lantern.Workshop.mkv"],
    31: ["Paper.Lantern.Harbor.2019.Trailer.1080p.mkv"],
    32: ["Paper.Lantern.Harbor.2019.1080p.sample.mkv"],
    33: ["Paper Lantern Harbor (2019)/Paper.Lantern.Harbor.2019.1080p.mkv",
         "Paper Lantern Harbor (2019)/Sample/paper.lantern.harbor.2019.1080p.mkv"],
    # Review: mixed packs
    34: ["Paper.Lantern.Harbor.2019.1080p.mkv", "Glass.Kettle.Society.S01E01.720p.mkv"],
    35: ["Glass.Kettle.Society.S01E01.720p.mkv", "Velvet.Orchard.Detectives.S01E01.720p.mkv"],
    36: ["Paper.Lantern.Harbor.2019.1080p.mkv", "Tin.Kite.Expedition.2015.1080p.mkv"],
    # Review: collisions
    37: ["Paper.Lantern.Harbor.2019.720p.mkv", "Paper.Lantern.Harbor.2019.1080p.mkv"],
    38: ["Glass.Kettle.Society.S01E01.720p.mkv", "Glass.Kettle.Society.S01E01.1080p.mkv"],
    39: ["Paper.Lantern.Harbor.2019.1080p.mkv", "Paper.Lantern.Harbor.2019.1080p.en.srt",
         "Paper.Lantern.Harbor.2019.1080p.EN.srt"],
    40: ["Glass.Kettle.Society.S02E03E04.720p.mkv", "Glass.Kettle.Society.S02E04.720p.mkv"],
    # Review: sidecars that match no video exactly
    41: ["Paper.Lantern.Harbor.2019.1080p.mkv", "Paper.Lantern.Harbor.2019.720p.en.srt"],
    42: ["Paper.Lantern.Harbor.2019.1080p.mkv", "Paper.Lantern.Harbor.2019.1080p.en.commentary.srt"],
    43: ["Paper.Lantern.Harbor.2019.1080p.en.srt"],
    # Review: no usable title
    44: ["S01E02.720p.mkv"],
    45: ["1080p.WEB-DL.mkv"],
    46: ["....mkv"],
    47: [],
    # Review: unsafe paths
    48: ["../Paper.Lantern.Harbor.2019.1080p.mkv"],
    49: ["/mnt/media/Paper.Lantern.Harbor.2019.1080p.mkv"],
    50: ["Paper Lantern Harbor (2019)/../../Paper.Lantern.Harbor.2019.1080p.mkv"],
    51: ["Paper Lantern Harbor (2019)\\..\\Paper.Lantern.Harbor.2019.1080p.mkv"],
    52: ["Paper.Lantern\x07.Harbor.2019.1080p.mkv"],
    53: ["Paper.Lantern.Harbor.2019.1080p‮vkm.mkv"],
    54: ["Paper.Lantern.Harbor.2019.1080p.mkv\x00.exe"],
    55: [""],
}

# Labels: case number -> REVIEW, or the exact source -> target mapping.
EXPECTED = {
    1: {"Paper.Lantern.Harbor.2019.1080p.BluRay.x264-QUILLGRP.mkv":
        "Paper Lantern Harbor (2019)/Paper Lantern Harbor (2019).mkv"},
    2: {"Velvet Orchard (2021)/Velvet.Orchard.2021.720p.WEB-DL.AAC.H264-QUILLGRP.mkv":
        "Velvet Orchard (2021)/Velvet Orchard (2021).mkv"},
    3: {"Tin Kite Expedition (2015).mp4": "Tin Kite Expedition (2015)/Tin Kite Expedition (2015).mp4"},
    4: {"Copper Meadow Lighthouse.mp4": "Copper Meadow Lighthouse/Copper Meadow Lighthouse.mp4"},
    5: {"Marble.Owl.Railway.1080p.WEB-DL.mkv": "Marble Owl Railway/Marble Owl Railway.mkv"},
    6: {"Château Brumeux (2012).mkv": "Château Brumeux (2012)/Château Brumeux (2012).mkv"},
    7: {"Montaña Plateada (2010).mkv": "Montaña Plateada (2010)/Montaña Plateada (2010).mkv"},
    8: {"Медный Маяк (2014).mkv": "Медный Маяк (2014)/Медный Маяк (2014).mkv"},
    9: {"灯台の庭 (2016).mkv": "灯台の庭 (2016)/灯台の庭 (2016).mkv"},
    10: {
        "Paper.Lantern.Harbor.2019.1080p.mkv": "Paper Lantern Harbor (2019)/Paper Lantern Harbor (2019).mkv",
        "Paper.Lantern.Harbor.2019.1080p.srt": "Paper Lantern Harbor (2019)/Paper Lantern Harbor (2019).srt",
        "Paper.Lantern.Harbor.2019.1080p.en.srt": "Paper Lantern Harbor (2019)/Paper Lantern Harbor (2019).en.srt",
        "Paper.Lantern.Harbor.2019.1080p.EN.Forced.srt":
            "Paper Lantern Harbor (2019)/Paper Lantern Harbor (2019).en.forced.srt",
        "Paper.Lantern.Harbor.2019.1080p.fr.sdh.srt":
            "Paper Lantern Harbor (2019)/Paper Lantern Harbor (2019).fr.sdh.srt",
        "Paper.Lantern.Harbor.2019.1080p.ja.ass": "Paper Lantern Harbor (2019)/Paper Lantern Harbor (2019).ja.ass",
    },
    11: {
        "Tin Kite Expedition (2015)/Tin.Kite.Expedition.2015.720p.mkv":
            "Tin Kite Expedition (2015)/Tin Kite Expedition (2015).mkv",
        "Tin Kite Expedition (2015)/Tin.Kite.Expedition.2015.720p.idx":
            "Tin Kite Expedition (2015)/Tin Kite Expedition (2015).idx",
        "Tin Kite Expedition (2015)/Tin.Kite.Expedition.2015.720p.sub":
            "Tin Kite Expedition (2015)/Tin Kite Expedition (2015).sub",
        "Tin Kite Expedition (2015)/Tin.Kite.Expedition.2015.720p.de.vtt":
            "Tin Kite Expedition (2015)/Tin Kite Expedition (2015).de.vtt",
    },
    12: {"Velvet.Orchard.Detectives.S01E02.1080p.WEB.h264-QUILLGRP.mkv":
         "Velvet Orchard Detectives/Season 01/Velvet Orchard Detectives S01E02.mkv"},
    13: {"Velvet.Orchard.Detectives.S01E05.The.Missing.Teapot.720p.WEB.mkv":
         "Velvet Orchard Detectives/Season 01/Velvet Orchard Detectives S01E05.mkv"},
    14: {"Glass.Kettle.Society.S10E11.720p.HDTV.x264-QUILLGRP.mkv":
         "Glass Kettle Society/Season 10/Glass Kettle Society S10E11.mkv"},
    15: {
        "[Lumenworks] Starlit Kettle Brigade - S01E03 [1080p].mkv":
            "Starlit Kettle Brigade/Season 01/Starlit Kettle Brigade S01E03.mkv",
        "[Lumenworks] Starlit Kettle Brigade - S01E03 [1080p].ja.ass":
            "Starlit Kettle Brigade/Season 01/Starlit Kettle Brigade S01E03.ja.ass",
    },
    16: {"Glass.Kettle.Society.S02E03E04.720p.WEB.mkv":
         "Glass Kettle Society/Season 02/Glass Kettle Society S02E03-E04.mkv"},
    17: {"Glass.Kettle.Society.S02E05-E06.720p.WEB.mkv":
         "Glass Kettle Society/Season 02/Glass Kettle Society S02E05-E06.mkv"},
    18: {
        "Glass Kettle Society S01/Glass.Kettle.Society.S01E01.720p.WEB.mkv":
            "Glass Kettle Society/Season 01/Glass Kettle Society S01E01.mkv",
        "Glass Kettle Society S01/Glass.Kettle.Society.S01E01.720p.WEB.en.srt":
            "Glass Kettle Society/Season 01/Glass Kettle Society S01E01.en.srt",
        "Glass Kettle Society S01/Glass.Kettle.Society.S01E02.720p.WEB.mkv":
            "Glass Kettle Society/Season 01/Glass Kettle Society S01E02.mkv",
        "Glass Kettle Society S01/Glass.Kettle.Society.S01E02.720p.WEB.en.forced.srt":
            "Glass Kettle Society/Season 01/Glass Kettle Society S01E02.en.forced.srt",
        "Glass Kettle Society S01/Glass.Kettle.Society.S01E03.720p.WEB.mkv":
            "Glass Kettle Society/Season 01/Glass Kettle Society S01E03.mkv",
    },
    19: {
        "Velvet.Orchard.Detectives.S02E01.1080p.WEB.mkv":
            "Velvet Orchard Detectives/Season 02/Velvet Orchard Detectives S02E01.mkv",
        "Velvet.Orchard.Detectives.S02E02.1080p.WEB.mkv":
            "Velvet Orchard Detectives/Season 02/Velvet Orchard Detectives S02E02.mkv",
    },
} | {n: REVIEW for n in range(20, 56)}

SUCCESS = sorted(n for n, label in EXPECTED.items() if label != REVIEW)


class CorpusShapeTests(unittest.TestCase):
    """Runs without guessit: the synthetic corpus itself stays well formed."""

    def test_inputs_and_labels_line_up(self):
        self.assertEqual(sorted(INPUTS), sorted(EXPECTED))
        self.assertGreaterEqual(len(INPUTS), 30)
        self.assertGreaterEqual(len(SUCCESS), 15)
        self.assertGreaterEqual(len(INPUTS) - len(SUCCESS), 15)
        for n in SUCCESS:
            with self.subTest(case=n):
                self.assertEqual(sorted(EXPECTED[n]), sorted(INPUTS[n]))

    def test_success_targets_follow_the_library_layout(self):
        for n in SUCCESS:
            for target in EXPECTED[n].values():
                with self.subTest(case=n, target=target):
                    parts = target.split("/")
                    self.assertIn(len(parts), (2, 3))  # Title/file or Show/Season NN/file
                    self.assertNotIn("tmdbid", target)
                    self.assertEqual(unicodedata.normalize("NFC", target), target)
                    self.assertTrue(all(p and p not in (".", "..") and len(p.encode()) <= 255 for p in parts))
                    self.assertFalse(any(unicodedata.category(c) in ("Cc", "Cf") for c in target))
                    self.assertNotIn("\\", target)


@unittest.skipIf(naming is None, "guessit is not installed (it is in requirements.txt and the inbox test image)")
class PlanTests(unittest.TestCase):
    def plan(self, n, order=1):
        result = naming.plan(list(INPUTS[n])[::order])
        self.assertIsInstance(result.paths, dict)
        return result

    def test_success_cases(self):
        for n in SUCCESS:
            with self.subTest(case=n, inputs=INPUTS[n]):
                result = self.plan(n)
                self.assertIsNone(result.reason)
                self.assertEqual(result.paths, EXPECTED[n])

    def test_review_cases(self):
        for n, label in EXPECTED.items():
            if label != REVIEW:
                continue
            with self.subTest(case=n, inputs=INPUTS[n]):
                result = self.plan(n)
                self.assertIsInstance(result.reason, str)
                self.assertTrue(result.reason.strip())
                self.assertEqual(result.paths, {})

    def test_order_does_not_matter(self):
        for n in EXPECTED:
            with self.subTest(case=n):
                forward, backward = self.plan(n), self.plan(n, order=-1)
                self.assertEqual((forward.reason is None, forward.paths), (backward.reason is None, backward.paths))

    def test_targets_are_unique_and_relative(self):
        for n in SUCCESS:
            with self.subTest(case=n):
                targets = list(self.plan(n).paths.values())
                self.assertEqual(len(targets), len(set(targets)))
                self.assertFalse([t for t in targets if t.startswith("/") or ".." in t.split("/")])

    def test_planning_touches_no_files(self):
        with tempfile.TemporaryDirectory() as directory:
            previous = os.getcwd()
            os.chdir(directory)
            try:
                for n in EXPECTED:
                    self.plan(n)
            finally:
                os.chdir(previous)
            self.assertEqual(os.listdir(directory), [])


if __name__ == "__main__":
    unittest.main()
