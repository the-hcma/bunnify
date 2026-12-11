"""The macOS "Bunnify Links" app: what clicked ``http(s)`` links are handed to.

macOS chooses the app that opens a clicked link by *app bundle*, and Spotty
Bunny's own process runs inside Homebrew's ``Python.app`` (a bundle that is not
ours and does not claim web links), so the service itself cannot be the default
browser. This module builds a small stand-in bundle instead: an AppleScript
applet (``osacompile`` ships with macOS, so no compiler is needed) that claims
``http`` and ``https`` and runs ``bunnify route <url>`` for every link it is
handed. Routing, rules and the no-system-default guard all live in
:mod:`app.url_router`; the app only passes the link on.

The app lives in ``~/Applications`` (macOS does not offer an app from other
places as a browser), is signed ad hoc, and is registered with Launch Services.
Choosing it as the default web browser stays a manual step in System Settings,
because macOS shows its own confirmation for that and gives scripts no way
around it. Uninstalling asks macOS to hand the default back to Safari first and
says so when it cannot. Every external tool goes through an injectable runner so
tests never build, sign or register anything on a real machine.
"""

from __future__ import annotations

import contextlib
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from xml.parsers.expat import ExpatError

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

from app.browser_launch import detect_default_browser_id
from app.client import ClientError

APP_NAME = "Bunnify Links.app"

BUNDLE_ID = "com.thehcma.bunnify.links"


HANDLER_VERSION = 6
"""Bump when the generated app changes, so ``upgrade`` rebuilds older ones."""


@dataclass(frozen=True)
class HandlerStatus:
    """What is installed: the app, whether it is current, and whether it is in use."""

    path: Path
    installed: bool
    current: bool
    is_default: bool
    bunnify: str | None = None
    """The ``bunnify`` executable the installed app runs, when it is installed."""
    problem: str | None = None
    """Why the installed app cannot route links, when its ``bunnify`` is unusable."""
    route_env: Mapping[str, str] | None = None
    """The :data:`ROUTE_ENV_VARS` baked in at install, or ``None`` if not recorded."""


LOCK_NAME = ".bunnify-links.lock"

LSREGISTER = Path(
    "/System/Library/Frameworks/CoreServices.framework/Frameworks"
    "/LaunchServices.framework/Support/lsregister"
)


class LinkHandlerError(ClientError):
    """The handler app could not be built, installed or removed."""


ROUTE_ENV_VARS = (
    "BUNNIFY_DATA_DIR",
    "BUNNIFY_HOST",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
)
"""Overrides a terminal run honors that a Finder-launched app would not inherit."""


ROUTE_HELP_MARKER = "bunnify route"
"""What the ``--help`` of a ``bunnify`` that supports ``route`` documents."""

RunFn = Callable[[Sequence[str]], tuple[int, str]]
"""Run one external tool: returns its exit code and its combined output."""


TOOL_TIMEOUT_S = 60
PROBE_TIMEOUT_S = 10


def build_script(bunnify: str, env: Mapping[str, str] | None = None) -> str:
    """The AppleScript the app runs: hand each link to ``bunnify route``.

    ``env`` holds the location overrides in effect at install time
    (:data:`ROUTE_ENV_VARS`), passed through ``env`` so the app reads the same
    config and data as a terminal run.

    A failure (a refused link, a missing profile) becomes a notification instead
    of an error dialog, because the app has no window and the person who clicked
    needs to know why nothing opened.
    """
    command = _applescript_string(bunnify)
    assignments = "".join(
        f'quoted form of "{_applescript_string(f"{key}={value}")}" & " " & '
        for key, value in (env or {}).items()
    )
    prefix = f'"env " & {assignments}' if assignments else ""
    return (
        "on open location theURL\n"
        "\ttry\n"
        f'\t\tdo shell script {prefix}quoted form of "{command}" '
        '& " route " & quoted form of theURL\n'
        "\ton error errorMessage\n"
        "\t\ttry\n"
        "\t\t\tdo shell script \"printf '%s\\\\n' \" & quoted form of errorMessage "
        '& " >> ~/Library/Logs/bunnify-links.log"\n'
        "\t\tend try\n"
        '\t\tdisplay notification errorMessage with title "Bunnify Links"\n'
        "\tend try\n"
        "end open location\n"
        "\n"
        "on open theFiles\n"
        "\tdisplay notification "
        '"Bunnify Links only routes web links, so it cannot open this file. '
        'Open it from your browser instead." with title "Bunnify Links"\n'
        "end open\n"
        "\n"
        "on run\n"
        "\tdisplay notification "
        '"Choose Bunnify Links as the default web browser in System Settings '
        'to route clicked links." with title "Bunnify Links"\n'
        "end run\n"
    )


