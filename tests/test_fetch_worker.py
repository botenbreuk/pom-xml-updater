"""
Tests for a fetch run that Maven Central rate-limits: the worker stops
sending requests, still serves cached results, marks the rest as not
checked and says why, and the status bar reports how far it got.  Also
what the line above the progress bar says while a run is going.

The fetch function and cache are fakes: nothing touches the network or the
user's own cache and settings files.

Run from the repo root with:

    python -m unittest tests.test_fetch_worker
"""

from __future__ import annotations

import unittest
from app.project_controller import ProjectController
from core.http_client import Cancelled, RateLimitedError
from core.maven_central import STEP_DATES, STEP_SOURCE, STEP_VERSIONS
from models.dependency import DependencyInfo
from models.settings import AppSettings
from PyQt6.QtCore import QCoreApplication
from unittest import mock
from workers import fetch_worker
from workers.fetch_worker import FetchWorker, stop_message, wait_message

_app = QCoreApplication.instance() or QCoreApplication([])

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


def _dep(name: str) -> DependencyInfo:
    return DependencyInfo(f"org.example:{name}", "dependencies", "1.0.0", "1.0.0")


class _Cache:
    """In-memory stand-in for VersionCache, keyed by name."""

    def __init__(self, entries: dict | None = None) -> None:
        self.entries = dict(entries or {})
        self.flushed = False

    def get(self, name: str, current_version: str, ttl_hours: int) -> dict | None:
        return self.entries.get(name)

    def set(self, name: str, current_version: str, versions: dict) -> None:
        self.entries[name] = versions

    def flush(self) -> None:
        self.flushed = True


class TestRateLimitedRun(unittest.TestCase):
    def run_worker(self, deps: list[DependencyInfo], fetch, cache: _Cache | None = None):
        worker = FetchWorker(deps, 2, cache=cache)
        events: list[tuple] = []
        progress: list[tuple[int, int]] = []
        worker.package_ready.connect(lambda key, updates: events.append(("ready", key[0])))
        worker.error.connect(lambda name, message: events.append(("error", name, message)))
        worker.stopped.connect(lambda reason: events.append(("stopped", reason)))
        worker.finished.connect(lambda: events.append(("finished",)))
        worker.progress.connect(lambda done, total: progress.append((done, total)))
        with mock.patch.object(fetch_worker, "fetch_updates", fetch):
            worker.run()
        return events, progress

    def test_stops_asking_but_still_serves_the_cache(self) -> None:
        asked: list[str] = []

        def fetch(name, current_version, min_age_days, http, on_step=None):
            asked.append(name)
            if name == "org.example:b":
                raise RateLimitedError(429, 300)
            return _UPDATES

        cache = _Cache({"org.example:c": _UPDATES})
        deps = [_dep("a"), _dep("b"), _dep("c"), _dep("d")]
        events, progress = self.run_worker(deps, fetch, cache)

        reason = "Maven Central is limiting requests from this computer (HTTP 429). Try again in about 5 minutes."
        self.assertEqual(asked, ["org.example:a", "org.example:b"])
        self.assertEqual(
            events,
            [
                ("ready", "org.example:a"),
                ("stopped", reason),
                ("error", "org.example:b", f"Not checked: {reason}"),
                ("ready", "org.example:c"),
                ("error", "org.example:d", f"Not checked: {reason}"),
                ("finished",),
            ],
        )
        self.assertEqual(progress[-1], (4, 4))
        self.assertTrue(cache.flushed)

    def test_cancelling_during_a_back_off_ends_the_run(self) -> None:
        def fetch(name, current_version, min_age_days, http, on_step=None):
            if name == "org.example:b":
                raise Cancelled()
            return _UPDATES

        events, progress = self.run_worker([_dep("a"), _dep("b"), _dep("c")], fetch)
        self.assertEqual(events, [("ready", "org.example:a"), ("finished",)])
        self.assertEqual(progress, [(1, 3)])


