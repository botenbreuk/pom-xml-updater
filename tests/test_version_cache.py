"""
Tests for the version cache's format check: results cached before publish
dates came from repo1 are ignored, so the age filter applies right away.

The cache file lives in a temporary directory, never the user's own cache.

Run from the repo root with:

    python -m unittest tests.test_version_cache
"""

from __future__ import annotations

import json
import tempfile
import unittest
from core import version_cache
from core.version_cache import VersionCache
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

_UPDATES = {
    "latest_patch": None,
    "latest_minor": "1.1.0",
    "latest_major": None,
    "patch_age": None,
    "minor_age": 30,
    "major_age": None,
    "current_age": 400,
    "repo_url": None,
}


class TestCacheFormat(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "maven_cache.json"
        patcher = mock.patch.object(version_cache, "_cache_path", lambda: self.path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_entries_from_before_repo1_dates_are_ignored(self) -> None:
        self.path.write_text(
            json.dumps(
                {
                    "org.example:a@1.0.0": {
                        "fetched_at": datetime.now(UTC).isoformat(),
                        "versions": _UPDATES,
                    }
                }
            ),
            encoding="utf-8",
        )
        self.assertIsNone(VersionCache().get("org.example:a", "1.0.0", 24))

    def test_fresh_entries_are_served_after_a_reload(self) -> None:
        cache = VersionCache()
        cache.set("org.example:a", "1.0.0", _UPDATES)
        cache.flush()
        self.assertEqual(VersionCache().get("org.example:a", "1.0.0", 24), _UPDATES)


if __name__ == "__main__":
    unittest.main()
