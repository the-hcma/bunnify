"""Cocoa-free About panel facts: bookmarks path, GitHub remote, server mode."""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from urllib.parse import unquote, urlparse

from app.client import DEFAULT_BASE_URL, fetch_health
from app.coherence import (
    ServerSkew,
    build_label,
    classify_server_skew,
    format_build_label,
    spotty_self_stale,
)
from app.config import (
    default_bookmarks_path,
    load_preferences,
    resolve_base_url,
)
from app.version import get_build_info, get_commit_timestamp

if TYPE_CHECKING:
    from app.server_agent import ServerOrigin

ABOUT_LICENSE = "MIT License"
ABOUT_LICENSE_URL = "https://github.com/the-hcma/bunnify/blob/main/LICENSE"
PYPI_PROJECT_URL = "https://pypi.org/project/bunnify"
SPOTTY_BUNNY_REPO_DISPLAY = "github.com/the-hcma/bunnify"
SPOTTY_BUNNY_REPO_URL = "https://github.com/the-hcma/bunnify"

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AboutRuntimeInfo:
    """Bookmarks, optional GitHub remote, and local/remote server for About."""

    bookmarks_display: str
    bookmarks_uri: str
    github_display: str | None
    github_url: str | None
    local_build_label: str
    self_stale: bool
    server_agent_installed: bool
    server_build_label: str | None
    server_display: str
    server_mode: Literal["local", "remote"]
    server_skew: ServerSkew
    server_url: str
    server_origin: ServerOrigin | None = None


OriginUrlFor = Callable[[Path], str | None]


def about_details_text_and_links(
    runtime: AboutRuntimeInfo,
) -> tuple[str, tuple[tuple[str, str], ...]]:
    """Return one multi-line block for repository through server links."""
    lines = [
        f"Repository: {SPOTTY_BUNNY_REPO_DISPLAY}",
        f"License: {ABOUT_LICENSE}",
        f"Bookmarks: {runtime.bookmarks_display}",
    ]
    links: list[tuple[str, str]] = [
        (SPOTTY_BUNNY_REPO_DISPLAY, SPOTTY_BUNNY_REPO_URL),
        (ABOUT_LICENSE, ABOUT_LICENSE_URL),
        (runtime.bookmarks_display, runtime.bookmarks_uri),
    ]
    if runtime.github_display is not None and runtime.github_url is not None:
        lines.append(f"GitHub: {runtime.github_display}")
        links.append((runtime.github_display, runtime.github_url))
    lines.append(runtime.server_display)
    links.append((runtime.server_url, runtime.server_url))
    if runtime.server_build_label is not None:
        lines.append(f"Server build: {runtime.server_build_label}")
        links.append((runtime.server_build_label, runtime.server_url))
    if runtime.server_origin is not None:
        lines.append(f"Server runs from: {runtime.server_origin.describe()}")
    return "\n".join(lines), tuple(links)


def diagnostics_text(
    runtime: AboutRuntimeInfo, *, package_version: str, commit: str
) -> str:
    """A plain-text report of what About shows, to paste into a bug or an agent."""
    lines = [
        "Spotty Bunny diagnostics",
        f"Spotty Bunny: {package_version} ({commit})",
        f"This install: {runtime.local_build_label}",
        f"This Spotty Bunny process outdated: {'yes' if runtime.self_stale else 'no'}",
        f"Server: {runtime.server_display} ({runtime.server_mode})",
        f"Server build: {runtime.server_build_label or 'unreachable'}",
        f"Server vs this install: {runtime.server_skew}",
        "Server LaunchAgent installed: "
        + ("yes" if runtime.server_agent_installed else "no"),
    ]
    origin = runtime.server_origin
    if origin is not None:
        lines += [
            f"Server runs from: {origin.describe()}",
            f"Server origin kind: {origin.kind}",
            f"Server program: {origin.program}",
            f"Server LaunchAgent port: {origin.port}",
            f"Server LaunchAgent plist: {origin.plist}",
        ]
    lines.append(f"Bookmarks: {runtime.bookmarks_display}")
    warning = server_skew_message(runtime)
    if warning is not None:
        lines.append(f"Warning: {warning}")
    return "\n".join(lines) + "\n"


