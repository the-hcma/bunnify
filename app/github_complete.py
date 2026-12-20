"""GitHub-backed parameter completions via the REST API (fail-soft)."""

from __future__ import annotations

import http.client
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from app.completion_spec import ParamCompleteSpec, repo_arg_from_filled

logger = logging.getLogger(__name__)

ConfirmInstallFn = Callable[[str], bool]

_CACHE_TTL_SECONDS = 300.0
_DEFAULT_TIMEOUT_SECONDS = 8.0
_GH_BREW_INSTALL_TIMEOUT_SECONDS = 600.0
_GH_TOKEN_TIMEOUT_SECONDS = 8.0
_GH_LOGIN_TIMEOUT_SECONDS = 600.0
_NEGATIVE_TOKEN_TTL_SECONDS = 60.0
_PERSIST_VERSION = 1
_REPO_PARAM_NAMES = frozenset({"org_repo", "repo", "repository"})
_PR_PARAM_NAMES = frozenset(
    {"number", "pr", "pr_id", "pr_number", "pull", "pull_number"}
)
_ISSUE_PARAM_NAMES = frozenset({"issue", "issue_id", "issue_num", "issue_number"})
_API_ROOT = "https://api.github.com"
_AUTH_WARN_THROTTLE_SECONDS = 900.0
_FORBIDDEN_STATUS = 403
_INVALID_TOKEN_STATUS = 401
_UNSET = object()
_WARN_THROTTLE_SECONDS = 60.0

GITHUB_AUTH_NEEDED_MESSAGE = "GitHub auth needed — run: gh auth login"

_cache: dict[str, tuple[float, list[str]]] = {}
_cache_lock = threading.RLock()
_token_cache: Any = _UNSET
_token_cache_expires_at: float = 0.0
_refresh_thread: threading.Thread | None = None
_warn_throttle: dict[str, float] = {}

_GITHUB_ORG_REPO = re.compile(
    r"github\.com/([^/#{}]+)/#\{repo\}",
    re.IGNORECASE,
)

GhRunner = Callable[..., subprocess.CompletedProcess[str]]


def default_github_completion_cache_path() -> Path:
    """``~/scratch/bunnify/github-completions.json`` (create parents on save)."""
    return Path.home() / "scratch" / "bunnify" / "github-completions.json"


def infer_fixed_github_org(url_template: str) -> str | None:
    """Return a fixed org/owner when the template is ``…/ORG/#{repo}…``."""
    match = _GITHUB_ORG_REPO.search(url_template)
    if match is None:
        return None
    return match.group(1)


def invalidate_github_token_cache() -> None:
    """Drop the cached ``gh auth token`` so the next lookup can see a new login."""
    global _token_cache, _token_cache_expires_at
    _token_cache = _UNSET
    _token_cache_expires_at = 0.0


def _cache_get(key: str) -> list[str] | None:
    with _cache_lock:
        hit = _cache.get(key)
        if hit is None:
            return None
        expires_at, values = hit
        if time.monotonic() >= expires_at:
            _cache.pop(key, None)
            return None
        return list(values)


def _cache_set(key: str, values: list[str]) -> None:
    with _cache_lock:
        _cache[key] = (time.monotonic() + _CACHE_TTL_SECONDS, list(values))


def _warn_github_rest_failure(
    path: str,
    status: object,
    exc: BaseException,
    *,
    key_prefix: str,
) -> None:
    """Log a GitHub REST failure, collapsing 401/403 into one throttled warning."""
    if status == _INVALID_TOKEN_STATUS:
        invalidate_github_token_cache()
        _warn_throttled(
            "github-auth:401",
            "GitHub token invalid (HTTP %s); replace or unset GITHUB_TOKEN/"
            "GH_TOKEN, or refresh credentials with: gh auth login",
            status,
            window_s=_AUTH_WARN_THROTTLE_SECONDS,
        )
        return
    if status == _FORBIDDEN_STATUS:
        _warn_throttled(
            "github-auth:403",
            "GitHub request forbidden (HTTP %s); check token scopes, SSO "
            "authorization, or rate limits",
            status,
            window_s=_AUTH_WARN_THROTTLE_SECONDS,
        )
        return
    suffix = f":{status}" if status is not None else ""
    _warn_throttled(
        f"{key_prefix}:{path}{suffix}",
        "GitHub REST GET %s failed: %s",
        path,
        exc,
    )


def _warn_throttled(
    key: str,
    message: str,
    *args: object,
    window_s: float | None = None,
) -> None:
    """Emit ``logger.warning`` at most once per key within the throttle window."""
    now = time.monotonic()
    window = _WARN_THROTTLE_SECONDS if window_s is None else window_s
    with _cache_lock:
        expires_at = _warn_throttle.get(key)
        if expires_at is not None and now < expires_at:
            return
        _warn_throttle[key] = now + window
    logger.warning(message, *args)


_NAME_SPLIT = re.compile(r"[/_\-.]+")


