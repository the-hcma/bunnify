"""Notice when Bunnify Links stops being the default web browser, and ask.

Bunnify Links only routes clicked links while it is the handler for both
``http`` and ``https``. macOS lets another app take that over quietly (an
update, a browser's own "make default" prompt), after which links skip
``url_rules`` and nothing says so. This module decides when to ask the person
about it; the Spotty Bunny overlay shows the question.

The check only concerns people who use the routing: the Links app is installed
and either this check has seen it as the default on this machine (so someone
whose default was taken over before they upgraded is only asked if they have
``url_rules``) or ``url_rules`` are configured. It asks at most once a day, and
``default_browser_check = false`` in ``config.toml`` (top level or this host's
``[hosts.<name>]`` table) turns it off
for good, which is also what answering "I changed it on purpose" does for this
host. macOS only lets the person change the default themselves (scripted
changes are refused, and a prompt of its own follows any request), so the
restore choice opens System Settings instead of switching anything.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from functools import partial
from pathlib import Path
from typing import Any

from app.browser_launch import (
    BrowserLaunchError,
    detect_default_browser_id,
    launch_services_readable,
)
from app.config import (
    current_host,
    data_dir,
    read_scoped_config_values,
    update_config_values,
)
from app.url_handler_app import BUNDLE_ID

CHECK_KEY = "default_browser_check"
STATE_FILE_NAME = "default-browser-check.json"
CHECK_INTERVAL_S = 24 * 60 * 60
"""How old the last check must be before the next one is due."""
POLL_INTERVAL_S = 60 * 60
"""How often the overlay asks whether a check is due.

A timer of a full day would drift while the Mac sleeps, so a short tick asks
:func:`check_is_due` against the remembered time of the last check instead.
"""
PROMPT_INTERVAL_S = 24 * 60 * 60
"""The most often the person is asked."""

FIRST_CHECK_DELAY_S = 30.0
"""How long after the overlay starts (at login) the first check waits."""

SETTINGS_URL = "x-apple.systempreferences:com.apple.Desktop-Settings.extension"
SETTINGS_PATH = "System Settings > Desktop & Dock > Default web browser > Bunnify Links"

_OFF_VALUES = frozenset({"false", "0", "no", "off"})


class Choice(Enum):
    """What the person answered when asked about the change."""

    RESTORE = "restore"
    CHANGED_ON_PURPOSE = "changed-on-purpose"
    LATER = "later"


BUTTONS_IN_ORDER = (
    ("Restore Bunnify Links", Choice.RESTORE),
    ("I changed it on purpose", Choice.CHANGED_ON_PURPOSE),
    ("Remind me tomorrow", Choice.LATER),
)
"""The alert's buttons, first (default) to last, and what each one answers."""


class Outcome(Enum):
    """What one check did, for tests and for a log line."""

    ASKED_LATER = "asked-later"
    ASKED_RESTORE = "asked-restore"
    ASKED_STOPPED = "asked-stopped"
    ASKED_STOP_FAILED = "asked-stop-failed"
    DISABLED = "disabled"
    NOT_DUE = "not-due"
    NOT_INSTALLED = "not-installed"
    OK = "ok"
    QUIET = "quiet"
    UNREADABLE = "unreadable"
    UNUSED = "unused"


@dataclass(frozen=True)
class Handlers:
    """The apps that currently handle ``http`` and ``https`` links."""

    http: str | None
    https: str | None

    @property
    def ok(self) -> bool:
        """Both schemes go to Bunnify Links."""
        return _is_links(self.http) and _is_links(self.https)

    def describe(self) -> str:
        """``http -> x, https -> y``, naming the system default for a missing entry."""
        return (
            f"http -> {describe_handler(self.http)}, "
            f"https -> {describe_handler(self.https)}"
        )

    def who(self) -> str:
        """Who took the links over, in words for the alert (``Edge``, or per scheme)."""
        http, https = browser_name(self.http), browser_name(self.https)
        if _same_app(http, https):
            return http
        return f"http goes to {http} and https to {https}"


@dataclass(frozen=True)
class GuardState:
    """What is remembered between checks."""

    was_default: bool = False
    last_checked: float | None = None
    last_prompted: float | None = None


SYSTEM_DEFAULT = "the system default"
"""What stands for a scheme with no Launch Services entry: macOS then hands it
to its built-in default browser, so "no handler" would be wrong."""


KNOWN_BROWSERS = {
    "com.microsoft.edgemac": "Edge",
    "com.google.chrome": "Chrome",
    "com.apple.safari": "Safari",
    "org.mozilla.firefox": "Firefox",
    "com.brave.browser": "Brave",
    "company.thebrowser.browser": "Arc",
    "com.operasoftware.opera": "Opera",
    "com.vivaldi.vivaldi": "Vivaldi",
    BUNDLE_ID: "Bunnify Links",
}
"""Bundle ids of common browsers and the name a person knows them by."""


