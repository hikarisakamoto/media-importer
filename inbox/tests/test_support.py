"""Files outside the inbox package that some tests read, and the one rule for when they may be absent.

The repository root is two folders above this file. The inbox image's test stage holds only the
package, `tests/test_*.py` (hence this module's name) and `tests/fixtures/`, and it sets MEDIA_INBOX_IMAGE_TESTS=1.
Only there may a test that needs one of these files skip; anywhere else a missing file fails it.
"""

import os
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ENV_EXAMPLE = ROOT / "examples" / "compose" / "inbox.env.example"
SHARE_RECIPES = ROOT / "docs" / "share-targets.md"
TORRENT_LINKS = ROOT / "tests" / "vectors" / "torrent_link_vectors.json"
FIXTURES = (ENV_EXAMPLE, SHARE_RECIPES, TORRENT_LINKS)


def in_image() -> bool:
    return os.environ.get("MEDIA_INBOX_IMAGE_TESTS") == "1"


def fixture(test: unittest.TestCase, path: Path) -> Path:
    """Return `path` if it is a file. Otherwise skip `test` in the image's test stage and fail it anywhere else."""
    if path.is_file():
        return path
    name = path.relative_to(ROOT)
    if in_image():
        test.skipTest(f"{name} is not part of the inbox image's test stage")
    test.fail(f"repository fixture {name} is missing")


class RepositoryFixtures(unittest.TestCase):
    def test_every_fixture_is_present(self):
        for path in FIXTURES:
            with self.subTest(fixture=str(path.relative_to(ROOT))):
                fixture(self, path)


if __name__ == "__main__":
    unittest.main()
