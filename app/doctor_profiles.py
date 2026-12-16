"""Doctor checks about the browser profiles the Bunnify Links app routes to.

The app has no Full Disk Access, so it cannot read a browser's ``Local State``
and resolves profile names from a list a terminal remembered (the profile
cache). That makes four things worth checking, each a way a clicked link can
silently go nowhere: a profile a rule names does not exist, the remembered
list is out of date, the app was built with other location overrides than the
terminal uses (so the two read different config and cache), and nothing that
can read the live list is left to refresh it.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from app.doctor_model import Check
from app.doctor_profile_cache import cache_is_stale, cache_problems

if TYPE_CHECKING:
    from app.browser_spec import BrowserSpec
    from app.url_router import UrlRule

LINKS_REFRESH_FIX = "bunnify spotty-bunny links install (from a terminal)"
ProfileAccess = Literal["read", "denied", "missing", "error"]


@dataclass(frozen=True)
class BrowserFacts:
    """What is known about one installed browser's profiles."""

    app: str
    access: ProfileAccess
    """Whether this process could read the live list: read, denied (macOS
    privacy), missing (the browser never ran) or error (malformed state)."""
    live: Mapping[str, str] | None = None
    """Profile directory to display name, when :attr:`access` is ``read``."""
    cache: Mapping[str, str] | None = None
    """The list the app resolves names from, or ``None`` when nothing is remembered."""
    reason: str = ""
    live_accounts: Mapping[str, str] | None = None
    """Profile directory to signed-in account, when :attr:`access` is ``read``."""
    cache_accounts: Mapping[str, str] | None = None
    """The remembered accounts; ``None`` when the remembered list was saved
    before accounts were kept (it cannot resolve an email), as opposed to ``{}``."""


@dataclass(frozen=True)
class ProfileUse:
    """A profile name that routing depends on, and where it came from."""

    app: str
    name: str
    source: str


def profile_uses(
    rules: Sequence[UrlRule], default: BrowserSpec | None
) -> list[ProfileUse]:
    """Every profile ``url_rules`` and ``default_browser`` name, with its browser.

    A rule that names only a profile borrows the browser from
    ``default_browser``; when neither names one the rule is skipped (the route
    and fallback checks already report a link with no browser).
    """
    default_app = default.app if default is not None else None
    uses: list[ProfileUse] = []
    for index, rule in enumerate(rules, start=1):
        app = rule.spec.app or default_app
        if rule.spec.profile and app:
            uses.append(
                ProfileUse(
                    app, rule.spec.profile, f"url_rules entry {index} ({rule.match})"
                )
            )
    if default is not None and default.app and default.profile:
        uses.append(ProfileUse(default.app, default.profile, "default_browser profile"))
    return uses


def gather_facts(
    *,
    cache_path: Path,
    home: Path | None = None,
    find_app: Callable[[str], str | None] | None = None,
    platform: str = "darwin",
) -> dict[str, BrowserFacts]:
    """Read every installed browser's live profile list and remembered list."""
    from app.browser_launch import (
        BROWSER_APPS,
        BrowserLaunchError,
        BrowserProfilesAccessError,
        BrowserProfilesMissingError,
        find_installed_app,
        list_profile_details,
        load_profile_cache_details,
        user_data_dir,
    )

    locate = find_app or (
        lambda name: find_installed_app(name, platform=platform, home=home)
    )
    facts: dict[str, BrowserFacts] = {}
    for app in BROWSER_APPS:
        if locate(app) is None:
            continue
        user_data = user_data_dir(app, platform=platform, home=home)
        if user_data is None:
            continue
        remembered = load_profile_cache_details(cache_path, user_data)
        cache, cache_accounts = remembered if remembered is not None else (None, None)
        try:
            details = list_profile_details(user_data)
        except BrowserProfilesMissingError as exc:
            facts[app] = BrowserFacts(
                app, "missing", None, cache, str(exc), None, cache_accounts
            )
        except BrowserProfilesAccessError as exc:
            facts[app] = BrowserFacts(
                app, "denied", None, cache, str(exc), None, cache_accounts
            )
        except BrowserLaunchError as exc:
            facts[app] = BrowserFacts(
                app, "error", None, cache, str(exc), None, cache_accounts
            )
        else:
            live = {info.directory: info.name for info in details}
            live_accounts = {i.directory: i.account for i in details if i.account}
            facts[app] = BrowserFacts(
                app, "read", live, cache, "", live_accounts, cache_accounts
            )
    return facts


def _label(app: str) -> str:
    from app.browser_launch import display_name

    return display_name(app)


def _quoted(names: Sequence[str]) -> str:
    return ", ".join(f'"{name}"' for name in sorted(names)) or "none"