def app_environment(route_env: Mapping[str, str] | None) -> dict[str, str] | None:
    """This process's environment as the app sees it: only its recorded overrides.

    The app runs ``bunnify`` with the :data:`ROUTE_ENV_VARS` it was built with and
    none of this process's own (a Finder-launched app inherits neither a shell's
    nor the login agent's). ``None`` (an app that predates the record) means this
    process's own environment.
    """
    if route_env is None:
        return None
    environ = {k: v for k, v in os.environ.items() if k not in ROUTE_ENV_VARS}
    environ.update(route_env)
    return environ


def handler_app_path(*, home: Path | None = None) -> Path:
    """Where the app is installed: ``~/Applications/Bunnify Links.app``."""
    return (home if home is not None else Path.home()) / "Applications" / APP_NAME


def handler_status(
    *,
    bunnify: Path | None = None,
    default_id: Callable[[], str | None] | None = None,
    home: Path | None = None,
    run: RunFn | None = None,
    check_bunnify: bool = True,
) -> HandlerStatus:
    """Report the installed app. ``current`` means it matches this build.

    ``bunnify`` is the executable it should run: an app built for another one
    (the install moved, a different pipx environment) is not current.
    ``problem`` says when the ``bunnify`` the app runs is gone, not runnable or
    too old to have ``route``, so every click would fail even though the app
    itself looks current. That check runs the ``bunnify`` (``--help``); callers
    that only need ``is_default`` pass ``check_bunnify=False`` to skip it.
    """
    path = handler_app_path(home=home)
    plist = _read_info(path)
    installed = plist is not None
    baked = None if plist is None else _text(plist.get(_BUNNIFY_PATH_KEY))
    current = (
        plist is not None
        and plist.get(_VERSION_KEY) == HANDLER_VERSION
        and (bunnify is None or baked == str(bunnify))
    )
    identifier = (default_id or detect_default_browser_id)()
    return HandlerStatus(
        path=path,
        installed=installed,
        current=current,
        is_default=bool(identifier) and str(identifier).lower() == BUNDLE_ID,
        bunnify=baked,
        route_env=_baked_env(plist),
        problem=(
            _baked_problem(baked, run or _probe_run)
            if installed and check_bunnify
            else None
        ),
    )