def about_link_spans(
    text: str,
    links: tuple[tuple[str, str], ...],
) -> tuple[tuple[int, int, str], ...]:
    """Return ``(start, length, url)`` for each link span, searched left to right."""
    spans: list[tuple[int, int, str]] = []
    search_from = 0
    for link_text, url in links:
        start = text.find(link_text, search_from)
        if start < 0:
            continue
        spans.append((start, len(link_text), url))
        search_from = start + len(link_text)
    return tuple(spans)


def about_version_text_and_links(
    package_version: str,
    commit: str,
) -> tuple[str, tuple[tuple[str, str], ...]]:
    """Return the version line with PyPI and GitHub commit hyperlinks."""
    text = f"Version {package_version} · commit {commit}"
    links: list[tuple[str, str]] = [
        (package_version, f"{PYPI_PROJECT_URL}/{package_version}/"),
    ]
    if commit != "unknown":
        links.append((commit, f"{SPOTTY_BUNNY_REPO_URL}/commit/{commit}"))
    return text, tuple(links)


def display_user_path(path: Path) -> str:
    """Return *path* with the home directory replaced by ``~`` when possible."""
    expanded = path.expanduser()
    home = Path.home()
    if expanded == home:
        return "~"
    try:
        return f"~/{expanded.relative_to(home).as_posix()}"
    except ValueError:
        return str(expanded)


def github_https_url(remote: str) -> str | None:
    """Return ``https://github.com/owner/repo`` when *remote* points at GitHub."""
    raw = remote.strip()
    if raw.endswith(".git"):
        raw = raw[: -len(".git")]
    raw = raw.rstrip("/")
    patterns = (
        re.compile(r"^git@github\.com:([^/]+)/(.+)$"),
        re.compile(r"^git://github\.com/([^/]+)/(.+)$"),
        re.compile(r"^https?://(?:www\.)?github\.com/([^/]+)/(.+)$"),
        re.compile(r"^ssh://(?:git@)?github\.com/([^/]+)/(.+)$"),
    )
    for pattern in patterns:
        match = pattern.match(raw)
        if match is None:
            continue
        owner, rest = match.group(1), match.group(2)
        repo = rest.split("/", maxsplit=1)[0]
        if not owner or not repo:
            return None
        return f"https://github.com/{owner}/{repo}"
    return None


def github_repo_url_for_path(
    path: Path,
    *,
    origin_url_for: OriginUrlFor | None = None,
) -> str | None:
    """Return the GitHub HTTPS URL for the git checkout that contains *path*."""
    workdir = _workdir_containing_git(path)
    if workdir is None:
        return None
    reader = origin_url_for if origin_url_for is not None else _git_origin_url
    remote = reader(workdir)
    if not remote:
        return None
    return github_https_url(remote)


def handle_about_link_click(
    link: str,
    *,
    run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    start_file: Callable[[Path], None] | None = None,
) -> bool:
    """Handle an About-panel click. True when a local file was opened.

    Returning False means *link* wasn't a local ``file:`` URI -- the
    caller is expected to fall back to its platform's own link opener
    (AppKit's default URL handler on macOS; Windows has no such built-in
    for a ``SysLink`` control, so ``app.spotty_bunny_about_win32`` opens
    it explicitly).
    """
    path = path_from_file_uri(str(link))
    if path is None:
        return False
    return open_path_in_text_editor(path, run=run, start_file=start_file)