def _use_verdict(
    use: ProfileUse, browser: BrowserFacts | None
) -> tuple[Literal["problem", "unverified"], str] | None:
    """Why ``use`` cannot be opened (``problem``) or checked (``unverified``).

    ``None`` when its name resolves to exactly one profile.
    """
    from app.browser_launch import looks_like_account, match_profile_dirs

    if browser is None:
        # Only installed browsers have facts, so this one is not installed:
        # every link the rule matches would fail with that message.
        return (
            "problem",
            f'{_label(use.app)} is not installed, so profile "{use.name}" '
            f"({use.source}) cannot be opened",
        )
    live = browser.live is not None
    known = browser.live if live else browser.cache
    if known is None:
        return "unverified", f'"{use.name}" ({use.source})'
    accounts = browser.live_accounts if live else browser.cache_accounts
    matches, by_account = match_profile_dirs(use.name, known, accounts)
    if not live and accounts is None and looks_like_account(use.name):
        # The launcher refuses an email-shaped pin against a list with no
        # account data, even when a display name happens to match.
        return "problem", _unresolved(use, known, accounts, [], False, remembered=True)
    if len(matches) == 1:
        return None
    message = _unresolved(
        use, known, accounts, matches, by_account, remembered=not live
    )
    return "problem", message


def _unresolved(
    use: ProfileUse,
    known: Mapping[str, str],
    accounts: Mapping[str, str] | None,
    matches: Sequence[str],
    by_account: bool,
    *,
    remembered: bool,
) -> str:
    """The doctor's message for a name that matches zero profiles or several."""
    from app.browser_launch import describe_profiles, looks_like_account

    label = _label(use.app)
    if matches and by_account:
        return (
            f'{label} has {len(matches)} profiles that "{use.name}" names by '
            f"display name or account ({use.source}): {', '.join(matches)}; sign "
            "one out of the shared account, rename a profile whose display name is "
            "that email, or pin the one you mean by a display name that matches "
            "only it"
        )
    if matches:
        return (
            f'{label} has {len(matches)} profiles named "{use.name}" '
            f"({use.source}); rename one"
        )
    shown = describe_profiles(known, accounts)
    account = looks_like_account(use.name)
    if remembered and accounts is None and account:
        return (
            f'{label}: "{use.name}" ({use.source}) names an account, but the app\'s '
            "remembered list was saved by an older Bunnify and holds no account "
            f"emails; it has {shown}"
        )
    by = ", by name or signed-in account" if account else ""
    return f'{label} has no profile "{use.name}" ({use.source}){by}; it has {shown}'


def profiles_check(
    uses: Sequence[ProfileUse], facts: Mapping[str, BrowserFacts]
) -> Check:
    """Every profile a rule or the default names must exist in its browser.

    The live list decides when this process can read it; otherwise the
    remembered list does, the same one the app falls back to. A name is a
    profile's display name or the account signed in to it (an email).
    """
    label = "profiles named in url_rules and default_browser exist"
    if not uses:
        return Check("links_profiles", label, "ok", "no profile is named")
    problems: list[str] = []
    unverified: list[str] = []
    for use in uses:
        verdict = _use_verdict(use, facts.get(use.app))
        if verdict is not None:
            (problems if verdict[0] == "problem" else unverified).append(verdict[1])
    if problems:
        return Check(
            "links_profiles",
            label,
            "FAIL",
            "; ".join(problems),
            "fix the name in config.toml (or install the browser); if the "
            "profile is new: " + LINKS_REFRESH_FIX,
        )
    if unverified:
        return Check(
            "links_profiles",
            label,
            "warn",
            f"cannot verify {', '.join(unverified)}: the profile list is unreadable "
            "here and none is remembered",
            LINKS_REFRESH_FIX,
        )
    return Check(
        "links_profiles",
        label,
        "ok",
        f"{len(uses)} named profile{'s' if len(uses) != 1 else ''} found",
    )


def cache_check(uses: Sequence[ProfileUse], facts: Mapping[str, BrowserFacts]) -> Check:
    """The remembered list the app uses must hold the profiles it needs.

    Names that do not exist at all are for :func:`profiles_check`; this one
    is about a profile that exists but the app cannot see.
    """
    label = "the app's remembered profile list is current"
    apps = sorted({use.app for use in uses})
    if not apps:
        return Check(
            "links_profile_cache", label, "ok", "not needed: no profile is named"
        )
    failures: list[str] = []
    stale: list[str] = []
    unverified: list[str] = []
    for app in apps:
        browser = facts.get(app)
        names = {use.name for use in uses if use.app == app}
        if browser is None:
            continue
        if browser.cache is None:
            failures.append(
                f"{_label(app)}: nothing is remembered, and the app cannot read the "
                "list itself, so every link pinned to a profile fails"
            )
            continue
        if browser.live is None:
            # Which names exist is for profiles_check; without the live list
            # there is nothing to compare the remembered one with.
            unverified.append(_label(app))
            continue
        problems = cache_problems(
            app,
            names,
            browser.live,
            browser.cache,
            browser.live_accounts,
            browser.cache_accounts,
        )
        failures.extend(problems)
        if problems:
            continue
        if cache_is_stale(browser):
            stale.append(_label(app))
    if failures:
        return Check(
            "links_profile_cache",
            label,
            "FAIL",
            "; ".join(failures),
            LINKS_REFRESH_FIX,
        )
    if stale:
        return Check(
            "links_profile_cache",
            label,
            "warn",
            f"{', '.join(stale)}: profiles were created, renamed, signed in or "
            "removed since the last terminal run",
            LINKS_REFRESH_FIX,
        )
    if unverified:
        return Check(
            "links_profile_cache",
            label,
            "ok",
            f"present for {', '.join(unverified)}; cannot compare it with the live "
            "list from here",
        )
    return Check("links_profile_cache", label, "ok", "matches the live list")


