"""
Tests for the Maven Central client: which upgrade of each kind is offered
(age filter, missing poms, "higher" versions that are really older), and
that a check only asks repo1 for what the decision needs.

No network: resolve_updates gets a table of publish dates, fetch_updates a
fake HTTP client that answers by URL.

Run from the repo root with:

    python -m unittest tests.test_maven_central
"""

from __future__ import annotations

import requests
import unittest
from core.http_client import RateLimitedError
from core.maven_central import (
    MAX_CANDIDATES,
    REPO_URL,
    STEP_DATES,
    STEP_SOURCE,
    STEP_VERSIONS,
    MavenFetchError,
    fetch_updates,
    resolve_updates,
)
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
MISSING = object()  # a version listed in the metadata whose pom isn't there


def _days_ago(days: int) -> datetime:
    return NOW - timedelta(days=days)


class _Dates:
    """Publish dates from a table (absent = unknown); records which versions were asked about."""

    def __init__(self, table: dict) -> None:
        self._table = table
        self.asked: list[str] = []

    def published(self, version: str) -> datetime | None:
        if version not in self.asked:
            self.asked.append(version)
        when = self._table.get(version)
        return None if when is MISSING else when

    def exists(self, version: str) -> bool:
        self.published(version)
        return self._table.get(version) is not MISSING