def filter_completion_names(names: Iterable[str], prefix: str) -> list[str]:
    """
    Filter and rank names for Tab completion.

    Matches are case-insensitive. Ranking (best first):
    1. full-string prefix
    2. path/segment prefix (``/``, ``_``, ``-``, ``.``)
    3. full-string substring
    4. segment substring

    So ``domes`` matches ``domesti-bot`` and ``the-hcma/domesti-bot``.
    """
    needle = prefix.strip().lower()
    if not needle:
        return list(names)

    ranked: list[tuple[int, int, str]] = []
    for index, name in enumerate(names):
        lowered = name.lower()
        if lowered.startswith(needle):
            rank = 0
        else:
            segments = [part for part in _NAME_SPLIT.split(lowered) if part]
            if any(part.startswith(needle) for part in segments):
                rank = 1
            elif needle in lowered:
                rank = 2
            elif any(needle in part for part in segments):
                rank = 3
            else:
                continue
        ranked.append((rank, index, name))
    ranked.sort(key=lambda item: (item[0], item[1]))
    return [name for _rank, _index, name in ranked]


def _cache_snapshot() -> dict[str, list[str]]:
    with _cache_lock:
        return {key: list(values) for key, (_expires, values) in _cache.items()}


def _cache_counts() -> dict[str, int]:
    snapshot = _cache_snapshot()
    org_keys = [key for key in snapshot if key.startswith("orgs:")]
    repo_keys = [key for key in snapshot if key.startswith("repos:")]
    # Prefer the largest list when multiple limit/org variants exist. Summing
    # would double-count: ``repos:*`` (full_name) overlaps org short-name lists.
    orgs = max((len(snapshot[key]) for key in org_keys), default=0)
    repos = max((len(snapshot[key]) for key in repo_keys), default=0)
    return {"orgs": orgs, "repos": repos, "entries": len(snapshot)}


def can_offer_gh_install() -> bool:
    """True when an admin user can run ``brew install gh``."""
    return user_is_admin() and shutil.which("brew") is not None


def clear_github_completion_cache() -> None:
    """Test helper: drop in-process completion + token caches."""
    global _token_cache, _token_cache_expires_at
    with _cache_lock:
        _cache.clear()
        _warn_throttle.clear()
    _token_cache = _UNSET
    _token_cache_expires_at = 0.0


def entries_need_github_completion(entries: Iterable[Any]) -> bool:
    """True when any bookmark declares GitHub-backed Tab completion."""
    for entry in entries:
        complete = getattr(entry, "complete", None)
        if complete:
            return True
    return False


def gh_install_guidance() -> str:
    """User-facing text when ``gh`` is missing and no env token is set."""
    parts = [
        "GitHub Tab completion needs the GitHub CLI (gh) or GITHUB_TOKEN / GH_TOKEN",
        "Install: brew install gh",
        "Then: gh auth login",
    ]
    if sys.platform == "darwin" and shutil.which("brew") is None:
        parts.insert(1, "Homebrew: https://brew.sh")
    return " · ".join(parts)


def gh_is_available() -> bool:
    """True when ``resolve_gh_executable`` points at a runnable binary."""
    resolved = resolve_gh_executable()
    if resolved != "gh":
        path = Path(resolved)
        try:
            return path.is_file() and os.access(path, os.X_OK)
        except OSError:
            return False
    return shutil.which("gh") is not None


def load_github_completion_cache(
    path: Path | None = None,
) -> dict[str, int]:
    """
    Load a previously persisted completion snapshot into memory.

    Entries are treated as immediately usable (fresh in-process TTL) even if
    the on-disk file is older — a background refresh updates them later.
    """
    cache_path = path if path is not None else default_github_completion_cache_path()
    try:
        raw = cache_path.read_text(encoding="utf-8")
        payload = json.loads(raw)
    except FileNotFoundError:
        return {"orgs": 0, "repos": 0, "entries": 0}
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        logger.debug("failed to load completion cache %s: %s", cache_path, exc)
        return {"orgs": 0, "repos": 0, "entries": 0}

    if not isinstance(payload, dict) or payload.get("version") != _PERSIST_VERSION:
        logger.debug("ignoring incompatible completion cache at %s", cache_path)
        return {"orgs": 0, "repos": 0, "entries": 0}

    entries = payload.get("entries")
    if not isinstance(entries, dict):
        return {"orgs": 0, "repos": 0, "entries": 0}

    loaded = 0
    with _cache_lock:
        for key, values in entries.items():
            if not isinstance(key, str) or not isinstance(values, list):
                continue
            # PR/issue lists are session-volatile; never restore them from disk.
            if key.startswith(("prs:", "issues:")):
                continue
            names = [item for item in values if isinstance(item, str)]
            _cache[key] = (time.monotonic() + _CACHE_TTL_SECONDS, names)
            loaded += 1
    logger.debug("loaded %s completion cache entries from %s", loaded, cache_path)
    return _cache_counts()


def save_github_completion_cache(
    path: Path | None = None,
) -> Path | None:
    """Persist org/repo completion snapshot under ``~/scratch/bunnify/``."""
    cache_path = path if path is not None else default_github_completion_cache_path()
    # Only orgs/repos belong on disk; PR/issue numbers go stale across sessions.
    snapshot = {
        key: values
        for key, values in _cache_snapshot().items()
        if key.startswith(("orgs:", "repos:"))
    }
    payload = {
        "version": _PERSIST_VERSION,
        "updated_at": time.time(),
        "entries": snapshot,
    }
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = cache_path.with_suffix(f"{cache_path.suffix}.tmp")
        tmp_path.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        tmp_path.replace(cache_path)
    except OSError as exc:
        logger.debug("failed to save completion cache %s: %s", cache_path, exc)
        return None
    return cache_path


def github_completion_unavailable_message(
    *,
    environ: dict[str, str] | None = None,
) -> str:
    """User-facing text when GitHub Tab completion cannot authenticate."""
    if github_token_from_environ(environ):
        return GITHUB_AUTH_NEEDED_MESSAGE
    if not gh_is_available():
        return gh_install_guidance()
    return GITHUB_AUTH_NEEDED_MESSAGE