def browser_name(identifier: str | None) -> str:
    """A browser's everyday name, else its bundle id, else the system default."""
    if not identifier:
        return SYSTEM_DEFAULT
    return KNOWN_BROWSERS.get(identifier.lower(), identifier)


def describe_handler(identifier: str | None) -> str:
    """The app that handles a scheme, or the system default when none is recorded."""
    return identifier or SYSTEM_DEFAULT


def read_handlers(*, detect: Callable[[str], str | None] | None = None) -> Handlers:
    """Read the current ``http`` and ``https`` handlers from Launch Services."""
    lookup = detect or (lambda scheme: detect_default_browser_id(scheme=scheme))
    return Handlers(http=lookup("http"), https=lookup("https"))


def check_enabled(
    *,
    env_path: Path | None = None,
    environ: dict[str, str] | None = None,
) -> bool:
    """Whether the periodic check is on; this host's setting wins over the top level.

    An unreadable ``config.toml`` leaves it on: the other commands already stop
    on that file, and a broken file is no reason to go quiet about the browser.
    """
    try:
        scoped = read_scoped_config_values(
            (CHECK_KEY,), env_path=env_path, environ=environ
        )
    except ValueError, OSError:
        return True
    value = scoped.this_host[CHECK_KEY]
    if value is None:
        value = scoped.everywhere[CHECK_KEY]
    return value is None or value.strip().lower() not in _OFF_VALUES


def disable_check(
    *,
    env_path: Path | None = None,
    environ: dict[str, str] | None = None,
) -> None:
    """Turn the check off for this host only (``[hosts.<name>]``)."""
    update_config_values(
        {CHECK_KEY: False},
        env_path=env_path,
        environ=environ,
        host=current_host(environ=environ),
    )


def default_state_path(*, environ: dict[str, str] | None = None) -> Path:
    """Where the remembered state lives, next to the other per-user data."""
    return data_dir(environ=environ) / STATE_FILE_NAME


def read_state(path: Path) -> GuardState:
    """The remembered state; a missing or damaged file is a fresh start."""
    try:
        payload: Any = json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return GuardState()
    if not isinstance(payload, dict):
        return GuardState()
    return GuardState(
        was_default=payload.get("was_default") is True,
        last_checked=_number(payload.get("last_checked")),
        last_prompted=_number(payload.get("last_prompted")),
    )


_remembered: dict[Path, GuardState] = {}
"""The last state of this process, for when the file cannot be saved.

Without it a read-only data directory would read an empty state on every hourly
tick, so the person would be asked every hour instead of once a day.
"""


