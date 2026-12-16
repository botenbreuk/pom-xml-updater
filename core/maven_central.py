"""
Maven Central client: finds the best patch / minor / major upgrade of an
artifact.  No Qt dependency — pure Python.

Everything comes from the repository itself, ``repo1.maven.org``:

* the version list, from the artifact's ``maven-metadata.xml``;
* publish dates, from the ``Last-Modified`` header of a version's pom.
  They are looked up only for the versions a decision depends on (the
  current version and the best candidate of each kind), so checking an
  artifact usually takes two to five small requests;
* the source-repository link, from the ``<scm>`` section of the newest
  stable version's pom (best effort; that request also yields its date).

``fetch_updates`` reports which of these it is about to request
(``on_step``), so the UI can say what a check is waiting on.

Publish dates used to come from the search API on ``search.maven.org``, but
its index stopped picking up new releases, so most versions had no date and
passed the age filter unchecked.  All requests go through ``HttpClient``,
which spaces them out and backs off when Maven Central rate-limits.
"""

from __future__ import annotations

import re
import requests
from .http_client import HttpClient, parse_http_date
from .maven_versions import (
    categorize_bump,
    compare_versions,
    is_stable,
    max_version,
    numeric_parts,
)
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import cmp_to_key
from typing import Protocol

REPO_URL = "https://repo1.maven.org/maven2"
MAX_CANDIDATES = 10  # versions per bump kind to date-check before giving up

# What fetch_updates passes to on_step just before each request:
STEP_VERSIONS = "versions"  # the version list, maven-metadata.xml
STEP_SOURCE = "source"  # the newest stable pom, for the source link
STEP_DATES = "dates"  # a pom's Last-Modified time, i.e. a publish date

# Publish times closer together than this say nothing about which version
# came first: Central's 2005 migration stamped every version it moved with
# the same second or the next, and bulk uploads land within minutes.
SAME_BATCH = timedelta(days=1)

_BUMPS = ("patch", "minor", "major")
_VERSION_ORDER = cmp_to_key(compare_versions)


class MavenFetchError(Exception):
    pass


class PublishDates(Protocol):
    """The per-version facts resolve_updates asks for, looked up on demand."""

    def published(self, version: str) -> datetime | None:
        """When *version* was published (UTC), or None when unknown."""

    def exists(self, version: str) -> bool:
        """False when *version* is listed but its pom is missing."""


def fetch_updates(
    name: str,
    current_version: str,
    min_age_days: int,
    http: HttpClient | None = None,
    on_step: Callable[[str], None] | None = None,
) -> dict:
    """
    Look up ``groupId:artifactId`` *name* on Maven Central and return the
    best upgrades from *current_version*:
        {
          'latest_patch': str | None,
          'latest_minor': str | None,
          'latest_major': str | None,
          'patch_age':    int | None,   # days since publication
          'minor_age':    int | None,
          'major_age':    int | None,
          'current_age':  int | None,
          'repo_url':     str | None,
        }

    ``min_age_days`` skips versions published more recently than that many
    days ago (0 = no filter).  Raises MavenFetchError when the artifact
    can't be looked up; the HTTP client's RateLimitedError and Cancelled
    pass through.  Pass the fetch run's *http* client to share its
    connection and pacing.  *on_step(step)* is called just before each
    request with what it is for: one of the ``STEP_*`` constants.
    """
    group_id, _, artifact_id = name.partition(":")
    if not group_id or not artifact_id:
        raise MavenFetchError(f"'{name}' is not a valid groupId:artifactId coordinate.")

    client = http if http is not None else HttpClient()
    try:
        artifact = _Artifact(client, group_id, artifact_id, on_step)
        versions = artifact.versions()
        if not versions:
            raise MavenFetchError(f"Artifact '{name}' was not found on Maven Central.")
        newest_stable = None
        for v in versions:
            if is_stable(v):
                newest_stable = max_version(newest_stable, v)
        repo_url = artifact.repo_url(newest_stable) if newest_stable else None
        return resolve_updates(current_version, versions, artifact, min_age_days, repo_url=repo_url)
    finally:
        if http is None:
            client.close()