def github_doctor_report(
    *,
    opener: Any | None = None,
    overlay_credentials: bool = False,
    runner: GhRunner | None = None,
    timeout: float = _DEFAULT_TIMEOUT_SECONDS,
    token: str | None = None,
) -> tuple[list[str], bool]:
    """Return doctor lines for GitHub Tab-completion auth, and whether it failed.

    A missing token is reported as a hint (completion is optional). A present
    token that GitHub rejects with 401 is a problem: doctor exits non-zero.
    HTTP 403 is also a problem, but it is not treated as an invalid token:
    scopes, SSO, or rate limits can produce the same status.
    *overlay_credentials* also checks the LaunchAgent ``gh`` login, which the
    shell token does not cover. Leave it false when Spotty Bunny is absent.
    """
    if token is None:
        return _github_doctor_report_for_credentials(
            opener=opener,
            overlay_credentials=overlay_credentials,
            runner=runner,
            timeout=timeout,
        )
    return _github_doctor_check_token(token, opener=opener, timeout=timeout)


def github_token_from_environ(
    environ: dict[str, str] | None = None,
) -> str | None:
    """Return a GitHub token from standard env vars, if set."""
    env = environ if environ is not None else os.environ
    for name in ("GITHUB_TOKEN", "GH_TOKEN"):
        value = (env.get(name) or "").strip()
        if value:
            return value
    return None


def param_needs_github_auth(
    param_name: str,
    complete: Mapping[str, ParamCompleteSpec] | None = None,
) -> bool:
    """True when *param_name* is completed via the GitHub REST API.

    When a ``complete`` map is attached (including an empty one), only declared
    specs count — generic names like ``number`` / ``repo`` alone must not light
    up GitHub auth UX. Name heuristics apply only when *complete* is omitted.
    """
    if complete is not None:
        return complete.get(param_name) is not None
    name = param_name.lower()
    return (
        name in _REPO_PARAM_NAMES
        or name in _PR_PARAM_NAMES
        or name in _ISSUE_PARAM_NAMES
    )


