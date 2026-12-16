"""How the app's remembered profile list compares with the live one (doctor).

Split from ``doctor_profiles`` to keep that module small. A pin is a profile's
display name or the account signed in to it; both are resolved with the same
matcher a launch uses (:func:`app.browser_launch.match_profile_dirs`).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from app.browser_launch import display_name, looks_like_account, match_profile_dirs

if TYPE_CHECKING:
    from app.doctor_profiles import BrowserFacts


def cache_is_stale(browser: BrowserFacts) -> bool:
    """The remembered list differs from the live one in names or accounts.

    Accounts are compared only when the remembered list keeps them: one saved
    before that is refreshed by the next terminal launch anyway, and is a
    problem only for a pin by email (reported by :func:`cache_problems`).
    """
    if dict(browser.cache or {}) != dict(browser.live or {}):
        return True
    if browser.cache_accounts is None:
        return False
    return dict(browser.cache_accounts) != dict(browser.live_accounts or {})


def cache_problems(
    app: str,
    names: set[str],
    live: Mapping[str, str],
    cache: Mapping[str, str],
    live_accounts: Mapping[str, str] | None = None,
    cache_accounts: Mapping[str, str] | None = None,
) -> list[str]:
    """Names the app would resolve differently from (or not at all in) the live list.

    A name (or account email) that exists live must lead to the same folder in
    the remembered list: one that is missing there is unknown to the app, and
    one that points at another folder would open the link in the wrong profile.
    Names that exist nowhere live are for :func:`profiles_check`.
    """
    problems: list[str] = []
    label = display_name(app)
    for name in sorted(names):
        live_dirs, _ = match_profile_dirs(name, live, live_accounts)
        if not live_dirs:
            continue
        cached_dirs, _ = match_profile_dirs(name, cache, cache_accounts)
        if cache_accounts is None and looks_like_account(name):
            problems.append(
                f'{label}: the app cannot resolve "{name}", which exists now: '
                "its remembered list was saved by an older Bunnify and holds "
                "no account emails"
            )
        elif not cached_dirs:
            problems.append(
                f'{label}: the app does not know "{name}", which exists now'
            )
        elif len(cached_dirs) > 1 and cached_dirs != live_dirs:
            problems.append(
                f'{label}: the app rejects "{name}" as ambiguous: its remembered '
                f"list has it on {', '.join(cached_dirs)}, so links open nothing"
            )
        elif cached_dirs != live_dirs:
            problems.append(
                f'{label}: the app resolves "{name}" to '
                f"{', '.join(cached_dirs)}, but it is now {', '.join(live_dirs)}, so "
                "links open in the wrong profile"
            )
    return problems