def resolve_updates(
    current_version: str,
    versions: list[str],
    dates: PublishDates,
    min_age_days: int,
    repo_url: str | None = None,
    now: datetime | None = None,
) -> dict:
    """
    Pick the best patch / minor / major upgrade of *current_version* among
    *versions* (every published version, any order) and return the dict
    described in fetch_updates.  For each kind, candidates are tried from
    the highest down and the first that passes wins.  A candidate fails when:

    * its pom is missing (listed in the metadata, but never published);
    * it is younger than *min_age_days* (an unknown date passes);
    * it is really older than the version it would replace.  Artifacts that
      changed versioning conventions over time (date-style versions,
      renumbered lines) have "higher" versions that were published earlier.
      A minor or patch candidate fails when it was published clearly
      (more than ``SAME_BATCH``) before the current version.  A major
      candidate must be published clearly after the start of the current
      major series, so a new major released before later maintenance
      patches of the old major is still offered, while date-style versions
      that share a batch timestamp with the old releases are not.

    *dates* is only asked about the versions these checks need.
    """
    now = now or datetime.now(UTC)

    def age(when: datetime | None) -> int | None:
        return max(0, (now - when).days) if when is not None else None

    current_published = dates.published(current_version)

    def predates_current(bump: str, when: datetime) -> bool:
        if bump != "major":
            return current_published is not None and when < current_published - SAME_BATCH
        # The series started no later than the current version, so a
        # candidate clearly newer than that passes without a lookup.
        if current_published is not None and when > current_published + SAME_BATCH:
            return False
        start = _series_start(current_version, current_published, versions, dates)
        return start is not None and when <= start + SAME_BATCH

    candidates: dict[str, list[str]] = {bump: [] for bump in _BUMPS}
    for v in versions:
        bump = categorize_bump(current_version, v) if is_stable(v) else None
        if bump:
            candidates[bump].append(v)

    result: dict = {}
    for bump in _BUMPS:
        best = None
        for v in sorted(candidates[bump], key=_VERSION_ORDER, reverse=True)[:MAX_CANDIDATES]:
            if not dates.exists(v):
                continue
            when = dates.published(v)
            if when is not None and min_age_days > 0 and age(when) < min_age_days:
                continue
            if when is not None and predates_current(bump, when):
                continue
            best = v
            break
        result[f"latest_{bump}"] = best
        result[f"{bump}_age"] = age(dates.published(best)) if best else None
    result["current_age"] = age(current_published)
    result["repo_url"] = repo_url
    return result


# ── internal helpers ─────────────────────────────────────────────────────────


def _series_start(
    current_version: str, current_published: datetime | None, versions: list[str], dates: PublishDates
) -> datetime | None:
    """
    When the current major series started: the publish date of its lowest
    version (pre-releases included), one lookup instead of dating the whole
    series.  Never later than the current version, which is in the series.
    """
    current = numeric_parts(current_version)
    if current is None:
        return None
    series = [v for v in versions if _major(v) == current[0]]
    lowest = dates.published(min(series, key=_VERSION_ORDER)) if series else None
    known = [when for when in (lowest, current_published) if when is not None]
    return min(known) if known else None


def _major(version: str) -> int | None:
    parts = numeric_parts(version)
    return parts[0] if parts is not None else None


_METADATA_VERSION_RE = re.compile(r"<version>([^<]+)</version>")