class TestResolveUpdates(unittest.TestCase):
    def resolve(self, current: str, versions: list[str], table: dict, min_age_days: int = 0) -> dict:
        self.dates = _Dates(table)
        return resolve_updates(current, versions, self.dates, min_age_days, now=NOW)

    def test_offers_the_highest_version_of_each_kind(self) -> None:
        r = self.resolve("1.2.3", ["1.2.3", "1.2.4", "1.2.5", "1.3.0", "1.4.0", "2.0.0", "2.1.0"], {})
        self.assertEqual((r["latest_patch"], r["latest_minor"], r["latest_major"]), ("1.2.5", "1.4.0", "2.1.0"))

    def test_ignores_pre_releases(self) -> None:
        r = self.resolve("1.2.3", ["1.2.3", "1.3.0-RC1", "2.0.0-M1"], {})
        self.assertEqual((r["latest_patch"], r["latest_minor"], r["latest_major"]), (None, None, None))

    def test_skips_versions_younger_than_the_minimum_age(self) -> None:
        table = {"1.2.3": _days_ago(100), "1.3.0": _days_ago(20), "1.4.0": _days_ago(1)}
        r = self.resolve("1.2.3", ["1.2.3", "1.3.0", "1.4.0"], table, min_age_days=2)
        self.assertEqual((r["latest_minor"], r["minor_age"]), ("1.3.0", 20))

    def test_minimum_age_zero_offers_brand_new_versions(self) -> None:
        table = {"1.2.3": _days_ago(100), "1.3.0": _days_ago(20), "1.4.0": _days_ago(0)}
        r = self.resolve("1.2.3", ["1.2.3", "1.3.0", "1.4.0"], table, min_age_days=0)
        self.assertEqual((r["latest_minor"], r["minor_age"]), ("1.4.0", 0))

    def test_an_unknown_publish_date_passes_the_age_filter(self) -> None:
        r = self.resolve("1.2.3", ["1.2.3", "1.4.0"], {"1.2.3": _days_ago(100)}, min_age_days=2)
        self.assertEqual((r["latest_minor"], r["minor_age"]), ("1.4.0", None))

    def test_a_version_without_a_pom_is_not_offered(self) -> None:
        table = {"1.2.3": _days_ago(100), "1.4.0": MISSING, "1.3.0": _days_ago(5)}
        r = self.resolve("1.2.3", ["1.2.3", "1.3.0", "1.4.0"], table)
        self.assertEqual(r["latest_minor"], "1.3.0")

    def test_skips_a_higher_version_published_before_the_current_one(self) -> None:
        # 1.10.0 sorts above 1.5.0 but belongs to an old, renumbered line.
        table = {"1.5.0": _days_ago(100), "1.10.0": _days_ago(3000), "1.6.0": _days_ago(50)}
        r = self.resolve("1.5.0", ["1.5.0", "1.6.0", "1.10.0"], table)
        self.assertEqual(r["latest_minor"], "1.6.0")

    def test_offers_a_major_released_before_the_current_maintenance_patch(self) -> None:
        table = {"2.0.0": _days_ago(2000), "2.5.9": _days_ago(100), "3.0.0": _days_ago(400)}
        r = self.resolve("2.5.9", ["2.0.0", "2.5.9", "3.0.0"], table)
        self.assertEqual(r["latest_major"], "3.0.0")

    def test_skips_a_date_style_major_older_than_the_current_series(self) -> None:
        # Like commons-collections: 20040616 sorts above 3.2.2 but predates all of 3.x.
        table = {
            "3.0": _days_ago(8000),
            "3.2.2": _days_ago(4000),
            "20040616": _days_ago(8010),
            "20031027.000000": _days_ago(8200),
        }
        r = self.resolve("3.2.2", ["20031027.000000", "20040616", "3.0", "3.2.2"], table)
        self.assertIsNone(r["latest_major"])

    def test_skips_date_style_majors_stamped_with_the_old_releases(self) -> None:
        # The real commons-collections dates on repo1: everything from before
        # 2006 carries the time of Central's 2005 migration, a second apart at most.
        migrated = datetime(2005, 11, 8, 22, 31, 31, tzinfo=UTC)
        table = {
            "3.0-dev2": migrated,
            "3.0": migrated,
            "3.1": migrated,
            "20030418.083655": migrated + timedelta(seconds=1),
            "20031027.000000": migrated + timedelta(seconds=1),
            "20040102.233541": migrated,
            "20040616": migrated,
            "3.2": datetime(2006, 6, 22, tzinfo=UTC),
            "3.2.2": datetime(2015, 11, 12, tzinfo=UTC),
        }
        r = self.resolve("3.2.2", list(table), table)
        self.assertIsNone(r["latest_major"])

    def test_offers_a_minor_stamped_in_the_same_batch_as_the_current_version(self) -> None:
        migrated = datetime(2005, 11, 8, 22, 31, 31, tzinfo=UTC)
        table = {"2.0": migrated + timedelta(seconds=1), "2.1": migrated}
        r = self.resolve("2.0", ["2.0", "2.1"], table)
        self.assertEqual(r["latest_minor"], "2.1")

    def test_a_major_newer_than_the_current_version_needs_no_series_lookup(self) -> None:
        table = {"2.5.0": _days_ago(300), "3.0.0": _days_ago(10)}
        r = self.resolve("2.5.0", ["2.0.0", "2.5.0", "3.0.0"], table)
        self.assertEqual(r["latest_major"], "3.0.0")
        self.assertEqual(self.dates.asked, ["2.5.0", "3.0.0"])

    def test_only_the_versions_a_decision_needs_are_looked_up(self) -> None:
        versions = [f"1.{minor}.0" for minor in range(30)]
        table = {"1.0.0": _days_ago(900), "1.29.0": _days_ago(30)}
        r = self.resolve("1.0.0", versions, table, min_age_days=2)
        self.assertEqual(r["latest_minor"], "1.29.0")
        self.assertEqual(self.dates.asked, ["1.0.0", "1.29.0"])

    def test_gives_up_after_max_candidates(self) -> None:
        versions = ["1.0.0"] + [f"1.{minor}.0" for minor in range(1, MAX_CANDIDATES + 5)]
        r = self.resolve("1.0.0", versions, {v: MISSING for v in versions[1:]})
        self.assertIsNone(r["latest_minor"])
        self.assertEqual(len(self.dates.asked), 1 + MAX_CANDIDATES)

    def test_reports_ages(self) -> None:
        table = {"1.2.3": _days_ago(400), "1.2.4": _days_ago(30), "1.3.0": _days_ago(20), "2.0.0": _days_ago(10)}
        r = self.resolve("1.2.3", ["1.2.3", "1.2.4", "1.3.0", "2.0.0"], table)
        self.assertEqual((r["current_age"], r["patch_age"], r["minor_age"], r["major_age"]), (400, 30, 20, 10))


# ── fetch_updates against a fake repo1 ──────────────────────────────────────

BASE = f"{REPO_URL}/org/example/lib"
METADATA = f"{BASE}/maven-metadata.xml"


def _pom_url(version: str) -> str:
    return f"{BASE}/{version}/lib-{version}.pom"


class _Response:
    def __init__(self, status_code: int, headers: dict | None = None, text: str = "") -> None:
        self.status_code = status_code
        self.headers = headers or {}
        self.text = text

    @property
    def ok(self) -> bool:
        return self.status_code < 400


def _metadata(*versions: str) -> _Response:
    listed = "".join(f"<version>{v}</version>" for v in versions)
    return _Response(200, text=f"<metadata><versioning><versions>{listed}</versions></versioning></metadata>")


def _pom(days_old: int, body: str = "<project/>") -> _Response:
    when = datetime.now(UTC) - timedelta(days=days_old)
    return _Response(200, {"Last-Modified": format_datetime(when, usegmt=True)}, body)