def install_handler_app(
    *,
    bunnify: Path,
    home: Path | None = None,
    platform: str | None = None,
    run: RunFn | None = None,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Build, sign and register the app, replacing an older one. Returns its path.

    The new app is built in a temporary directory and only moved into place
    once it has compiled, so a failed build leaves a working install alone.
    Raises :class:`LinkHandlerError` for anything that goes wrong.
    """
    if (platform or sys.platform) != "darwin":
        raise LinkHandlerError("The link handler app is only available on macOS.")
    if not bunnify.is_file():
        raise LinkHandlerError(f"Cannot find the bunnify executable at {bunnify}")
    runner = run or _default_run
    _require_route_support(runner, bunnify)
    target = handler_app_path(home=home)
    with tempfile.TemporaryDirectory(prefix="bunnify-links-") as work:
        source = Path(work) / "links.applescript"
        built = Path(work) / APP_NAME
        source.write_text(
            build_script(str(bunnify), _route_env(environ)), encoding="utf-8"
        )
        _run_checked(runner, ["osacompile", "-o", str(built), str(source)], "build")
        _patch_info_plist(
            built / "Contents" / "Info.plist", bunnify, _route_env(environ)
        )
        # Sign before touching the installed app: a failure here must leave the
        # working one alone (it may be the default browser).
        _run_checked(
            runner,
            ["codesign", "--force", "--deep", "--sign", "-", str(built)],
            "sign",
        )
        target.parent.mkdir(parents=True, exist_ok=True)
        backup = Path(work) / "previous" / APP_NAME
        with _handler_lock(target.parent):
            _swap_in(runner, built, target, backup)
    return target


def uninstall_handler_app(
    *,
    home: Path | None = None,
    run: RunFn | None = None,
) -> bool:
    """Unregister and delete the app. ``False`` when it was not installed."""
    target = handler_app_path(home=home)
    if not target.parent.is_dir():
        return False
    with _handler_lock(target.parent):
        if not target.exists():
            return False
        (run or _default_run)([str(LSREGISTER), "-u", str(target)])
        shutil.rmtree(target)
    return True


SAFARI_ID = "com.apple.Safari"
SAFARI_PATHS = (
    Path("/Applications/Safari.app"),
    Path("/System/Cryptexes/App/System/Applications/Safari.app"),
    Path("/System/Applications/Safari.app"),
)
DEFAULT_SWITCH_TIMEOUT_S = 20.0
"""The Launch Services call returns at once; the prompt is shown afterwards."""
DEFAULT_SWITCH_SETTLE_S = 60.0
"""How long to wait for the person to confirm macOS's prompt before giving up."""
DEFAULT_RESTORED_MESSAGE = "switched the default web browser back to Safari"
MANUAL_DEFAULT_HINT = (
    "Choose a browser in System Settings > Desktop & Dock > Default web browser"
)

_DEFAULT_SCHEMES = ("http", "https")
_SWITCH_SCRIPT = (
    'ObjC.import("CoreServices");'
    "[$.LSSetDefaultHandlerForURLScheme($('http'), $('{app}')),"
    "$.LSSetDefaultHandlerForURLScheme($('https'), $('{app}'))].join(',')"
)
"""Prints one status per scheme (``0,0``), so a partial failure is visible."""


def set_default_browser(scheme_app: str = SAFARI_ID) -> bool:
    """Ask Launch Services to make *scheme_app* the web browser.

    ``True`` when at least one scheme's request was accepted (status ``0``): a
    prompt may then follow even if the other was refused. ``False`` only when
    nothing was accepted.

    Only the ``http`` and ``https`` handlers change; whatever else handles HTML
    files is not ours to take over. The call returns at once and macOS then
    shows its own confirmation for web schemes, so a ``True`` here is not
    proof: callers wait and re-read the default (see
    :func:`release_default_browser`).
    """
    code, output = _run_with_timeout(
        [
            "/usr/bin/osascript",
            "-l",
            "JavaScript",
            "-e",
            _SWITCH_SCRIPT.replace("{app}", scheme_app),
        ],
        DEFAULT_SWITCH_TIMEOUT_S,
    )
    lines = output.strip().splitlines()
    return code == 0 and bool(lines) and "0" in lines[-1].split(",")


def safari_installed(paths: Sequence[Path] = SAFARI_PATHS) -> bool:
    """Whether Safari is present (it lives in a different place on newer macOS)."""
    return any(path.is_dir() for path in paths)


def release_default_browser(
    *,
    home: Path | None = None,
    default_id: Callable[[str], str | None] | None = None,
    set_default: Callable[[], bool] | None = None,
    safari_present: Callable[[], bool] | None = None,
    clock: Callable[[], float] | None = None,
    say: Callable[[str], None] | None = None,
    sleep: Callable[[float], None] | None = None,
    settle_s: float = DEFAULT_SWITCH_SETTLE_S,
) -> str | None:
    """Hand the default web browser back to Safari before the app goes away.

    Returns ``None`` when Bunnify Links is not the default for ``http`` or
    ``https`` (nothing to do, nothing to say); otherwise a sentence saying what
    happened. It never raises and never blocks the uninstall: when the switch
    cannot be made (Safari missing, macOS refuses or the person declines its
    prompt) the message says how to choose a browser by hand. macOS confirms
    the switch in a prompt of its own after the call returns, so this tells the
    person (through *say*) and waits up to *settle_s* seconds, re-reading the
    default, before giving up; the result is what the re-read shows.
    """
    read = default_id or (
        lambda scheme: detect_default_browser_id(home=home, scheme=scheme)
    )

    def reads() -> list[str]:
        return [str(read(scheme) or "").lower() for scheme in _DEFAULT_SCHEMES]

    def still_ours() -> bool:
        return BUNDLE_ID in reads()

    def other_browsers() -> list[str]:
        return [v for v in reads() if v and v not in (BUNDLE_ID, SAFARI_ID.lower())]

    def confirmed() -> bool:
        """Safari is positively the default (the other scheme may have no entry).

        An unreadable or empty answer for both schemes proves nothing, so it
        is never taken for success.
        """
        return (
            not still_ours() and not other_browsers() and SAFARI_ID.lower() in reads()
        )

    def settled() -> bool:
        return confirmed() or (not still_ours() and bool(other_browsers()))

    if not still_ours():
        return None
    if not (safari_present or safari_installed)():
        return (
            "Bunnify Links is the default web browser and Safari was not found. "
            f"{MANUAL_DEFAULT_HINT}."
        )
    requested = (set_default or set_default_browser)()
    pause = sleep or time.sleep
    now = clock or time.monotonic
    if requested and still_ours() and say is not None:
        say(
            "macOS asks you to confirm switching the default web browser to "
            "Safari, once for http and once for https (up to two dialogs); "
            f"waiting up to {settle_s:.0f} seconds for your answers"
        )
    # A failed call shows no prompt, so there is nothing to wait for. The
    # wait is measured on the clock, not by counting sleeps, so slow reads of
    # the default cannot stretch it.
    end = now() + (settle_s if requested else 0.0)
    while not settled():
        remaining = end - now()
        if remaining <= 0:
            break
        pause(min(0.5, remaining))
    final = reads()
    if BUNDLE_ID in final:
        cause = (
            "macOS did not switch it to Safari"
            if requested
            else "the request to switch it to Safari failed"
        )
        # One dialog answered and the other not leaves a single scheme ours.
        left = [
            scheme
            for scheme, value in zip(_DEFAULT_SCHEMES, final, strict=True)
            if value == BUNDLE_ID
        ]
        which = (
            f"for {' and '.join(left)}"
            if len(left) < len(_DEFAULT_SCHEMES)
            else "for http and https"
        )
        return (
            f"Bunnify Links is still the default web browser {which} ({cause}). "
            f"{MANUAL_DEFAULT_HINT}."
        )
    others = other_browsers()
    if others:
        now_default = others[0]
        return (
            f"Bunnify Links is no longer the default web browser; it is now "
            f"{now_default}."
        )
    if confirmed():
        return DEFAULT_RESTORED_MESSAGE
    return (
        "Could not confirm that macOS switched the default web browser to "
        f"Safari. {MANUAL_DEFAULT_HINT}."
    )


_ENV_KEY = "BunnifyLinksEnv"
_BUNNIFY_PATH_KEY = "BunnifyLinksBunnify"

_VERSION_KEY = "BunnifyLinksVersion"


def _applescript_string(text: str) -> str:
    """``text`` made safe inside an AppleScript string literal."""
    return text.replace("\\", "\\\\").replace('"', '\\"')


def _baked_env(plist: Mapping[str, object] | None) -> dict[str, str] | None:
    """The route environment the app was built with, or ``None`` if not recorded."""
    raw = None if plist is None else plist.get(_ENV_KEY)
    if not isinstance(raw, dict):
        return None
    return {str(key): str(value) for key, value in raw.items()}


def _baked_problem(baked: str | None, runner: RunFn) -> str | None:
    """Why the ``bunnify`` the app runs cannot route links, or ``None`` when it can."""
    if not baked:
        return "the app does not record which bunnify it runs"
    path = Path(baked)
    if not path.is_file():
        return f"the bunnify it runs no longer exists: {path}"
    if not os.access(path, os.X_OK):
        return f"the bunnify it runs is not executable: {path}"
    code, output = runner([str(path), "--help"])
    if code != 0:
        return f"the bunnify it runs failed its --help check (exit {code}): {path}"
    if ROUTE_HELP_MARKER not in output:
        return f"the bunnify it runs has no `bunnify route` command (too old): {path}"
    return None


def _default_run(argv: Sequence[str]) -> tuple[int, str]:
    return _run_with_timeout(argv, TOOL_TIMEOUT_S)


def _probe_run(argv: Sequence[str]) -> tuple[int, str]:
    """A quick run for status checks, which must not hang on a broken program."""
    return _run_with_timeout(argv, PROBE_TIMEOUT_S)


def probe_run(argv: Sequence[str]) -> tuple[int, str]:
    """Run one tool quickly (``PROBE_TIMEOUT_S``): exit code and combined output."""
    return _probe_run(argv)


def _run_with_timeout(argv: Sequence[str], timeout: float) -> tuple[int, str]:
    try:
        completed = subprocess.run(
            list(argv),
            capture_output=True,
            check=False,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)
    return completed.returncode, (completed.stdout + completed.stderr).strip()


@contextlib.contextmanager
def _handler_lock(directory: Path) -> Iterator[None]:
    """Hold an exclusive lock on the app directory while it is replaced or removed.

    Install and uninstall share it, so two of them never interleave their
    replace, register and rollback steps. The lock dies with the process.
    Without ``fcntl`` (Windows, where the app is never built) it does nothing.
    """
    if fcntl is None:
        yield
        return
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / LOCK_NAME).open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _patch_info_plist(
    path: Path, bunnify: Path, route_env: Mapping[str, str] | None = None
) -> None:
    """Make the compiled applet a web-link handler with its own identity.

    ``osacompile`` writes an applet with no bundle identifier, no URL types and a
    list of privacy prompts it will never need; this gives it the identifier
    Launch Services keys on, claims ``http`` and ``https``, hides it from the
    Dock (it only exists to receive links) and records what it was built for.
    """
    try:
        with path.open("rb") as handle:
            info = plistlib.load(handle)
    except (OSError, plistlib.InvalidFileException, ValueError) as exc:
        raise LinkHandlerError(
            f"Cannot read the built app's Info.plist: {exc}"
        ) from exc
    for key in [key for key in info if key.endswith("UsageDescription")]:
        del info[key]
    info.update(
        {
            "CFBundleDisplayName": "Bunnify Links",
            "CFBundleIdentifier": BUNDLE_ID,
            "CFBundleName": "Bunnify Links",
            "CFBundleURLTypes": [
                {
                    "CFBundleURLName": "Web link",
                    "CFBundleURLSchemes": ["http", "https"],
                }
            ],
            "CFBundleDocumentTypes": [
                {
                    "CFBundleTypeName": "HTML document",
                    "CFBundleTypeRole": "Viewer",
                    "LSHandlerRank": "Alternate",
                    "LSItemContentTypes": ["public.html", "public.xhtml"],
                }
            ],
            "NSUserActivityTypes": ["NSUserActivityTypeBrowsingWeb"],
            "LSUIElement": True,
            _BUNNIFY_PATH_KEY: str(bunnify),
            _ENV_KEY: dict(route_env or {}),
            _VERSION_KEY: HANDLER_VERSION,
        }
    )
    with path.open("wb") as handle:
        plistlib.dump(info, handle, fmt=plistlib.FMT_XML)