class TestActivity(unittest.TestCase):
    def test_says_which_dependency_it_checks_and_what_it_reads(self) -> None:
        def fetch(name, current_version, min_age_days, http, on_step=None):
            for step in (STEP_VERSIONS, STEP_SOURCE, STEP_DATES):
                on_step(step)
            return _UPDATES

        named, cached, plain = _dep("named"), _dep("cached"), _dep("plain")
        named.pom_name = "Example Library"
        worker = FetchWorker([named, cached, plain], 2, cache=_Cache({"org.example:cached": _UPDATES}))
        said: list[str] = []
        worker.activity.connect(said.append)
        with mock.patch.object(fetch_worker, "fetch_updates", fetch):
            worker.run()

        # Named like the table names it, else by artifactId; nothing for the cached one.
        self.assertEqual(
            said,
            [
                "Checking Example Library…",
                "Checking Example Library (version list)…",
                "Checking Example Library (source link)…",
                "Checking Example Library (release dates)…",
                "Checking plain…",
                "Checking plain (version list)…",
                "Checking plain (source link)…",
                "Checking plain (release dates)…",
            ],
        )


class TestMessages(unittest.TestCase):
    def test_wait_message(self) -> None:
        self.assertEqual(wait_message(9.2, 429), "Maven Central asked to slow down (HTTP 429) — retrying in 10 s…")
        self.assertEqual(
            wait_message(10, 503), "Maven Central is temporarily unavailable (HTTP 503) — retrying in 10 s…"
        )

    def test_stop_message_says_when_to_try_again(self) -> None:
        self.assertTrue(stop_message(RateLimitedError(429, None)).endswith("Try again later."))
        self.assertTrue(stop_message(RateLimitedError(429, 30)).endswith("Try again in a minute."))
        self.assertTrue(stop_message(RateLimitedError(429, 7200)).endswith("Try again in about 2 hours."))
        self.assertIn("temporarily unavailable (HTTP 503)", stop_message(RateLimitedError(503, None)))


class TestStoppedRunStatus(unittest.TestCase):
    def test_status_bar_says_why_the_run_stopped(self) -> None:
        project = ProjectController(AppSettings(), _Cache())
        checked, skipped = _dep("a"), _dep("b")
        checked.fetch_status, skipped.fetch_status = "done", "error"
        project._deps = [checked, skipped]
        reason = "Maven Central is limiting requests from this computer (HTTP 429). Try again later."
        project._on_fetch_stopped(reason)
        project._on_fetch_finished()
        self.assertEqual(project.statusMessage, f"Stopped after 1 of 2 dependencies: {reason}")


class TestActivityLine(unittest.TestCase):
    def test_a_back_off_shows_until_the_check_moves_on(self) -> None:
        project = ProjectController(AppSettings(), _Cache())
        project._deps = [_dep("a"), _dep("b")]
        project._on_fetch_activity("Checking a (release dates)…")
        self.assertEqual((project.fetchActivity, project.fetchWaiting), ("Checking a (release dates)…", False))

        wait = wait_message(10, 429)
        project._on_fetch_notice(wait)
        self.assertEqual((project.fetchActivity, project.fetchWaiting), (wait, True))
        self.assertEqual(project.statusMessage, wait)

        project._on_progress(1, 2)  # the retry went through
        self.assertEqual((project.fetchActivity, project.fetchWaiting), ("Checking a (release dates)…", False))
        self.assertEqual((project.fetchCompleted, project.fetchTotal), (1, 2))

        project._on_fetch_notice(wait)
        project._on_fetch_activity("Checking b…")  # the next request is under way
        self.assertEqual((project.fetchActivity, project.fetchWaiting), ("Checking b…", False))

        project._on_fetch_finished()
        self.assertEqual((project.fetchActivity, project.fetchWaiting), ("", False))


if __name__ == "__main__":
    unittest.main()