class _Http:
    """Answers by (method, url), 404 for anything else, and records the requests."""

    def __init__(self, routes: dict) -> None:
        self._routes = routes
        self.requests: list[tuple[str, str]] = []

    def request(self, method: str, url: str, **kwargs) -> _Response:
        self.requests.append((method, url))
        answer = self._routes.get((method, url), _Response(404))
        if isinstance(answer, Exception):
            raise answer
        return answer


class TestFetchUpdates(unittest.TestCase):
    def test_an_up_to_date_artifact_takes_two_requests(self) -> None:
        scm = "<project><scm><url>https://github.com/example/lib</url></scm></project>"
        http = _Http({("GET", METADATA): _metadata("1.0.0", "1.1.0"), ("GET", _pom_url("1.1.0")): _pom(30, scm)})
        r = fetch_updates("org.example:lib", "1.1.0", 2, http)
        self.assertEqual(len(http.requests), 2)
        self.assertEqual((r["current_age"], r["repo_url"]), (30, "https://github.com/example/lib"))
        self.assertEqual((r["latest_patch"], r["latest_minor"], r["latest_major"]), (None, None, None))

    def test_publish_dates_come_from_the_poms_on_repo1(self) -> None:
        http = _Http(
            {
                ("GET", METADATA): _metadata("1.0.0", "1.1.0", "1.2.0"),
                ("GET", _pom_url("1.2.0")): _pom(1),  # newest: too fresh for a 2-day minimum
                ("HEAD", _pom_url("1.1.0")): _pom(10),
                ("HEAD", _pom_url("1.0.0")): _pom(400),
            }
        )
        r = fetch_updates("org.example:lib", "1.0.0", 2, http)
        self.assertEqual((r["latest_minor"], r["minor_age"], r["current_age"]), ("1.1.0", 10, 400))
        self.assertEqual(
            http.requests,
            [("GET", METADATA), ("GET", _pom_url("1.2.0")), ("HEAD", _pom_url("1.0.0")), ("HEAD", _pom_url("1.1.0"))],
        )

    def test_each_request_is_announced_as_a_step(self) -> None:
        http = _Http(
            {
                ("GET", METADATA): _metadata("1.0.0", "1.1.0", "1.2.0"),
                ("GET", _pom_url("1.2.0")): _pom(1),
                ("HEAD", _pom_url("1.1.0")): _pom(10),
                ("HEAD", _pom_url("1.0.0")): _pom(400),
            }
        )
        steps: list[str] = []
        http_request = http.request

        def request(method: str, url: str, **kwargs) -> _Response:
            steps.append("request")  # interleaved with the steps: each step comes right before its request
            return http_request(method, url, **kwargs)

        http.request = request
        fetch_updates("org.example:lib", "1.0.0", 2, http, on_step=steps.append)
        self.assertEqual(
            steps,
            [STEP_VERSIONS, "request", STEP_SOURCE, "request", STEP_DATES, "request", STEP_DATES, "request"],
        )

    def test_a_failed_date_lookup_is_an_error_not_a_pass(self) -> None:
        http = _Http(
            {
                ("GET", METADATA): _metadata("1.0.0", "1.1.0"),
                ("GET", _pom_url("1.1.0")): requests.ConnectionError("connection reset"),
                ("HEAD", _pom_url("1.0.0")): _pom(100),
                ("HEAD", _pom_url("1.1.0")): requests.ConnectionError("connection reset"),
            }
        )
        with self.assertRaisesRegex(MavenFetchError, "connection reset"):
            fetch_updates("org.example:lib", "1.0.0", 2, http)

    def test_unknown_artifact(self) -> None:
        with self.assertRaisesRegex(MavenFetchError, "not found on Maven Central"):
            fetch_updates("org.example:lib", "1.0.0", 2, _Http({}))

    def test_http_error_is_reported(self) -> None:
        http = _Http({("GET", METADATA): _Response(500)})
        with self.assertRaisesRegex(MavenFetchError, "HTTP 500"):
            fetch_updates("org.example:lib", "1.0.0", 2, http)

    def test_rate_limiting_passes_through(self) -> None:
        http = _Http({("GET", METADATA): RateLimitedError(429, 60)})
        with self.assertRaises(RateLimitedError):
            fetch_updates("org.example:lib", "1.0.0", 2, http)

    def test_rejects_a_coordinate_without_a_group(self) -> None:
        with self.assertRaises(MavenFetchError):
            fetch_updates("lib", "1.0.0", 2, _Http({}))


if __name__ == "__main__":
    unittest.main()
