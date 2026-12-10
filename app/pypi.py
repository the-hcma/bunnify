"""Latest bunnify version on PyPI, and the GitHub release that can lead it."""

from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

from packaging.version import InvalidVersion, Version

PYPI_JSON_URL = "https://pypi.org/pypi/bunnify/json"
PYPI_TIMEOUT_S = 8
GITHUB_LATEST_RELEASE_URL = (
    "https://api.github.com/repos/the-hcma/bunnify/releases/latest"
)
# PyPI serves the project JSON with `cache-control: max-age=900` and the simple
# index with `max-age=600`, and its CDN ignores query strings, so a lookup made
# right after a release can report the previous version for up to this long.
PYPI_CACHE_LAG_MINUTES = 15

UrlOpen = Callable[..., Any]


def pypi_latest_version(*, urlopen: UrlOpen | None = None) -> str | None:
    """Return the latest bunnify version on PyPI, or None on failure."""
    opener = urllib.request.urlopen if urlopen is None else urlopen
    try:
        with opener(PYPI_JSON_URL, timeout=PYPI_TIMEOUT_S) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (
        OSError,
        http.client.HTTPException,
        TimeoutError,
        ValueError,
        json.JSONDecodeError,
        urllib.error.URLError,
    ):
        return None
    version = payload.get("info", {}).get("version")
    return version if isinstance(version, str) and version else None


def github_latest_release_version(*, urlopen: UrlOpen | None = None) -> str | None:
    """Return the version of the latest GitHub release, or None on failure.

    Release tags look like ``bunnify-v1.6.2``. The GitHub release is created
    before the PyPI publish job runs (it waits for a manual approval), and
    PyPI's cached lookups lag a publish, so this can lead PyPI.
    """
    opener = urllib.request.urlopen if urlopen is None else urlopen
    request = urllib.request.Request(
        GITHUB_LATEST_RELEASE_URL,
        headers={"Accept": "application/vnd.github+json"},
    )
    try:
        with opener(request, timeout=PYPI_TIMEOUT_S) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (
        OSError,
        http.client.HTTPException,
        TimeoutError,
        ValueError,
        json.JSONDecodeError,
        urllib.error.URLError,
    ):
        return None
    tag = payload.get("tag_name") if isinstance(payload, dict) else None
    if not isinstance(tag, str):
        return None
    version = tag.rsplit("-", 1)[-1].removeprefix("v")
    try:
        Version(version)
    except InvalidVersion:
        return None
    return version


def pypi_cache_lag_notice(
    pypi_version: str | None, github_version: str | None
) -> str | None:
    """Explain a release PyPI does not list yet, or None when there is none."""
    if not pypi_version or not github_version:
        return None
    try:
        lagging = Version(pypi_version) < Version(github_version)
    except InvalidVersion:
        return None
    if not lagging:
        return None
    return (
        f"GitHub has release {github_version}, but PyPI still lists {pypi_version}. "
        "Either PyPI's cache has not caught up (it can take up to "
        f"{PYPI_CACHE_LAG_MINUTES} minutes) or the release is not published to "
        "PyPI yet: this upgrade may find nothing new. Try `bunnify upgrade` "
        "again in a few minutes."
    )
