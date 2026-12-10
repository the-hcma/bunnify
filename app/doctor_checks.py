"""Doctor checks: a list of results, each with a state, a detail and a fix.

The shape follows rusty-jack's ``doctor``: every check has an id, a label, a
state (``ok``, ``warn``, ``FAIL``, ``skip`` or ``n/a``), a detail and, when
something is wrong, the command that fixes it. An ``Overall:`` verdict covers
every check, so one failing link-handler check cannot hide behind a healthy
server.
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from app.doctor_model import Check
from app.theme import Theme

if TYPE_CHECKING:
    from app.doctor_profiles import BrowserFacts
    from app.url_handler_app import HandlerStatus
    from app.url_router import UrlRule

LINKS_INSTALL_FIX = "bunnify spotty-bunny links install"
LINKS_LOG_NAME = "bunnify-links.log"
LINKS_ROUTE_PROBE_HOSTS = (
    "bunnify-doctor-probe.invalid",
    "bunnify-doctor-probe.example.test",
)
LINKS_ROUTE_PROBE_URL = f"https://{LINKS_ROUTE_PROBE_HOSTS[0]}/"
LINKS_LOG_RECENT_S = 7 * 24 * 60 * 60
CODESIGN = "/usr/bin/codesign"
ENV_TOOL = "/usr/bin/env"

RunFn = Callable[[Sequence[str]], tuple[int, str]]


def overall_ok(checks: Sequence[Check]) -> bool:
    """Whether no check FAILed (a ``warn`` is advice, not a failure)."""
    return not any(check.state == "FAIL" for check in checks)


def render_checks(
    checks: Sequence[Check],
    *,
    print_fn: Callable[[str], None],
    theme: Theme,
) -> None:
    """Print each check on a line, its fix beneath it, and the ``Overall:`` verdict."""
    for check in checks:
        line = f"[{check.state}] {check.id}: {check.label}"
        if check.detail:
            line += f" - {check.detail}"
        if check.state == "FAIL":
            line = theme.warn(line)
        print_fn(line)
        if check.fix and check.state in ("warn", "FAIL"):
            print_fn(f"      fix: {check.fix}")
    failed = [check.id for check in checks if check.state == "FAIL"]
    if failed:
        print_fn(theme.warn(f"Overall: FAIL ({', '.join(failed)})"))
    else:
        warned = [check.id for check in checks if check.state == "warn"]
        suffix = f" (warnings: {', '.join(warned)})" if warned else ""
        print_fn(f"Overall: ok{suffix}")


def links_checks(
    *,
    home: Path | None = None,
    log_path: Path | None = None,
    run: RunFn | None = None,
    status: HandlerStatus | None = None,
    http_default_id: Callable[[], str | None] | None = None,
    https_default_id: Callable[[], str | None] | None = None,
    watch_enabled: Callable[[], bool] | None = None,
    profile_count: Callable[[], int | None] | None = None,
    profile_facts: Callable[[], Mapping[str, BrowserFacts]] | None = None,
    current_env: Mapping[str, str] | None = None,
) -> list[Check]:
    """Diagnose the Bunnify Links app: installed, runnable, signed, in use, routing.

    The app is optional, so "not installed" is ``n/a``, not a failure. Every
    other check is about a link click that would silently go nowhere. *status*
    is a ready :class:`~app.url_handler_app.HandlerStatus` (a test seam), and
    *profile_count* returns how many browser profiles there are (``None`` when
    that cannot be told), *profile_facts* what is known about each installed
    browser's profiles, *https_default_id* the current ``https`` handler,
    *watch_enabled* whether the periodic default-browser check is on, and
    *current_env* this shell's environment.
    """
    from app.url_handler_app import HANDLER_VERSION, handler_status
    from app.url_handler_app import probe_run as default_run

    runner = run or default_run
    handler = status if status is not None else handler_status(home=home, run=runner)
    if not handler.installed:
        if handler.path.exists():
            # Something is there, but its metadata is missing or unreadable:
            # that is a broken install, not an optional absence.
            return [
                Check(
                    "links_app",
                    "Bunnify Links app",
                    "FAIL",
                    f"{handler.path} exists but its Info.plist cannot be read",
                    LINKS_INSTALL_FIX,
                )
            ]
        count = (profile_count or (lambda: _browser_profile_count(home)))()
        return [
            Check(
                "links_app",
                "Bunnify Links app",
                "n/a",
                _not_installed_detail(count),
                LINKS_INSTALL_FIX,
            )
        ]
    checks = [Check("links_app", "Bunnify Links app", "ok", str(handler.path))]
    if handler.current:
        checks.append(
            Check(
                "links_version",
                "handler version",
                "ok",
                f"current (v{HANDLER_VERSION})",
            )
        )
    else:
        checks.append(
            Check(
                "links_version",
                "handler version",
                "warn",
                f"older than this install's handler (v{HANDLER_VERSION})",
                LINKS_INSTALL_FIX,
            )
        )
    checks.append(_signature_check(handler.path, runner))
    # Read the profile facts before the route probe: ``route --dry-run`` saves
    # the live profile list into the cache, which would repair a stale or
    # missing cache before it is checked. They are listed after the fallback
    # check as before.
    profile_results = _profile_checks(
        handler.route_env,
        home=home,
        facts=profile_facts,
        current_env=current_env,
    )
    if handler.problem is not None:
        checks.append(
            Check(
                "links_bunnify",
                "the bunnify the app runs",
                "FAIL",
                f"{handler.problem}; every clicked link would fail",
                LINKS_INSTALL_FIX,
            )
        )
        checks.append(
            Check(
                "links_route",
                "a link routes to a browser",
                "skip",
                "the app's bunnify is unusable",
            )
        )
    else:
        checks.append(
            Check(
                "links_bunnify",
                "the bunnify the app runs",
                "ok",
                handler.bunnify or "unknown",
            )
        )
        checks.append(_route_check(handler.bunnify, runner, handler.route_env))
    checks.append(_fallback_check(handler.route_env))
    checks.extend(profile_results)
    checks.append(
        _default_browser_check(handler.is_default, http_default_id, https_default_id)
    )
    checks.append(
        _default_browser_watch_check(watch_enabled, _app_environ(handler.route_env))
    )
    checks.append(_log_check(log_path or _links_log_path(home)))
    return checks


def _profile_checks(
    env: Mapping[str, str] | None,
    *,
    home: Path | None,
    facts: Callable[[], Mapping[str, BrowserFacts]] | None,
    current_env: Mapping[str, str] | None,
) -> list[Check]:
    """The profile, cache, environment and access checks (see ``doctor_profiles``)."""
    from app.browser_default import load_default_browser
    from app.browser_launch import PROFILE_CACHE_NAME, BrowserLaunchError
    from app.config import data_dir
    from app.doctor_profiles import gather_facts, profile_checks, profile_uses
    from app.url_handler_app import ROUTE_ENV_VARS
    from app.url_router import load_url_rules

    environ = _app_environ(env)
    default_problem = ""
    try:
        rules = load_url_rules(environ=environ)
    except (BrowserLaunchError, ValueError, OSError) as exc:
        # links_fallback already fails on an unreadable config. The checks that
        # do not need it still run: a difference in location overrides is a
        # likely reason the app's config cannot be read.
        rules, default, unreadable = [], None, str(exc)
    else:
        unreadable = ""
        try:
            default = load_default_browser(environ=environ)
        except (BrowserLaunchError, ValueError, OSError) as exc:
            # The rules still say which profiles they name outright; only the
            # uses that borrow the default's browser cannot be resolved.
            default, default_problem = None, str(exc)
    # The app's own cache lives in the data directory its environment names.
    cache_path = data_dir(environ=environ) / PROFILE_CACHE_NAME
    known = (
        facts() if facts is not None else gather_facts(cache_path=cache_path, home=home)
    )
    checks = profile_checks(
        uses=profile_uses(rules, default),
        facts=known,
        baked_env=env,
        current_env=current_env,
        env_names=ROUTE_ENV_VARS,
    )
    if unreadable:
        # Nothing was learned about which profiles are needed, so those two
        # checks say so instead of passing on an empty list.
        for index, check in enumerate(checks):
            if check.id in ("links_profiles", "links_profile_cache"):
                checks[index] = Check(
                    check.id,
                    check.label,
                    "skip",
                    f"cannot read the config: {unreadable}",
                )
    if default_problem:
        for index, check in enumerate(checks):
            if check.id == "links_profiles":
                checks[index] = replace(
                    check,
                    state="warn" if check.state == "ok" else check.state,
                    detail=(
                        f"{check.detail}; rules and default_browser that rely on "
                        f"the default browser are unverified: cannot read "
                        f"default_browser: {default_problem}"
                    ),
                )
    return checks


def _not_installed_detail(profile_count: int | None) -> str:
    """ "Not installed", plus an offer when it would clearly help.

    With several browser profiles the app is what sends each clicked link to
    the right one, so the passive note becomes an offer. The state stays
    ``n/a`` (the app is optional): the offer never changes the verdict or the
    exit code. An unknown count (profiles unreadable) offers nothing.
    """
    if profile_count is None or profile_count < 2:
        return "not installed (optional)"
    return (
        f"not installed (optional). {profile_count} browser profiles found: "
        "Bunnify Links is the default-browser router that opens each clicked "
        f"link in the right one, using url_rules. Install it with: {LINKS_INSTALL_FIX}"
    )


def _browser_profile_count(home: Path | None) -> int | None:
    """How many Edge/Chrome profiles exist, or ``None`` when that is unknown.

    This is the same profile list profile-pinned shortcuts use. A browser whose
    profiles cannot be read (for example no Full Disk Access) makes a total of
    one or none unknown rather than small; a total above one is certain.
    """
    from app.browser_launch import BrowserLaunchError, installed_browser_profiles

    errors: list[BrowserLaunchError] = []
    try:
        found = installed_browser_profiles(home=home, on_error=errors.append)
    except BrowserLaunchError:
        return None
    total = sum(len(profiles) for profiles in found.values())
    return total if total > 1 or not errors else None


def _default_browser_check(
    https_default: bool,
    http_default_id: Callable[[], str | None] | None,
    https_default_id: Callable[[], str | None] | None = None,
) -> Check:
    """Both ``http`` and ``https`` must go to Bunnify Links, or some links skip it."""
    from app.browser_launch import detect_default_browser_id
    from app.default_browser_guard import describe_handler
    from app.url_handler_app import BUNDLE_ID

    http_id = (
        http_default_id()
        if http_default_id is not None
        else detect_default_browser_id(scheme="http")
    )
    http_default = bool(http_id) and str(http_id).lower() == BUNDLE_ID
    https_id = (
        BUNDLE_ID
        if https_default
        else (
            https_default_id()
            if https_default_id is not None
            else detect_default_browser_id(scheme="https")
        )
    )
    # Judge from what was just read, so the verdict and the "now:" details agree
    # even when the default changes while the doctor runs its probes.
    https_default = bool(https_id) and str(https_id).lower() == BUNDLE_ID
    if https_default and http_default:
        return Check(
            "links_default_browser",
            "default web browser",
            "ok",
            "Bunnify Links handles http and https",
        )
    now = (
        f"now: http -> {describe_handler(http_id)}, "
        f"https -> {describe_handler(https_id)}"
    )
    fix = "System Settings > Desktop & Dock > Default web browser > Bunnify Links"
    if https_default:
        return Check(
            "links_default_browser",
            "default web browser",
            "warn",
            f"https goes to Bunnify Links but http goes to {http_id or 'another app'}, "
            f"so http links skip url_rules ({now})",
            fix,
        )
    return Check(
        "links_default_browser",
        "default web browser",
        "warn",
        f"Bunnify Links is not the default, so clicked links skip url_rules ({now})",
        fix,
    )


def _default_browser_watch_check(
    watch_enabled: Callable[[], bool] | None,
    environ: dict[str, str] | None = None,
) -> Check:
    """Whether Spotty Bunny asks when another app takes the default over."""
    from app.default_browser_guard import CHECK_KEY, check_enabled

    label = "default browser check"
    if (watch_enabled or partial(check_enabled, environ=environ))():
        return Check(
            "links_default_browser_watch",
            label,
            "ok",
            "on: a running Spotty Bunny asks at login and daily if "
            "another app takes over (only when you use the routing)",
        )
    return Check(
        "links_default_browser_watch",
        label,
        "skip",
        f"off on this host ({CHECK_KEY} = false in config.toml)",
    )


def _signature_check(app: Path, run: RunFn) -> Check:
    code, output = run([CODESIGN, "--verify", "--deep", "--strict", str(app)])
    if code == 0:
        return Check("links_signature", "ad hoc signature", "ok", "valid")
    return Check(
        "links_signature",
        "ad hoc signature",
        "FAIL",
        _codesign_reason(output, app) or f"codesign exited {code}",
        LINKS_INSTALL_FIX,
    )


def _codesign_reason(output: str, app: Path) -> str:
    """The line of ``codesign``'s failure output that says what is wrong.

    It prints the reason first (``<path>: invalid Info.plist ...``) and may
    add notes after it, such as ``In architecture: arm64``, so the last line is
    not the reason. The app's path is dropped from the front, it is in the
    ``links_app`` line already.
    """
    for line in output.splitlines():
        text = line.strip()
        if not text or text.startswith("In architecture:"):
            continue
        return text.removeprefix(f"{app}: ")
    return ""


def _route_check(
    bunnify: str | None, run: RunFn, env: Mapping[str, str] | None
) -> Check:
    """Dry-run a link no rule needs to match, the way the app runs ``route``.

    The app puts the location overrides it was built with in front of the
    command, and a Finder-launched app inherits none of a shell's, so the probe
    sets exactly those and unsets every other one. An app that predates the
    record (``env`` is ``None``) is probed in this shell's environment, which
    the detail says.
    """
    if not bunnify:
        return Check(
            "links_route",
            "a link routes to a browser",
            "skip",
            "the app does not record its bunnify",
        )
    from app.url_handler_app import ROUTE_ENV_VARS

    prefix: list[str] = []
    if env is not None:
        prefix = [ENV_TOOL]
        for var in ROUTE_ENV_VARS:
            if var not in env:
                prefix += ["-u", var]
        prefix += [f"{key}={value}" for key, value in env.items()]
    probe_url = _unmatched_probe_url(env)
    code, output = run([*prefix, bunnify, "route", "--dry-run", probe_url])
    detail = output.splitlines()[-1] if output else ""
    note = "" if env is not None else " (probed in this shell's environment)"
    if code == 0:
        return Check("links_route", "a link routes to a browser", "ok", detail + note)
    return Check(
        "links_route",
        "a link routes to a browser",
        "FAIL",
        (detail or f"bunnify route exited {code}") + note,
        "bunnify browsers default (or add a url_rules entry)",
    )


def _app_environ(env: Mapping[str, str] | None) -> dict[str, str] | None:
    """This process's environment as the app sees it (``None``: this shell's own)."""
    from app.url_handler_app import app_environment

    return app_environment(env)


def _fallback_check(env: Mapping[str, str] | None) -> Check:
    """A link no ``url_rules`` entry matches needs a usable ``default_browser``.

    Probing two candidate links cannot prove a rule is a catch-all (a rule for
    ``*/`` matches both and still misses ``https://host/docs``), so the
    fallback is validated directly. It is only waived by a rule that is
    a ``match = "*"`` rule that every link reaches with a browser named: that
    rule and every rule before it must name a browser, or the link borrows the
    default. The exemption is checked before the default is loaded, so an
    unused, invalid ``default_browser`` does not fail a fully pinned setup.
    """
    from app.browser_default import load_default_browser
    from app.browser_launch import BrowserLaunchError, find_installed_app
    from app.url_router import load_url_rules

    label = "browser for links no rule matches"
    fix = "bunnify browsers default"
    environ = _app_environ(env)
    try:
        rules = load_url_rules(environ=environ)
        if _browser_pinned_catch_all(rules):
            return Check(
                "links_fallback",
                label,
                "ok",
                "not needed: url_rules routes every link to a named browser",
            )
        default = load_default_browser(environ=environ)
    except (BrowserLaunchError, ValueError, OSError) as exc:
        return Check("links_fallback", label, "FAIL", f"cannot read it: {exc}", fix)
    if default is not None and default.app is not None:
        if find_installed_app(default.app, home=None) is None:
            return Check(
                "links_fallback",
                label,
                "FAIL",
                f"default_browser names {default.app}, which is not installed, so "
                "a link no url_rules entry matches opens nothing",
                fix,
            )
        profile = f" ({default.profile})" if default.profile else ""
        return Check("links_fallback", label, "ok", f"{default.app}{profile}")
    reason = (
        "default_browser names a profile but no browser"
        if default is not None
        else "default_browser is not set"
    )
    return Check(
        "links_fallback",
        label,
        "FAIL",
        f"{reason}, so a link no url_rules entry matches opens nothing",
        fix,
    )


def _browser_pinned_catch_all(rules: Sequence[UrlRule]) -> bool:
    """Whether a ``match = "*"`` rule is reached through browser-naming rules only.

    A rule that names only a profile borrows its browser from
    ``default_browser``, so one at or before the catch-all keeps the default
    needed. Rules after the first catch-all are never reached.
    """
    for rule in rules:
        if rule.spec.app is None:
            return False
        if _is_catch_all(rule.match):
            return True
    return False


def _is_catch_all(match: str) -> bool:
    """Whether a glob is only ``*`` characters, so it matches every link."""
    return bool(match) and set(match) == {"*"}


def _unmatched_probe_url(env: Mapping[str, str] | None) -> str:
    """A link no ``url_rules`` entry matches, so the probe exercises the fallback.

    A probe a rule matches would pass even with ``default_browser`` unset, while
    every other link fails. The rules are read with the app's recorded
    environment. If every candidate matches, the default probe is used; the
    fallback itself is validated separately by :func:`_fallback_check`.
    """
    from app.browser_launch import BrowserLaunchError
    from app.url_router import load_url_rules, match_url_rule

    environ = _app_environ(env)
    try:
        rules = load_url_rules(environ=environ)
        for host in LINKS_ROUTE_PROBE_HOSTS:
            url = f"https://{host}/"
            if match_url_rule(rules, url) is None:
                return url
    except BrowserLaunchError, ValueError, OSError:
        pass
    return LINKS_ROUTE_PROBE_URL


def _log_check(log_path: Path) -> Check:
    """The app writes this log only when a click fails, so any record is a failure.

    Records have no timestamps, so a recent file is what makes them recent: an
    old one is reported as history, not as a warning.
    """
    label = "recent failures in the app log"
    try:
        stat = log_path.stat()
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return Check("links_log", label, "ok", "no log yet")
    except OSError as exc:
        # An existing log that cannot be read must not look like a clean one.
        return Check(
            "links_log",
            label,
            "warn",
            f"cannot read {log_path}: {exc}",
            f"check {log_path}",
        )
    records = [line for line in lines if line.strip()]
    if not records:
        return Check("links_log", label, "ok", "none")
    age = time.time() - stat.st_mtime
    if age > LINKS_LOG_RECENT_S:
        return Check(
            "links_log",
            label,
            "ok",
            f"none in the last {LINKS_LOG_RECENT_S // 86400} days",
        )
    return Check(
        "links_log",
        label,
        "warn",
        records[-1].strip(),
        f"read {log_path}",
    )


def _links_log_path(home: Path | None) -> Path:
    return (
        (home if home is not None else Path.home())
        / "Library"
        / "Logs"
        / (LINKS_LOG_NAME)
    )


def run_links_checks(
    *,
    print_fn: Callable[[str], None],
    theme: Theme,
    home: Path | None = None,
    run: RunFn | None = None,
) -> int:
    """Print the Links checks and return 1 when any FAILed, else 0 (macOS only)."""
    if sys.platform != "darwin":
        print_fn("The Bunnify Links app is only available on macOS.")
        return 0
    checks = links_checks(home=home, run=run)
    render_checks(checks, print_fn=print_fn, theme=theme)
    return 0 if overall_ok(checks) else 1