def _read_info(app: Path) -> dict[str, object] | None:
    try:
        with (app / "Contents" / "Info.plist").open("rb") as handle:
            data = plistlib.load(handle)
    except OSError, plistlib.InvalidFileException, ExpatError, ValueError:
        return None
    return data if isinstance(data, dict) else None


def _require_route_support(runner: RunFn, bunnify: Path) -> None:
    """Refuse to build an app around a ``bunnify`` that cannot route links.

    The app would be the default browser and every click would fail, so check
    first. The probe is ``--help``, which is eager and runs nothing: calling
    ``route`` itself on an older release would run an ordinary shortcut (start
    the server, save preferences, open a user-defined ``route`` shortcut).
    """
    code, output = runner([str(bunnify), "--help"])
    if code != 0:
        raise LinkHandlerError(
            f"Could not check that {bunnify} supports `bunnify route`: `--help` "
            f"exited with {code}. The existing link handler app, if any, was left "
            "unchanged."
        )
    if ROUTE_HELP_MARKER not in output:
        raise LinkHandlerError(
            f"{bunnify} does not support `bunnify route` yet (its --help does not "
            "list it). The link handler app needs a bunnify release that includes "
            "it; upgrade bunnify first. The existing link handler app, if any, was "
            "left unchanged."
        )