def load_about_runtime_info(
    *,
    bookmarks_path: Path | None = None,
    environ: dict[str, str] | None = None,
    origin_url_for: OriginUrlFor | None = None,
) -> AboutRuntimeInfo:
    """Resolve bookmarks, GitHub, and server rows from config (no Cocoa)."""
    path = (
        bookmarks_path
        if bookmarks_path is not None
        else default_bookmarks_path(environ=environ)
    )
    expanded = path.expanduser()
    bookmarks_uri = expanded.resolve(strict=False).as_uri()
    github_url = github_repo_url_for_path(expanded, origin_url_for=origin_url_for)
    github_display = None
    if github_url is not None:
        github_display = github_url.removeprefix("https://")
    prefs = None
    try:
        prefs = load_preferences(environ=environ)
    except ValueError as exc:
        # A corrupt/unreadable config.toml now raises loudly from
        # load_preferences (ConfigParseError, a ValueError subclass) instead
        # of the legacy config.env reader's silent "treat as absent". This
        # is reached from the AppKit main thread on a left-click of the
        # menu-bar bunny, so report it as a degraded "remote, unknown URL"
        # row rather than letting the exception kill the About panel open.
        logger.warning("could not load server preferences for About panel: %s", exc)
    mode: Literal["local", "remote"] | None = None
    base_url = ""
    if prefs is not None:
        mode = prefs.mode
        base_url = prefs.base_url
    if not base_url:
        try:
            base_url = resolve_base_url(
                environ=environ,
                persist=False,
                allow_prompt=False,
            )
        except ValueError as exc:
            # Same corrupt/unreadable config.toml can also surface here
            # (get_config_value -> read_toml_document), so guard this
            # fallback too instead of only the load_preferences call above.
            logger.warning("could not resolve server base_url for About panel: %s", exc)
            base_url = DEFAULT_BASE_URL
    if mode is None:
        mode = "local" if _is_loopback_url(base_url) else "remote"
    label = "Local server" if mode == "local" else "Remote server"
    health = fetch_health(base_url)
    server_build_label = format_build_label(health) if health.ok else None
    server_skew: ServerSkew = classify_server_skew(health) if health.ok else "unknown"
    return AboutRuntimeInfo(
        bookmarks_display=display_user_path(path),
        bookmarks_uri=bookmarks_uri,
        github_display=github_display,
        github_url=github_url,
        local_build_label=_local_build_label(),
        self_stale=spotty_self_stale(),
        server_agent_installed=_server_agent_installed(),
        server_build_label=server_build_label,
        server_display=f"{label} · {base_url}",
        server_mode=mode,
        server_skew=server_skew,
        server_url=base_url,
        # Only a local server runs from this machine's LaunchAgent; a leftover
        # plist from an earlier local setup says nothing about a remote server.
        server_origin=_server_origin(base_url) if mode == "local" else None,
    )