class _Artifact:
    """One ``groupId:artifactId`` on repo1; publish dates are fetched on demand and remembered."""

    def __init__(
        self,
        http: HttpClient,
        group_id: str,
        artifact_id: str,
        on_step: Callable[[str], None] | None = None,
    ) -> None:
        self._http = http
        self._name = f"{group_id}:{artifact_id}"
        self._artifact_id = artifact_id
        self._base = f"{REPO_URL}/{group_id.replace('.', '/')}/{artifact_id}"
        self._on_step = on_step
        self._dates: dict[str, datetime | None] = {}
        self._missing: set[str] = set()

    def versions(self) -> list[str]:
        """The complete, current version list from maven-metadata.xml ([] when there is none)."""
        self._step(STEP_VERSIONS)
        resp = self._send("GET", f"{self._base}/maven-metadata.xml")
        if resp.status_code == 404:
            return []
        if not resp.ok:
            raise self._http_error(resp)
        return [m.group(1).strip() for m in _METADATA_VERSION_RE.finditer(resp.text)]

    def published(self, version: str) -> datetime | None:
        """The Last-Modified time of *version*'s pom, i.e. when it was published."""
        if version not in self._dates:
            self._step(STEP_DATES)
            resp = self._send("HEAD", self._pom_url(version))
            if not resp.ok and resp.status_code != 404:
                raise self._http_error(resp, version)
            self._remember(version, resp)
        return self._dates[version]

    def exists(self, version: str) -> bool:
        self.published(version)
        return version not in self._missing

    def repo_url(self, version: str) -> str | None:
        """The source-repository link from *version*'s pom (best effort); remembers its date too."""
        self._step(STEP_SOURCE)
        try:
            resp = self._http.request("GET", self._pom_url(version))
        except requests.RequestException:
            return None
        if resp.ok or resp.status_code == 404:
            self._remember(version, resp)
        return _scm_url(resp.text) if resp.ok else None

    def _remember(self, version: str, resp: requests.Response) -> None:
        if resp.status_code == 404:
            self._missing.add(version)
            self._dates[version] = None
        else:
            self._dates[version] = parse_http_date(resp.headers.get("Last-Modified"))

    def _pom_url(self, version: str) -> str:
        return f"{self._base}/{version}/{self._artifact_id}-{version}.pom"

    def _step(self, step: str) -> None:
        if self._on_step is not None:
            self._on_step(step)

    def _send(self, method: str, url: str) -> requests.Response:
        try:
            return self._http.request(method, url)
        except requests.RequestException as exc:
            raise MavenFetchError(str(exc)) from exc

    def _http_error(self, resp: requests.Response, version: str = "") -> MavenFetchError:
        what = f"{self._name}:{version}" if version else self._name
        return MavenFetchError(f"Maven Central returned HTTP {resp.status_code} for '{what}'.")


def _scm_url(pom_text: str) -> str | None:
    """The browseable source link in a pom: ``<scm><url>``, else the project ``<url>``."""
    scm = re.search(r"<scm>(.*?)</scm>", pom_text, re.S)
    if scm:
        url = re.search(r"<url>\s*([^<\s]+)\s*</url>", scm.group(1))
        if url:
            normalized = _normalize_repo_url(url.group(1))
            if normalized:
                return normalized
    url = re.search(r"<url>\s*(https?://[^<\s]+)\s*</url>", pom_text)
    return _normalize_repo_url(url.group(1)) if url else None


def _normalize_repo_url(raw: str) -> str | None:
    """Normalise scm-style URLs to a browseable https:// URL."""
    raw = re.sub(r"^scm:git[:@]?", "", raw)
    raw = re.sub(r"^git\+", "", raw)
    raw = re.sub(r"^git://", "https://", raw)
    raw = re.sub(r"^ssh://[^@]+@", "https://", raw)
    m = re.match(r"^git@([^:]+):(.+)$", raw)  # git@github.com:user/repo
    if m:
        raw = f"https://{m.group(1)}/{m.group(2)}"
    raw = re.sub(r"\.git$", "", raw.rstrip("/"))

    # Drop unresolved-property suffixes like .../tree/${project.scm.tag}
    # and the path segments they leave dangling.
    if "${" in raw:
        raw = raw.split("${", 1)[0]
        parts = raw.rstrip("/").split("/")
        while parts and parts[-1] in ("tree", "blob", "browse", "tags", ""):
            parts.pop()
        raw = "/".join(parts)

    if raw.startswith("http://") or raw.startswith("https://"):
        return raw
    return None