def _restore(runner: RunFn, backup: Path, target: Path) -> None:
    """Put the app this install moved aside back, if it moved one."""
    if backup.exists():
        shutil.move(str(backup), str(target))
        runner([str(LSREGISTER), "-f", str(target)])


def _route_env(environ: Mapping[str, str] | None) -> dict[str, str]:
    source = os.environ if environ is None else environ
    return {
        key: source[key] for key in ROUTE_ENV_VARS if (source.get(key) or "").strip()
    }


def _run_checked(runner: RunFn, argv: Sequence[str], what: str) -> None:
    code, output = runner(argv)
    if code != 0:
        detail = f": {output}" if output else ""
        raise LinkHandlerError(f"Could not {what} the link handler app{detail}")


def _swap_in(runner: RunFn, built: Path, target: Path, backup: Path) -> None:
    """Replace ``target`` with ``built`` and register it; undo it all on failure.

    Runs under :func:`_handler_lock`, so the rollback can only ever remove or
    restore what this call itself replaced.
    """
    if target.exists():
        runner([str(LSREGISTER), "-u", str(target)])
        backup.parent.mkdir()
        shutil.move(str(target), str(backup))
    try:
        shutil.copytree(built, target, symlinks=True)
    except FileExistsError as exc:
        # Someone else installed in the meantime; theirs is not ours to remove.
        raise LinkHandlerError(
            "Another install of the link handler app is in progress; "
            "run the command again once it finishes."
        ) from exc
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)  # the partial copy we made
        _restore(runner, backup, target)
        raise
    try:
        _run_checked(runner, [str(LSREGISTER), "-f", str(target)], "register")
    except BaseException:
        shutil.rmtree(target, ignore_errors=True)
        _restore(runner, backup, target)
        raise


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None