def open_path_in_text_editor(
    path: Path,
    *,
    run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    start_file: Callable[[Path], None] | None = None,
) -> bool:
    """Open *path* in the default text editor (``open -t`` on macOS).

    On Windows, ``os.startfile`` has no ``CompletedProcess`` return (it
    just launches the registered handler), so it gets its own injectable
    seam rather than being unified with *run*.
    """
    if sys.platform == "win32":
        starter = start_file if start_file is not None else os.startfile
        try:
            starter(path)
        except OSError:
            return False
        return True
    runner = run if run is not None else subprocess.run
    try:
        # ``open`` only exists on macOS, so as_posix() keeps this argument
        # forward-slash regardless of the host OS running this function
        # (e.g. under test on Windows).
        completed = runner(
            ["open", "-t", path.as_posix()],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except OSError, subprocess.TimeoutExpired:
        return False
    return completed.returncode == 0


_WINDOWS_DRIVE_FILE_PATH = re.compile(r"^/[A-Za-z]:/")


def path_from_file_uri(uri: str) -> Path | None:
    """Return a filesystem path for a ``file:`` URI, or None.

    ``Path.as_uri()`` on a Windows path produces ``file:///C:/...``, so
    ``urlparse`` hands back a path with a leading slash still in front of
    the drive letter (``/C:/...``) -- strip it so the drive is parsed as
    a drive rather than becoming an unopenable path.
    """
    parsed = urlparse(uri.strip())
    if parsed.scheme != "file" or not parsed.path:
        return None
    raw_path = unquote(parsed.path)
    if _WINDOWS_DRIVE_FILE_PATH.match(raw_path):
        raw_path = raw_path[1:]
    return Path(raw_path)


def server_skew_message(runtime: AboutRuntimeInfo) -> str | None:
    """Return the About-panel build-skew warning, or None when aligned/unknowable.

    Self-staleness (this running overlay predates what's now installed)
    takes priority: it explains a skew this process itself would otherwise
    misattribute to the server, and it never requires touching the server.

    A remote server is deployed independently of this machine, so skew there
    is advisory. A local server is expected to track this install, so name
    the command that realigns it.
    """
    if runtime.self_stale:
        return (
            "This Spotty Bunny process is running an older build than what's "
            "installed. Restart it: choose Upgrade from the 🐰 menu (or run "
            "bunnify spotty-bunny upgrade)."
        )
    if runtime.server_skew == "match":
        return None
    if runtime.server_skew == "unknown" and runtime.server_build_label is None:
        # Server unreachable: there is no build to compare.
        return None
    server_build = f"Server build {runtime.server_build_label or 'unknown build'}"
    local_build = f"this install's {runtime.local_build_label}"
    if runtime.server_skew == "unknown":
        return (
            f"{server_build} ({runtime.server_mode}) differs from {local_build}, "
            "but which is newer can't be determined. No upgrade is suggested."
        )
    if runtime.server_skew == "server_ahead":
        # Warning only: nothing on this machine can be upgraded to match.
        return (
            f"{server_build} ({runtime.server_mode}) is newer than {local_build}. "
            "No upgrade is available for this install."
        )
    if runtime.server_mode == "remote":
        return (
            f"{server_build} (remote) differs from {local_build}. Upgrading here "
            "cannot change it; redeploy the server if features look out of date."
        )
    if runtime.server_agent_installed:
        from app.server_agent import server_upgrade_hint

        return (
            f"{server_build} (local) differs from {local_build}. "
            f"{server_upgrade_hint(runtime.server_origin)}"
        )
    return (
        f"{server_build} (local) differs from {local_build}. "
        "Run: bunnify-server --stop (the next bunnify command starts this build)."
    )


_GIT_REMOTE_TIMEOUT_S = 2
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _git_origin_url(workdir: Path) -> str | None:
    try:
        completed = subprocess.run(
            ["git", "-C", str(workdir), "remote", "get-url", "origin"],
            capture_output=True,
            check=False,
            text=True,
            timeout=_GIT_REMOTE_TIMEOUT_S,
        )
    except OSError, subprocess.TimeoutExpired:
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout.strip() or None


def _is_loopback_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in _LOOPBACK_HOSTS


def _local_build_label() -> str:
    version, commit = get_build_info()
    return build_label(version, commit, get_commit_timestamp())


def _server_origin(base_url: str) -> ServerOrigin | None:
    """The LaunchAgent's origin, only when it serves the server at *base_url*.

    Local mode does not prove the configured server belongs to the installed
    LaunchAgent (a setup can reuse a server on another port), so the plist's
    port must match the URL's before its program is called that server's origin.
    """
    if not _server_agent_installed():
        return None
    from app.server_agent import describe_server_origin

    origin = describe_server_origin()
    if origin is None:
        return None
    try:
        url_port = urlparse(base_url).port
    except ValueError:
        return None
    return origin if url_port == origin.port else None


def _server_agent_installed() -> bool:
    if sys.platform != "darwin":
        return False
    from app.server_agent import is_agent_installed

    return is_agent_installed()


def _workdir_containing_git(path: Path) -> Path | None:
    current = path.expanduser()
    try:
        current = current.resolve(strict=False)
    except OSError, RuntimeError:
        pass
    if not current.is_dir():
        current = current.parent
    for candidate in (current, *current.parents):
        if (candidate / ".git").exists():
            return candidate
    return None