def _set_value(value: str | None) -> str | None:
    """A blank override counts as unset, as the app's recorder and ``data_dir`` do."""
    stripped = (value or "").strip()
    return stripped or None


def env_check(
    baked: Mapping[str, str] | None, current: Mapping[str, str], names: Sequence[str]
) -> Check:
    """The overrides the app was built with versus this shell's.

    They decide which ``config.toml`` and data directory (profile cache,
    bookmarks) a process reads, so a difference means the app and a terminal
    read different things. It is a warning, not a failure: it can be intended.
    """
    label = "the app's location overrides match this shell"
    if baked is None:
        return Check(
            "links_env",
            label,
            "skip",
            "the app does not record them (it predates the record)",
            "bunnify spotty-bunny links install",
        )
    differences = []
    for name in names:
        built, now = _set_value(baked.get(name)), _set_value(current.get(name))
        if built != now:
            differences.append(
                f"{name}: app {built if built is not None else 'unset'}, "
                f"shell {now if now is not None else 'unset'}"
            )
    if differences:
        return Check(
            "links_env",
            label,
            "warn",
            "; ".join(differences),
            "bunnify spotty-bunny links install (from this environment), or "
            "ignore if they are meant to differ",
        )
    return Check("links_env", label, "ok", "the same")


def access_check(
    uses: Sequence[ProfileUse], facts: Mapping[str, BrowserFacts]
) -> Check:
    """Which process can read each browser's profile list.

    This terminal is checked directly: a run from it remembers the list for the
    app, which reads only that list, by design. Any other process with access
    refreshes it the same way (Spotty Bunny, when it has Full Disk Access, as
    its own launches show in its ``browser_profiles:`` line above), so a warning
    here is about this terminal and an empty remembered list, not a claim that
    nothing could ever fill it.
    """
    label = "who can read the browsers' profile lists"
    if not facts:
        return Check("links_profile_access", label, "ok", "no Edge or Chrome installed")
    terminal = ", ".join(
        f"{_label(app)} {'yes' if f.access == 'read' else f.access}"
        for app, f in sorted(facts.items())
    )
    remembered = ", ".join(
        f"{_label(app)} {'present' if f.cache is not None else 'missing'}"
        for app, f in sorted(facts.items())
    )
    detail = (
        f"this terminal: {terminal}; the app: no (no Full Disk Access, by design), "
        f"it uses the remembered list ({remembered})"
    )
    used = {use.app for use in uses}
    needing = [
        (app, facts[app])
        for app in sorted(used)
        # Only a macOS privacy denial falls back to the remembered list; a
        # missing or unreadable Local State aborts routing even when a list
        # is remembered.
        if app in facts and (facts[app].cache is None or facts[app].access != "denied")
    ]
    denied = [
        _label(app) for app, f in needing if f.access == "denied" and f.cache is None
    ]
    if denied:
        return Check(
            "links_profile_access",
            label,
            "warn",
            f"{detail}. This terminal cannot read the list for {', '.join(denied)} "
            "and nothing is remembered yet",
            "give your terminal Full Disk Access (docs/CONFIG.md, Browser and "
            "profile), then " + LINKS_REFRESH_FIX + "; a Spotty Bunny that has it "
            "also remembers the list when it launches a profile shortcut",
        )
    # Full Disk Access does not help these: a browser that never ran has no
    # profiles yet, and unreadable state is the browser's own problem.
    never_run = [_label(app) for app, f in needing if f.access == "missing"]
    if never_run:
        return Check(
            "links_profile_access",
            label,
            "warn",
            f"{detail}. {', '.join(never_run)} has never been run, so it has no "
            "profiles to remember",
            "start the browser once, then " + LINKS_REFRESH_FIX,
        )
    broken = [
        f"{_label(app)} ({f.reason})" for app, f in needing if f.access == "error"
    ]
    if broken:
        return Check(
            "links_profile_access",
            label,
            "warn",
            f"{detail}. Cannot read the profile list: {'; '.join(broken)}",
            "repair or remove the browser's Local State; Full Disk Access does "
            "not change this",
        )
    return Check("links_profile_access", label, "ok", detail)


def profile_checks(
    *,
    uses: Sequence[ProfileUse],
    facts: Mapping[str, BrowserFacts],
    baked_env: Mapping[str, str] | None,
    current_env: Mapping[str, str] | None = None,
    env_names: Sequence[str] = (),
) -> list[Check]:
    """The four profile-related checks, in the order they are reported."""
    return [
        profiles_check(uses, facts),
        cache_check(uses, facts),
        env_check(
            baked_env, current_env if current_env is not None else os.environ, env_names
        ),
        access_check(uses, facts),
    ]