def _run_gh(
    args: Sequence[str],
    *,
    timeout: float,
    runner: GhRunner | None = None,
    capture_output: bool = True,
    environ: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    run = runner or subprocess.run
    gh_path = None if environ is None else environ.get("PATH")
    kwargs: dict[str, Any] = {
        "args": [resolve_gh_executable(path=gh_path), *args],
        "text": True,
        "timeout": timeout,
        "check": False,
    }
    if capture_output:
        kwargs["capture_output"] = True
    if environ is not None:
        kwargs["env"] = dict(environ)
    return run(**kwargs)


def github_token_from_gh(
    *,
    runner: GhRunner | None = None,
    timeout: float = _GH_TOKEN_TIMEOUT_SECONDS,
    warn: bool = True,
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """Return the token from ``gh auth token`` when the CLI is logged in."""
    try:
        completed = _run_gh(
            ["auth", "token", "--hostname", "github.com"],
            timeout=timeout,
            runner=runner,
            capture_output=True,
            environ=environ,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        if warn:
            _warn_throttled(
                "gh-auth-token-exc",
                "gh auth token failed: %s",
                exc,
            )
        logger.debug("gh auth token failed: %s", exc, exc_info=True)
        return None
    if completed.returncode != 0:
        stderr = (completed.stderr or "").strip()
        if warn:
            _warn_throttled(
                "gh-auth-token-exit",
                "gh auth token exited %s%s",
                completed.returncode,
                f": {stderr}" if stderr else "",
            )
        logger.debug("gh auth token exited %s: %s", completed.returncode, stderr)
        return None
    token = (completed.stdout or "").strip()
    return token or None


def resolve_gh_executable(*, path: str | None = None) -> str:
    """Return an absolute ``gh`` path when possible (LaunchAgent-safe PATH)."""
    found = shutil.which("gh") if path is None else shutil.which("gh", path=path)
    if found:
        return found
    # An explicit PATH is the LaunchAgent search path. Do not fall back to a
    # gh the shell can see but that agent cannot.
    if path is not None:
        return "gh"
    for candidate in (
        Path("/opt/homebrew/bin/gh"),
        Path("/usr/local/bin/gh"),
        Path.home() / ".local" / "bin" / "gh",
    ):
        try:
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return str(candidate)
        except OSError:
            continue
    return "gh"


def install_gh_via_homebrew(
    *,
    brew: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> bool:
    """Run ``brew install gh`` and return whether ``gh`` is then available."""
    brew_bin = brew or shutil.which("brew")
    if brew_bin is None:
        logger.info("Homebrew not found; cannot install gh")
        return False
    run = runner or subprocess.run
    try:
        completed = run(
            [brew_bin, "install", "gh"],
            text=True,
            timeout=_GH_BREW_INSTALL_TIMEOUT_SECONDS,
            check=False,
            capture_output=True,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.info("brew install gh failed: %s", exc)
        return False
    if completed.returncode != 0:
        stderr = (completed.stderr or "").strip()
        logger.info("brew install gh exited %s: %s", completed.returncode, stderr)
        return False
    return gh_is_available()


def resolve_github_token(
    *,
    environ: dict[str, str] | None = None,
    runner: GhRunner | None = None,
    use_cache: bool = True,
    monotonic: Callable[[], float] | None = None,
    negative_ttl_seconds: float = _NEGATIVE_TOKEN_TTL_SECONDS,
    warn: bool = True,
) -> str | None:
    """
    Resolve a GitHub token for completion API calls.

    Precedence: ``GITHUB_TOKEN`` / ``GH_TOKEN`` → ``gh auth token``.

    Successful tokens are cached for the process lifetime. A missing token is
    cached only for ``negative_ttl_seconds`` so a later ``gh auth login`` is
    picked up without restarting the process.
    """
    global _token_cache, _token_cache_expires_at
    env_token = github_token_from_environ(environ)
    if env_token:
        return env_token
    now = (monotonic or time.monotonic)()
    if use_cache and _token_cache is not _UNSET:
        if isinstance(_token_cache, str):
            return _token_cache
        if now < _token_cache_expires_at:
            return None
    token = github_token_from_gh(runner=runner, warn=warn)
    if use_cache:
        if token:
            _token_cache = token
            _token_cache_expires_at = 0.0
        else:
            _token_cache = None
            _token_cache_expires_at = now + negative_ttl_seconds
            if warn:
                _warn_throttled(
                    "github-token-missing",
                    "GitHub Tab completion has no token — set GITHUB_TOKEN / "
                    "GH_TOKEN or run: gh auth login",
                )
    return token


def ensure_github_authenticated(
    *,
    interactive: bool = False,
    environ: dict[str, str] | None = None,
    runner: GhRunner | None = None,
    confirm_install: ConfirmInstallFn | None = None,
    brew_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> str | None:
    """
    Return a usable GitHub token, optionally installing ``gh`` / logging in.

    When ``interactive`` is true and no token is available:

    - If ``gh`` is missing and the user is an admin with Homebrew, optionally
      offer ``brew install gh`` (via ``confirm_install``).
    - Then launch the browser-oriented ``gh auth login`` flow.
    """
    global _token_cache, _token_cache_expires_at
    token = resolve_github_token(environ=environ, runner=runner)
    if token:
        return token
    if not interactive:
        return None
    if not gh_is_available():
        logger.info("%s", gh_install_guidance())
        if not can_offer_gh_install():
            return None
        prompt = (
            "GitHub CLI (gh) is required for repo Tab completion. "
            "Install with Homebrew now (brew install gh)?"
        )
        confirm = confirm_install or (lambda _message: False)
        if not confirm(prompt):
            return None
        if not install_gh_via_homebrew(runner=brew_runner):
            return None
    logger.info("No GitHub token found; starting gh auth login")
    try:
        completed = _run_gh(
            [
                "auth",
                "login",
                "--hostname",
                "github.com",
                "--git-protocol",
                "https",
                "--web",
            ],
            timeout=_GH_LOGIN_TIMEOUT_SECONDS,
            runner=runner,
            capture_output=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.debug("gh auth login failed: %s", exc, exc_info=True)
        return None
    if completed.returncode != 0:
        logger.debug("gh auth login exited %s", completed.returncode)
        return None
    _token_cache = _UNSET
    _token_cache_expires_at = 0.0
    return resolve_github_token(environ=environ, runner=runner, use_cache=True)


def user_is_admin() -> bool:
    """True for root or macOS users in the ``admin`` group."""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        return True
    if sys.platform != "darwin":
        return False
    try:
        import grp
        import pwd

        username = pwd.getpwuid(os.getuid()).pw_name
        return username in grp.getgrnam("admin").gr_mem
    except KeyError, OSError:
        return False


def warn_github_completion(key: str, message: str, *args: object) -> None:
    """Emit a throttled WARNING for GitHub completion UX (no token material)."""
    _warn_throttled(key, message, *args)


def _github_doctor_check_token(
    auth: str,
    *,
    opener: Any | None,
    timeout: float,
    label: str = "token",
) -> tuple[list[str], bool]:
    """Probe GitHub with *auth* and return doctor lines for that credential."""
    if not auth:
        return ([f"{label}: missing (Tab completion needs gh auth login)"], False)
    if not _github_token_header_safe(auth):
        return (
            [
                f"{label}: malformed",
                "problem: GitHub token is malformed; replace or unset "
                "GITHUB_TOKEN/GH_TOKEN, or refresh credentials with: "
                "gh auth login",
            ],
            True,
        )
    user_lines, user_failed, user_ok = _github_doctor_probe(
        "/user", auth, label=label, opener=opener, timeout=timeout
    )
    if not user_ok:
        return user_lines, user_failed
    org_lines, org_failed, org_ok = _github_doctor_probe(
        "/user/orgs", auth, label=label, opener=opener, timeout=timeout
    )
    if not org_ok:
        return org_lines, org_failed
    return ([f"{label}: ok"], False)


def _github_doctor_probe(
    path: str,
    auth: str,
    *,
    label: str,
    opener: Any | None,
    timeout: float,
) -> tuple[list[str], bool, bool]:
    """GET *path*. Returns ``(lines, failed, ok)``."""
    request = urllib.request.Request(
        f"{_API_ROOT}{path}",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {auth}",
            "User-Agent": "bunnify-cli",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        method="GET",
    )
    open_url = opener or urllib.request.urlopen
    try:
        with open_url(request, timeout=timeout) as response:
            response.read()
        return ([], False, True)
    except urllib.error.HTTPError as exc:
        if exc.code == _INVALID_TOKEN_STATUS:
            return (
                [
                    f"{label}: invalid",
                    "problem: GitHub token invalid; replace or unset "
                    "GITHUB_TOKEN/GH_TOKEN, or refresh credentials with: "
                    "gh auth login",
                ],
                True,
                False,
            )
        if exc.code == _FORBIDDEN_STATUS:
            return (
                [
                    f"{label}: forbidden",
                    "problem: GitHub API returned HTTP 403; check token scopes, "
                    "SSO authorization, or rate limits",
                ],
                True,
                False,
            )
        return ([f"{label}: unknown (GitHub API HTTP {exc.code})"], False, False)
    except (
        ValueError,
        http.client.HTTPException,
        urllib.error.URLError,
        TimeoutError,
        OSError,
    ):
        return ([f"{label}: unknown (GitHub API request failed)"], False, False)


def _github_doctor_report_for_credentials(
    *,
    opener: Any | None,
    overlay_credentials: bool,
    runner: GhRunner | None,
    timeout: float,
) -> tuple[list[str], bool]:
    """Check the shell token and, when asked, the LaunchAgent ``gh`` login."""
    if sys.platform != "darwin" or not overlay_credentials:
        auth = resolve_github_token(runner=runner, warn=False)
        if not auth:
            return (["token: missing (Tab completion needs gh auth login)"], False)
        return _github_doctor_check_token(auth, opener=opener, timeout=timeout)
    # Shell completion uses the shell env and the shell gh login. Do not let
    # the process cache, filled by that lookup, stand in for the LaunchAgent.
    shell = resolve_github_token(runner=runner, warn=False, use_cache=False)
    shell_from_env = github_token_from_environ()
    overlay_env = _launch_agent_gh_environ()
    # The LaunchAgent plist sets PATH only. Shell tokens, GH_CONFIG_DIR, and
    # the shell PATH are not part of that login.
    overlay = github_token_from_gh(runner=runner, warn=False, environ=overlay_env)
    if shell and overlay and shell == overlay:
        return _github_doctor_check_token(shell, opener=opener, timeout=timeout)
    if shell and overlay:
        shell_lines, shell_failed = _github_doctor_check_token(
            shell, opener=opener, timeout=timeout, label="shell token"
        )
        overlay_lines, overlay_failed = _github_doctor_check_token(
            overlay, opener=opener, timeout=timeout, label="overlay token"
        )
        return shell_lines + overlay_lines, shell_failed or overlay_failed
    if shell:
        lines, failed = _github_doctor_check_token(
            shell, opener=opener, timeout=timeout, label="shell token"
        )
        if shell_from_env:
            lines.append(
                "problem: Spotty Bunny does not inherit GITHUB_TOKEN/GH_TOKEN; "
                "the LaunchAgent uses gh auth token"
            )
        else:
            lines.append("problem: Spotty Bunny LaunchAgent gh auth token is missing")
        return lines, True
    if overlay:
        overlay_lines, overlay_failed = _github_doctor_check_token(
            overlay, opener=opener, timeout=timeout, label="overlay token"
        )
        return (
            ["token: missing (Tab completion needs gh auth login)", *overlay_lines],
            overlay_failed,
        )
    return (["token: missing (Tab completion needs gh auth login)"], False)


def _github_get_json(
    path: str,
    *,
    query: dict[str, str] | None = None,
    token: str | None = None,
    timeout: float = _DEFAULT_TIMEOUT_SECONDS,
    opener: Any | None = None,
    runner: GhRunner | None = None,
) -> Any | None:
    """GET a GitHub REST path. Return parsed JSON, or ``None`` on failure."""
    auth = token if token is not None else resolve_github_token(runner=runner)
    if not auth:
        return None
    if not _github_token_header_safe(auth):
        _warn_throttled(
            "github-token-malformed",
            "GitHub token is malformed; replace or unset GITHUB_TOKEN/GH_TOKEN",
        )
        return None
    params = urllib.parse.urlencode(query or {})
    url = f"{_API_ROOT}{path}"
    if params:
        url = f"{url}?{params}"
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {auth}",
            "User-Agent": "bunnify-cli",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        method="GET",
    )
    open_url = opener or urllib.request.urlopen
    try:
        with open_url(request, timeout=timeout) as response:
            body = response.read().decode("utf-8")
            return json.loads(body)
    except (
        urllib.error.HTTPError,
        urllib.error.URLError,
        TimeoutError,
        json.JSONDecodeError,
        UnicodeDecodeError,
        OSError,
    ) as exc:
        status = getattr(exc, "code", None)
        _warn_github_rest_failure(path, status, exc, key_prefix="github-get")
        logger.debug("GitHub REST GET %s failed: %s", path, exc, exc_info=True)
        return None
    except ValueError:
        _warn_throttled(
            "github-get-value-error",
            "GitHub REST GET %s failed",
            path,
        )
        return None


def _github_get_owner_repos_json(
    scope: str,
    owner: str,
    *,
    query: dict[str, str],
    token: str | None = None,
    timeout: float = _DEFAULT_TIMEOUT_SECONDS,
    opener: Any | None = None,
    runner: GhRunner | None = None,
) -> tuple[Any | None, bool]:
    """GET ``/{scope}/{owner}/repos``. Returns ``(payload, was_not_found)``."""
    auth = token if token is not None else resolve_github_token(runner=runner)
    if not auth:
        return None, False
    if not _github_token_header_safe(auth):
        _warn_throttled(
            "github-token-malformed",
            "GitHub token is malformed; replace or unset GITHUB_TOKEN/GH_TOKEN",
        )
        return None, False
    params = urllib.parse.urlencode(query)
    path = f"/{scope}/{urllib.parse.quote(owner)}/repos?{params}"
    url = f"{_API_ROOT}{path}"
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {auth}",
            "User-Agent": "bunnify-cli",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        method="GET",
    )
    open_url = opener or urllib.request.urlopen
    try:
        with open_url(request, timeout=timeout) as response:
            body = response.read().decode("utf-8")
            return json.loads(body), False
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None, True
        _warn_github_rest_failure(path, exc.code, exc, key_prefix="github-owner-repos")
        logger.debug("GitHub REST GET %s failed: %s", path, exc, exc_info=True)
        return None, False
    except (
        urllib.error.URLError,
        TimeoutError,
        json.JSONDecodeError,
        UnicodeDecodeError,
        OSError,
    ) as exc:
        _warn_github_rest_failure(path, None, exc, key_prefix="github-owner-repos")
        logger.debug("GitHub REST GET %s failed: %s", path, exc, exc_info=True)
        return None, False
    except ValueError:
        _warn_throttled(
            "github-owner-repos-value-error",
            "GitHub REST GET %s failed",
            path,
        )
        return None, False


def _github_token_header_safe(token: str) -> bool:
    """True when *token* can be sent as an HTTP Authorization value."""
    return bool(token) and all(0x21 <= ord(char) <= 0x7E for char in token)


def _launch_agent_gh_environ() -> dict[str, str]:
    """Environment the Spotty Bunny LaunchAgent uses to run ``gh auth token``."""
    from app.spotty_bunny_agent import launchd_path_for_home

    home = Path.home()
    environ = {
        "HOME": str(home),
        "PATH": launchd_path_for_home(home),
    }
    user = os.environ.get("USER") or os.environ.get("LOGNAME")
    if user:
        environ["LOGNAME"] = user
        environ["USER"] = user
    return environ


def list_github_orgs(
    *,
    prefix: str = "",
    limit: int = 100,
    token: str | None = None,
    opener: Any | None = None,
    runner: GhRunner | None = None,
    force_refresh: bool = False,
) -> list[str]:
    """List organization logins visible to the authenticated user."""
    cache_key = f"orgs:{limit}"
    cached = None if force_refresh else _cache_get(cache_key)
    if cached is None:
        per_page = min(max(limit, 1), 100)
        payload = _github_get_json(
            "/user/orgs",
            query={"per_page": str(per_page)},
            token=token,
            opener=opener,
            runner=runner,
        )
        if payload is None:
            return []
        names: list[str] = []
        if isinstance(payload, list):
            for item in payload:
                if isinstance(item, dict) and isinstance(item.get("login"), str):
                    names.append(item["login"])
        cached = names[:limit]
        _cache_set(cache_key, cached)

    needle = prefix.lower()
    return filter_completion_names(cached, needle)


def list_github_repos(
    *,
    org: str | None = None,
    prefix: str = "",
    limit: int = 100,
    token: str | None = None,
    opener: Any | None = None,
    runner: GhRunner | None = None,
    force_refresh: bool = False,
) -> list[str]:
    """List repo names (short when ``org`` set, else ``owner/name``)."""
    cache_key = f"repos:{org or '*'}:{limit}"
    cached = None if force_refresh else _cache_get(cache_key)
    if cached is None:
        per_page = min(max(limit, 1), 100)
        if org:
            repo_query = {
                "per_page": str(per_page),
                "type": "all",
                "sort": "full_name",
            }
            payload, not_found = _github_get_owner_repos_json(
                "orgs",
                org,
                query=repo_query,
                token=token,
                opener=opener,
                runner=runner,
            )
            if not_found:
                payload, _ = _github_get_owner_repos_json(
                    "users",
                    org,
                    query=repo_query,
                    token=token,
                    opener=opener,
                    runner=runner,
                )
            if payload is None:
                return []
            names: list[str] = []
            if isinstance(payload, list):
                for item in payload:
                    if isinstance(item, dict) and isinstance(item.get("name"), str):
                        names.append(item["name"])
            cached = names[:limit]
        else:
            payload = _github_get_json(
                "/user/repos",
                query={
                    "per_page": str(per_page),
                    "affiliation": "owner,collaborator,organization_member",
                    "sort": "full_name",
                },
                token=token,
                opener=opener,
                runner=runner,
            )
            if payload is None:
                return []
            names = []
            if isinstance(payload, list):
                for item in payload:
                    if isinstance(item, dict) and isinstance(
                        item.get("full_name"), str
                    ):
                        names.append(item["full_name"])
            cached = names[:limit]
        _cache_set(cache_key, cached)

    return filter_completion_names(cached, prefix)


def list_open_pull_requests(
    repo: str,
    *,
    prefix: str = "",
    limit: int = 50,
    token: str | None = None,
    opener: Any | None = None,
    runner: GhRunner | None = None,
) -> list[str]:
    """List open PR numbers (as strings) for ``owner/name``."""
    if not repo or "/" not in repo:
        return []
    owner, name = repo.split("/", 1)
    if not owner or not name:
        return []
    cache_key = f"prs:{repo}:{limit}"
    cached = _cache_get(cache_key)
    if cached is None:
        per_page = min(max(limit, 1), 100)
        payload = _github_get_json(
            f"/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(name)}/pulls",
            query={
                "state": "open",
                "per_page": str(per_page),
                "sort": "updated",
                "direction": "desc",
            },
            token=token,
            opener=opener,
            runner=runner,
        )
        if payload is None:
            return []
        numbers: list[str] = []
        if isinstance(payload, list):
            for item in payload:
                if isinstance(item, dict) and isinstance(item.get("number"), int):
                    numbers.append(str(item["number"]))
        cached = numbers[:limit]
        _cache_set(cache_key, cached)

    needle = prefix.lower()
    return [num for num in cached if num.startswith(needle)]


def list_open_issues(
    repo: str,
    *,
    prefix: str = "",
    limit: int = 50,
    token: str | None = None,
    opener: Any | None = None,
    runner: GhRunner | None = None,
) -> list[str]:
    """List open issue numbers (as strings) for ``owner/name`` (excludes PRs)."""
    if not repo or "/" not in repo:
        return []
    owner, name = repo.split("/", 1)
    if not owner or not name:
        return []
    cache_key = f"issues:{repo}:{limit}"
    cached = _cache_get(cache_key)
    if cached is None:
        per_page = min(max(limit, 1), 100)
        payload = _github_get_json(
            f"/repos/{urllib.parse.quote(owner)}/{urllib.parse.quote(name)}/issues",
            query={
                "state": "open",
                "per_page": str(per_page),
                "sort": "updated",
                "direction": "desc",
            },
            token=token,
            opener=opener,
            runner=runner,
        )
        if payload is None:
            return []
        numbers: list[str] = []
        if isinstance(payload, list):
            for item in payload:
                if not isinstance(item, dict):
                    continue
                # The issues endpoint also returns PRs; skip those.
                if "pull_request" in item:
                    continue
                if isinstance(item.get("number"), int):
                    numbers.append(str(item["number"]))
        cached = numbers[:limit]
        _cache_set(cache_key, cached)

    needle = prefix.lower()
    return [num for num in cached if num.startswith(needle)]


def resolve_repo_for_pr(
    *,
    url_template: str,
    repo_arg: str,
    complete: Mapping[str, ParamCompleteSpec] | None = None,
    repo_param: str | None = None,
) -> str | None:
    """Build ``owner/name`` for PR listing from the template + typed repo token."""
    repo_arg = repo_arg.strip()
    if not repo_arg:
        return None
    if "/" in repo_arg:
        return repo_arg
    org = None
    if complete is not None and repo_param is not None:
        repo_spec = complete.get(repo_param)
        if repo_spec is not None:
            org = repo_spec.org
    if org is None:
        org = infer_fixed_github_org(url_template)
    if org:
        return f"{org}/{repo_arg}"
    return None


def _suggest_from_complete_spec(
    *,
    spec: ParamCompleteSpec,
    url_template: str,
    filled_args: list[str],
    prefix: str,
    complete: Mapping[str, ParamCompleteSpec] | None,
    token: str | None,
    opener: Any | None,
    runner: GhRunner | None,
) -> list[str]:
    if spec.kind == "github_org":
        return list_github_orgs(
            prefix=prefix, token=token, opener=opener, runner=runner
        )
    if spec.kind == "github_repo":
        return list_github_repos(
            org=spec.org,
            prefix=prefix,
            token=token,
            opener=opener,
            runner=runner,
        )
    if spec.kind == "github_pull_request":
        repo_token = (
            repo_arg_from_filled(
                url_template=url_template,
                filled_args=filled_args,
                repo_param=spec.repo_param or "",
            )
            if spec.repo_param
            else (filled_args[-1] if filled_args else "")
        )
        full_repo = resolve_repo_for_pr(
            url_template=url_template,
            repo_arg=repo_token,
            complete=complete,
            repo_param=spec.repo_param,
        )
        if full_repo is None:
            return []
        return list_open_pull_requests(
            full_repo, prefix=prefix, token=token, opener=opener, runner=runner
        )
    if spec.kind == "github_issue":
        repo_token = (
            repo_arg_from_filled(
                url_template=url_template,
                filled_args=filled_args,
                repo_param=spec.repo_param or "",
            )
            if spec.repo_param
            else (filled_args[-1] if filled_args else "")
        )
        full_repo = resolve_repo_for_pr(
            url_template=url_template,
            repo_arg=repo_token,
            complete=complete,
            repo_param=spec.repo_param,
        )
        if full_repo is None:
            return []
        return list_open_issues(
            full_repo, prefix=prefix, token=token, opener=opener, runner=runner
        )
    return []


def orgs_from_url_templates(url_templates: Iterable[str]) -> list[str]:
    """Unique fixed orgs inferred from bookmark URL templates."""
    seen: set[str] = set()
    ordered: list[str] = []
    for template in url_templates:
        org = infer_fixed_github_org(template)
        if org is None or org.lower() in seen:
            continue
        seen.add(org.lower())
        ordered.append(org)
    return ordered


def warm_github_completion_cache(
    *,
    url_templates: Iterable[str] | None = None,
    token: str | None = None,
    opener: Any | None = None,
    runner: GhRunner | None = None,
    persist_path: Path | None = None,
    persist: bool = True,
) -> dict[str, int]:
    """
    Prefetch orgs/repos the authenticated user can see.

    Warms:
    - ``/user/orgs``
    - ``/user/repos``
    - ``/orgs/{org}/repos`` for bookmark-fixed orgs and visible memberships

    When ``persist`` is true, writes the snapshot to
    ``~/scratch/bunnify/github-completions.json`` (creating parents as needed).
    """
    auth = token if token is not None else resolve_github_token(runner=runner)
    if not auth:
        return {"orgs": 0, "repos": 0, "entries": 0}

    orgs = list_github_orgs(
        token=auth, opener=opener, runner=runner, force_refresh=True
    )
    fixed = orgs_from_url_templates(url_templates or ())
    targets: list[str] = []
    seen: set[str] = set()
    for org in [*fixed, *orgs]:
        key = org.lower()
        if key in seen:
            continue
        seen.add(key)
        targets.append(org)

    repo_count = 0
    # Always warm the cross-org user repo list (owner/name form).
    repo_count += len(
        list_github_repos(
            org=None,
            token=auth,
            opener=opener,
            runner=runner,
            force_refresh=True,
        )
    )
    for org in targets:
        repo_count += len(
            list_github_repos(
                org=org,
                token=auth,
                opener=opener,
                runner=runner,
                force_refresh=True,
            )
        )
    counts = {"orgs": len(orgs), "repos": repo_count, "entries": len(_cache_snapshot())}
    if persist:
        save_github_completion_cache(path=persist_path)
    return counts


def bootstrap_github_completion_cache(
    *,
    url_templates: Iterable[str] | None = None,
    token: str | None = None,
    opener: Any | None = None,
    runner: GhRunner | None = None,
    persist_path: Path | None = None,
    refresh: bool = True,
    join_refresh: bool = False,
) -> dict[str, Any]:
    """
    Load a prior-session disk snapshot for immediate Tab use, then refresh
    in the background (eventual consistency).

    Startup does not wait on GitHub: callers get whatever was persisted under
    ``~/scratch/bunnify/`` from the last invocation, while a daemon thread
    re-queries and rewrites the file.
    """
    global _refresh_thread
    path = (
        persist_path
        if persist_path is not None
        else default_github_completion_cache_path()
    )
    loaded = load_github_completion_cache(path=path)
    templates = list(url_templates or ())

    def _refresh() -> None:
        global _refresh_thread
        try:
            warm_github_completion_cache(
                url_templates=templates,
                token=token,
                opener=opener,
                runner=runner,
                persist_path=path,
                persist=True,
            )
        except Exception as exc:  # noqa: BLE001 — background fail-soft
            logger.debug(
                "async completion cache refresh failed: %s", exc, exc_info=True
            )
        finally:
            with _cache_lock:
                if _refresh_thread is threading.current_thread():
                    _refresh_thread = None

    refreshing = False
    if refresh and token:
        # A daemon thread (not asyncio): the REPL uses a sync PromptSession, so
        # there is no running event loop to schedule a background coroutine on.
        with _cache_lock:
            existing = _refresh_thread
        if existing is not None and existing.is_alive():
            if join_refresh:
                # Finish the prior warm, then start one with *this* call's args.
                existing.join()
                with _cache_lock:
                    if _refresh_thread is existing:
                        _refresh_thread = None
            else:
                # Prior refresh still running; do not claim this call's params.
                return {
                    **loaded,
                    "refreshing": True,
                    "path": str(path),
                }
        thread = threading.Thread(
            target=_refresh,
            name="bunnify-github-completion-refresh",
            daemon=True,
        )
        with _cache_lock:
            _refresh_thread = thread
            thread.start()
            refreshing = True
        if join_refresh:
            thread.join()
            with _cache_lock:
                if _refresh_thread is thread:
                    _refresh_thread = None
            loaded = _cache_counts()

    return {
        **loaded,
        "refreshing": refreshing,
        "path": str(path),
    }


def wait_for_github_completion_refresh(*, timeout: float = 5.0) -> bool:
    """Block until the background refresh thread finishes (test helper)."""
    with _cache_lock:
        thread = _refresh_thread
    if thread is None:
        return True
    thread.join(timeout=timeout)
    return not thread.is_alive()


def suggest_param_values(
    *,
    param_name: str,
    url_template: str,
    filled_args: list[str],
    prefix: str,
    complete: Mapping[str, ParamCompleteSpec] | None = None,
    token: str | None = None,
    opener: Any | None = None,
    runner: GhRunner | None = None,
) -> list[str]:
    """Return completion candidates for the next unresolved placeholder."""
    if complete is not None:
        spec = complete.get(param_name)
        if spec is not None:
            return _suggest_from_complete_spec(
                spec=spec,
                url_template=url_template,
                filled_args=filled_args,
                prefix=prefix,
                complete=complete,
                token=token,
                opener=opener,
                runner=runner,
            )
    name = param_name.lower()
    if name in _REPO_PARAM_NAMES:
        org = infer_fixed_github_org(url_template)
        return list_github_repos(
            org=org, prefix=prefix, token=token, opener=opener, runner=runner
        )
    if name in _PR_PARAM_NAMES:
        repo_token = filled_args[-1] if filled_args else ""
        full_repo = resolve_repo_for_pr(
            url_template=url_template,
            repo_arg=repo_token,
            complete=complete,
        )
        if full_repo is None:
            return []
        return list_open_pull_requests(
            full_repo, prefix=prefix, token=token, opener=opener, runner=runner
        )
    if name in _ISSUE_PARAM_NAMES:
        repo_token = filled_args[-1] if filled_args else ""
        full_repo = resolve_repo_for_pr(
            url_template=url_template,
            repo_arg=repo_token,
            complete=complete,
        )
        if full_repo is None:
            return []
        return list_open_issues(
            full_repo, prefix=prefix, token=token, opener=opener, runner=runner
        )
    return []