def write_state(path: Path, state: GuardState) -> None:
    """Save *state* atomically; a failure is quiet (the process keeps its own copy)."""
    document = {
        "was_default": state.was_default,
        "last_checked": state.last_checked,
        "last_prompted": state.last_prompted,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".default-browser-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(document, handle)
            os.replace(tmp_name, path)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise
    except OSError:
        return


def _load_state(path: Path) -> GuardState:
    """The saved state, with anything newer this process remembers."""
    saved = read_state(path)
    kept = _remembered.get(path)
    if kept is None:
        return saved
    return GuardState(
        was_default=saved.was_default or kept.was_default,
        last_checked=_latest(saved.last_checked, kept.last_checked),
        last_prompted=_latest(saved.last_prompted, kept.last_prompted),
    )


def _save_state(path: Path, state: GuardState) -> None:
    _remembered[path] = state
    write_state(path, state)


def check_is_due(state: GuardState, *, now: float | None = None) -> bool:
    """True when there is no check yet, or the last one is a day old."""
    if state.last_checked is None:
        return True
    moment = time.time() if now is None else now
    return moment - state.last_checked >= CHECK_INTERVAL_S


def uses_routing(*, was_default: bool, rules_configured: Callable[[], bool]) -> bool:
    """Whether this person relies on the routing, so a lost default matters."""
    return was_default or rules_configured()


def url_rules_configured(
    *,
    env_path: Path | None = None,
    environ: dict[str, str] | None = None,
) -> bool:
    """Whether any ``url_rules`` apply to this machine (an unreadable file is no)."""
    from app.url_router import load_url_rules

    try:
        return bool(load_url_rules(env_path=env_path, environ=environ))
    except BrowserLaunchError:
        return False


def run_check(
    *,
    installed: bool,
    ask: Callable[[Handlers], Choice],
    open_settings: Callable[[], None],
    enabled: Callable[[], bool] | None = None,
    handlers: Callable[[], Handlers] | None = None,
    readable: Callable[[], bool] | None = None,
    rules_configured: Callable[[], bool] | None = None,
    stop_checking: Callable[[], None] | None = None,
    state_path: Path | None = None,
    now: float | None = None,
    only_if_due: bool = False,
    environ: dict[str, str] | None = None,
) -> Outcome:
    """Check the handlers once and ask the person if Bunnify Links lost them.

    *ask* shows the question and returns the answer; *open_settings* opens the
    pane where the default is chosen. With *only_if_due* the check is skipped
    unless the last one is a day old (the overlay's hourly tick); without it the
    check always runs (once at start). Nothing here raises for a missing file or
    a refused write of the saved state. Answering "changed on purpose" writes
    ``config.toml``, and when that cannot be written or parsed the answer is not
    saved (``ASKED_STOP_FAILED``) and the person is asked again after a day.
    *environ* is the environment the Links app routes with (``None``: this
    process's own); the setting, the opt-out write, the rules and the saved
    state all use it, so they agree with what ``bunnify route`` sees.
    """
    if not (enabled or partial(check_enabled, environ=environ))():
        return Outcome.DISABLED
    if not installed:
        return Outcome.NOT_INSTALLED
    path = state_path if state_path is not None else default_state_path(environ=environ)
    moment = time.time() if now is None else now
    state = _load_state(path)
    if only_if_due and not check_is_due(state, now=moment):
        return Outcome.NOT_DUE
    current = (handlers or read_handlers)()
    if current.ok:
        _save_state(
            path,
            GuardState(
                was_default=True,
                last_checked=moment,
                last_prompted=state.last_prompted,
            ),
        )
        return Outcome.OK
    if not (readable or launch_services_readable)():
        # "No handler" from an unreadable file is not a confirmed takeover: say
        # nothing, keep the prompt allowance, and look again at the next tick.
        return Outcome.UNREADABLE
    state = GuardState(
        was_default=state.was_default,
        last_checked=moment,
        last_prompted=state.last_prompted,
    )
    if not uses_routing(
        was_default=state.was_default,
        rules_configured=rules_configured
        or partial(url_rules_configured, environ=environ),
    ):
        _save_state(path, state)
        return Outcome.UNUSED
    if (
        state.last_prompted is not None
        and moment - state.last_prompted < PROMPT_INTERVAL_S
    ):
        # Leave last_checked alone: advancing it here (a restart soon after an
        # alert) would push the next hourly check, and so the promised
        # "tomorrow" reminder, a day past the prompt interval.
        return Outcome.QUIET
    _save_state(
        path,
        GuardState(
            was_default=state.was_default,
            last_checked=moment,
            last_prompted=moment,
        ),
    )
    choice = ask(current)
    if choice is Choice.RESTORE:
        open_settings()
        return Outcome.ASKED_RESTORE
    if choice is Choice.CHANGED_ON_PURPOSE:
        try:
            (stop_checking or partial(disable_check, environ=environ))()
        except OSError, ValueError:
            return Outcome.ASKED_STOP_FAILED
        return Outcome.ASKED_STOPPED
    return Outcome.ASKED_LATER


def status_lines(handlers: Handlers, *, enabled: bool) -> list[str]:
    """The ``bunnify status`` lines: who handles web links, and whether we watch."""
    if handlers.ok:
        current = "default_browser: Bunnify Links (http and https)"
    else:
        current = f"default_browser: not Bunnify Links ({handlers.describe()})"
    return [current, f"default_browser_check: {'on' if enabled else 'off'}"]


def choice_for_button(index: int) -> Choice:
    """The answer for the button at *index* (0 is the first); anything else is later."""
    if 0 <= index < len(BUTTONS_IN_ORDER):
        return BUTTONS_IN_ORDER[index][1]
    return Choice.LATER


def question(handlers: Handlers) -> tuple[str, str]:
    """The alert's title and text."""
    return (
        "Bunnify Links is no longer your default web browser",
        f"{_links_now_go(handlers)}, so clicked links skip your url_rules."
        "\n\nDid you change this on purpose?\n\n"
        f"To restore it: {SETTINGS_PATH}. macOS asks you to confirm the change "
        "itself.",
    )


def _links_now_go(handlers: Handlers) -> str:
    if _same_app(browser_name(handlers.http), browser_name(handlers.https)):
        return f"Links now go to {handlers.who()}"
    return f"Links are split between apps: {handlers.who()}"


def _same_app(first: str, second: str) -> bool:
    """Whether two names are one app; bundle ids differ only by case sometimes."""
    return first.lower() == second.lower()


def _is_links(identifier: str | None) -> bool:
    return bool(identifier) and str(identifier).lower() == BUNDLE_ID


def _latest(first: float | None, second: float | None) -> float | None:
    if first is None:
        return second
    if second is None:
        return first
    return max(first, second)


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)
