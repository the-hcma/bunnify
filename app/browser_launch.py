"""Launch a URL in a specific Edge/Chrome profile (macOS and Windows).

Only used when a shortcut carries a ``browser`` block; shortcuts without one
keep opening through ``webbrowser.open`` (default browser, default profile).
There is deliberately no fallback: if the requested browser or profile cannot
be found, :class:`BrowserLaunchError` is raised and nothing is opened.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import plistlib
import re
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from xml.parsers.expat import ExpatError

from app.browser_spec import BROWSER_APPS, BrowserSpec
from app.client import ClientError
from app.config import current_host, data_dir

LAUNCH_TIMEOUT_SECONDS = 10.0
PROFILE_CACHE_NAME = "browser-profiles.json"
PROFILE_CACHE_VERSION = 2
"""Version 2 added the signed-in accounts next to the names. A file without a
``version`` is version 1: it still resolves names, it just cannot resolve an
account email until a terminal run refreshes it."""

_MAC_APP_NAMES = {"edge": "Microsoft Edge", "chrome": "Google Chrome"}
_MAC_BUNDLE_IDS = {
    "com.microsoft.edgemac": "edge",
    "com.google.chrome": "chrome",
}
_MAC_USER_DATA = {
    "edge": Path("Library/Application Support/Microsoft Edge"),
    "chrome": Path("Library/Application Support/Google/Chrome"),
}
_WIN_EXECUTABLES = {"edge": "msedge.exe", "chrome": "chrome.exe"}
_WIN_USER_DATA = {
    "edge": Path("Microsoft") / "Edge" / "User Data",
    "chrome": Path("Google") / "Chrome" / "User Data",
}
_WIN_PROG_ID_PREFIXES = (("MSEdgeHTM", "edge"), ("ChromeHTML", "chrome"))
_DISPLAY_NAMES = {"edge": "Edge", "chrome": "Chrome"}

_WIN_DETACHED_PROCESS = 0x00000008
_WIN_CREATE_NEW_PROCESS_GROUP = 0x00000200


class BrowserLaunchError(ClientError):
    """The requested browser/profile cannot be used; nothing was opened."""


class BrowserProfilesAccessError(BrowserLaunchError):
    """The OS denied reading the browser's profile list (macOS privacy)."""


class BrowserProfileNotFoundError(BrowserLaunchError):
    """A shortcut names a profile that does not exist on this machine.

    Usually the shortcut was set up on another machine (a work laptop, say)
    that shares the same bookmarks, so nothing is opened and the message says
    so instead of just failing.
    """


class BrowserProfilesMissingError(BrowserLaunchError):
    """The browser has no ``Local State`` yet (never run, or not installed)."""


@dataclass(frozen=True)
class ProfileInfo:
    """One browser profile as listed in the browser's ``Local State``."""

    directory: str
    name: str
    account: str | None = None


@dataclass(frozen=True)
class LaunchPlan:
    """A validated, ready-to-run browser launch."""

    app: str
    profile_name: str | None
    profile_dir: str | None
    argv: tuple[str, ...]

    def describe(self) -> str:
        """One-line human description (``Edge, profile "Work"``)."""
        text = _DISPLAY_NAMES[self.app]
        if self.profile_name:
            text += f', profile "{self.profile_name}"'
        return text


FindAppFn = Callable[[str], str | None]
DefaultBrowserFn = Callable[[], str | None]
RunFn = Callable[[tuple[str, ...]], int]


def browser_from_identifier(identifier: str | None) -> str | None:
    """Map a macOS bundle id or Windows ProgId to ``edge``/``chrome``."""
    if not identifier:
        return None
    mac = _MAC_BUNDLE_IDS.get(identifier.lower())
    if mac:
        return mac
    for prefix, app in _WIN_PROG_ID_PREFIXES:
        if identifier.startswith(prefix):
            return app
    return None


def _mac_launch_services_plist(home: Path) -> Path:
    return (
        home
        / "Library"
        / "Preferences"
        / "com.apple.LaunchServices"
        / "com.apple.launchservices.secure.plist"
    )


def launch_services_readable(*, home: Path | None = None) -> bool:
    """False when the macOS handler file exists but cannot be read or parsed.

    ``detect_default_browser_id`` answers ``None`` both for "the system default"
    and for a file it could not read; this tells the two apart. A missing file
    is readable here: no choice was ever recorded, so Safari handles links.
    """
    path = _mac_launch_services_plist(home or Path.home())
    try:
        with path.open("rb") as handle:
            plistlib.load(handle)
    except FileNotFoundError:
        return True
    except OSError, plistlib.InvalidFileException, ValueError, ExpatError:
        return False
    return True


def detect_default_browser_id(
    *,
    platform: str | None = None,
    home: Path | None = None,
    scheme: str = "https",
) -> str | None:
    """Return the raw default-browser identifier for *scheme* links, if known."""
    platform = platform or sys.platform
    if platform == "darwin":
        path = _mac_launch_services_plist(home or Path.home())
        try:
            with path.open("rb") as handle:
                data = plistlib.load(handle)
        except OSError, plistlib.InvalidFileException, ValueError, ExpatError:
            return None
        handlers = data.get("LSHandlers") if isinstance(data, dict) else None
        if not isinstance(handlers, list):
            return None
        for handler in handlers:
            if not isinstance(handler, dict):
                continue
            if str(handler.get("LSHandlerURLScheme", "")).lower() != scheme:
                continue
            role = handler.get("LSHandlerRoleAll") or handler.get("LSHandlerRoleViewer")
            return role if isinstance(role, str) else None
        return None
    if platform == "win32":
        try:
            import winreg

            key_path = (
                r"Software\Microsoft\Windows\Shell\Associations"
                rf"\UrlAssociations\{scheme}\UserChoice"
            )
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
                value, _kind = winreg.QueryValueEx(key, "ProgId")
        except ImportError, OSError:
            return None
        return value if isinstance(value, str) else None
    return None


def find_installed_app(
    app: str,
    *,
    platform: str | None = None,
    home: Path | None = None,
    system_apps: Path = Path("/Applications"),
) -> str | None:
    """Return the macOS app bundle path / Windows executable path, or ``None``."""
    platform = platform or sys.platform
    if platform == "darwin":
        bundle = f"{_MAC_APP_NAMES[app]}.app"
        for root in (system_apps, (home or Path.home()) / "Applications"):
            candidate = root / bundle
            if candidate.is_dir():
                return str(candidate)
        return None
    if platform == "win32":
        exe = _WIN_EXECUTABLES[app]
        try:
            import winreg

            key_path = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe}"
            for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                try:
                    with winreg.OpenKey(hive, key_path) as key:
                        value, _kind = winreg.QueryValueEx(key, "")
                except OSError:
                    continue
                if isinstance(value, str) and Path(value).is_file():
                    return value
        except ImportError:
            return None
        return None
    return None


def user_data_dir(
    app: str,
    *,
    platform: str | None = None,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """Return the browser's user-data directory (holds ``Local State``)."""
    platform = platform or sys.platform
    if platform == "darwin":
        return (home or Path.home()) / _MAC_USER_DATA[app]
    if platform == "win32":
        env = env if env is not None else os.environ
        local = env.get("LOCALAPPDATA")
        if not local:
            return None
        return Path(local) / _WIN_USER_DATA[app]
    return None


def _is_profile_dir_name(name: object) -> bool:
    """True for a plain single-component directory name (no paths, drives, ``..``)."""
    return (
        isinstance(name, str)
        and name not in ("", ".", "..")
        and "/" not in name
        and ":" not in name  # drive-relative (D:Profile 1) / NTFS stream names
        and "\\" not in name
        and "\x00" not in name
    )


def macos_profile_access_hint(executable: str | None = None) -> str:
    """How to grant macOS access to the browser's profile list.

    TCC attributes the read to the process that started this one: the
    terminal app for a command run from a terminal, or the executable launchd
    started (the real ``python`` behind a venv, not the ``Python.app`` it hands
    off to) for Spotty Bunny. The hint names both so neither path is misled.
    """
    exe = os.path.realpath(executable or sys.executable)
    return (
        "macOS blocked access to the browser's profile data. Under System "
        "Settings → Privacy & Security → Full Disk Access, add the app that "
        "started this: your terminal app when you ran it from a terminal, or, "
        f"for Spotty Bunny (launchd), this executable: {exe} "
        "(run `spotty-bunny doctor` for steps). Then restart the process"
    )


def list_profile_details(user_data: Path) -> list[ProfileInfo]:
    """List profiles (directory, display name, account) from ``Local State``.

    Entries whose directory is missing on disk are stale cache and ignored, so
    a pin to one is an error rather than a silently created fresh profile.
    Malformed state raises :class:`BrowserLaunchError`; a macOS privacy denial
    raises :class:`BrowserProfilesAccessError` with the fix.
    """
    state_path = user_data / "Local State"
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except PermissionError as exc:
        detail = f"Cannot read browser profiles from {state_path}: {exc}"
        if exc.errno != errno.EPERM:
            # EACCES is an ordinary file-mode problem; Full Disk Access would
            # not fix it, so do not send the user there.
            raise BrowserLaunchError(detail) from exc
        if sys.platform == "darwin":
            detail += f". {macos_profile_access_hint()}"
        raise BrowserProfilesAccessError(detail) from exc
    except FileNotFoundError as exc:
        raise BrowserProfilesMissingError(
            f"Cannot read browser profiles from {state_path}: {exc}"
        ) from exc
    except (OSError, ValueError) as exc:
        raise BrowserLaunchError(
            f"Cannot read browser profiles from {state_path}: {exc}"
        ) from exc
    section = state.get("profile") if isinstance(state, dict) else None
    cache = section.get("info_cache") if isinstance(section, dict) else None
    if not isinstance(cache, dict):
        raise BrowserLaunchError(
            f"Unexpected profile data in {state_path}: no profile.info_cache"
        )
    profiles: list[ProfileInfo] = []
    for directory, info in cache.items():
        name = info.get("name") if isinstance(info, dict) else None
        if (
            isinstance(name, str)
            and _is_profile_dir_name(directory)
            and (user_data / directory).is_dir()
        ):
            account = info.get("user_name") if isinstance(info, dict) else None
            profiles.append(
                ProfileInfo(
                    directory=directory,
                    name=name,
                    account=account if isinstance(account, str) and account else None,
                )
            )
    return profiles


def list_profiles(user_data: Path) -> dict[str, str]:
    """Map profile directory name to display name from ``Local State``."""
    return {info.directory: info.name for info in list_profile_details(user_data)}


def installed_browser_profiles(
    *,
    platform: str | None = None,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    find_app: FindAppFn | None = None,
    on_error: Callable[[BrowserLaunchError], None] | None = None,
) -> dict[str, list[ProfileInfo]]:
    """Profiles of every installed Edge/Chrome, keyed by ``edge``/``chrome``.

    A browser that is not installed or has never been run (no ``Local State``)
    is omitted. A browser whose state is malformed or denied is skipped while
    another yields profiles, and its error is passed to ``on_error`` so the
    caller can still tell the user (for example the Full Disk Access fix);
    when no browser yields profiles, the first error propagates as
    :class:`BrowserLaunchError`.
    """
    platform = platform or sys.platform
    locate = find_app or (
        lambda name: find_installed_app(name, platform=platform, home=home)
    )
    found: dict[str, list[ProfileInfo]] = {}
    errors: list[BrowserLaunchError] = []
    for app in BROWSER_APPS:
        if locate(app) is None:
            continue
        data_dir = user_data_dir(app, platform=platform, home=home, env=env)
        if data_dir is None:
            continue
        try:
            # Read, don't stat: a macOS privacy denial must surface as an
            # access error, not look like "no profiles".
            profiles = list_profile_details(data_dir)
        except BrowserProfilesMissingError:
            continue
        except BrowserLaunchError as exc:
            # One broken browser must not hide a working one.
            errors.append(exc)
            continue
        if profiles:
            found[app] = profiles
    if errors and not found:
        first, others = errors[0], errors[1:]
        if on_error is not None:
            for error in others:
                on_error(error)  # the first one is raised, so none is lost
        elif others:
            raise type(first)(" | ".join(str(error) for error in errors)) from first
        raise first
    if on_error is not None:
        for error in errors:
            on_error(error)
    return found


def display_name(app: str) -> str:
    """``Edge`` / ``Chrome`` for a browser key."""
    return _DISPLAY_NAMES[app]


_ACCOUNT_PATTERN = re.compile(r"[^@\s]+@[^@\s]+")


def looks_like_account(pin: str) -> bool:
    """True for a pin shaped like an account email (``me@example.com``).

    Only used to decide whether an error should talk about accounts: a display
    name such as ``hcma @ BRK Tech`` has spaces around its ``@`` and is not one.
    """
    return _ACCOUNT_PATTERN.fullmatch(pin) is not None


def match_profile_dirs(
    profile: str,
    names: Mapping[str, str],
    accounts: Mapping[str, str] | None = None,
) -> tuple[list[str], bool]:
    """Directories a ``profile`` pin selects, and whether an account matched.

    A pin is the profile's display name (exact, case-sensitive) or the account
    signed in to it (an email, case-insensitive). Both are looked at together
    so a name that happens to equal another profile's email is reported as the
    ambiguity it is, never resolved by picking one silently.
    """
    wanted = profile.casefold()
    by_account = {d for d, a in (accounts or {}).items() if a.casefold() == wanted}
    by_name = {d for d, n in names.items() if n == profile}
    return sorted(by_account | by_name), bool(by_account)


def describe_profiles(
    names: Mapping[str, str], accounts: Mapping[str, str] | None = None
) -> str:
    """``"Work" (me@corp.example), "Home"`` for an error message, sorted by name."""
    shown = accounts or {}
    items = sorted(names.items(), key=lambda item: (item[1], item[0]))
    parts = [
        f'"{name}" ({shown[directory]})' if directory in shown else f'"{name}"'
        for directory, name in items
    ]
    return ", ".join(parts) or "none"


def resolve_profile_dir(
    app: str,
    profile: str,
    profiles: Mapping[str, str],
    accounts: Mapping[str, str] | None = None,
) -> str:
    """Return the directory of the profile ``profile`` names, or raise.

    ``profile`` is a display name (exact) or a signed-in account email
    (case-insensitive); ``accounts`` maps directory to account. More than one
    match is an error: the shortcut never guesses between profiles.
    """
    matches, by_account = match_profile_dirs(profile, profiles, accounts)
    if len(matches) == 1:
        return matches[0]
    label = _DISPLAY_NAMES[app]
    if len(matches) > 1:
        if not by_account:
            raise BrowserLaunchError(
                f'{label} has {len(matches)} profiles named "{profile}" '
                f"({', '.join(matches)}); rename one so the shortcut is unambiguous"
            )
        shown = accounts or {}
        candidates = ", ".join(
            f'{d} ("{profiles.get(d, d)}"'
            + (f", {shown[d]}" if d in shown else "")
            + ")"
            for d in matches
        )
        raise BrowserLaunchError(
            f'{label} has {len(matches)} profiles that "{profile}" names by '
            f"display name or signed-in account: {candidates}. Nothing was opened "
            "because it would be a guess. Sign one profile out of the shared "
            "account, rename a profile whose display name is that email, or pin "
            "the one you mean by a display name that matches only it"
        )
    available = describe_profiles(profiles, accounts)
    account = looks_like_account(profile)
    raise BrowserProfileNotFoundError(
        f'{label} has no profile named "{profile}"'
        f"{' (or signed in as that account)' if account else ''} "
        f"on this machine ({current_host()}). "
        "This shortcut was probably set up for a different machine (for example a "
        "work laptop), so nothing was opened. "
        f"Profiles here: {available}. To use it here, create or rename a profile "
        f"with that exact name, {'sign one in as that account, ' if account else ''}"
        "or point the shortcut at one of these."
    )


def profile_cache_path() -> Path:
    """Base of the profile cache: ``browser-profiles.json`` in the data dir.

    Each browser's profiles live in their own file next to it (see
    :func:`_cache_file`), so concurrent saves for different browsers never
    overwrite each other.
    """
    return data_dir() / PROFILE_CACHE_NAME


def _cache_file(cache_path: Path, user_data: Path) -> Path:
    digest = hashlib.sha256(str(user_data).encode("utf-8")).hexdigest()[:12]
    return cache_path.with_name(f"{cache_path.stem}-{digest}{cache_path.suffix}")


def save_profile_cache(
    cache_path: Path,
    user_data: Path,
    profiles: Mapping[str, str],
    accounts: Mapping[str, str] | None = None,
) -> None:
    """Remember ``profiles`` (directory to display name) for ``user_data``.

    ``accounts`` (directory to signed-in account) is kept beside the names so
    a pin by email resolves from the remembered list too.

    Best effort: a cache that cannot be written is only a missed optimization.
    """
    target = _cache_file(cache_path, user_data)
    # Replace atomically so a launch reading at the same moment sees the old
    # file or the new one, never a half-written one.
    scratch = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {
                "version": PROFILE_CACHE_VERSION,
                "user_data": str(user_data),
                "profiles": dict(profiles),
                "accounts": dict(accounts or {}),
            },
            indent=2,
            sort_keys=True,
        )
        # The file holds signed-in account emails: owner-only from creation,
        # whatever the umask, and the replace carries that over an older cache.
        scratch.unlink(missing_ok=True)
        fd = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.replace(scratch, target)
    except OSError:
        pass
    finally:
        try:
            scratch.unlink(missing_ok=True)
        except OSError:
            pass  # best effort, like the write itself


def load_profile_cache_details(
    cache_path: Path, user_data: Path
) -> tuple[dict[str, str], dict[str, str] | None] | None:
    """The remembered ``(names, accounts)`` for ``user_data``, or ``None``.

    ``accounts`` is ``None`` for a file saved before accounts were kept (or one
    whose accounts are unusable), which still resolves names but not an email:
    that is different from "no profile has an account", which is ``{}``.
    """
    try:
        known = json.loads(_cache_file(cache_path, user_data).read_text("utf-8"))
    except OSError, ValueError:
        return None
    entry = known.get("profiles") if isinstance(known, dict) else None
    if not isinstance(entry, dict):
        return None
    cached = {
        directory: name
        for directory, name in entry.items()
        if isinstance(name, str)
        and _is_profile_dir_name(directory)
        # A deleted profile must not resolve: launching it would create a
        # fresh one, which the live reader refuses for the same reason.
        and (user_data / directory).is_dir()
    }
    if not cached:
        return None
    raw_accounts = known.get("accounts")
    version = known.get("version")
    if not (
        isinstance(version, int)
        and not isinstance(version, bool)
        and version >= PROFILE_CACHE_VERSION
        and isinstance(raw_accounts, dict)
    ):
        return cached, None
    accounts = {
        directory: account
        for directory, account in raw_accounts.items()
        if directory in cached and isinstance(account, str) and account
    }
    return cached, accounts


def load_profile_cache(cache_path: Path, user_data: Path) -> dict[str, str] | None:
    """The remembered profiles for ``user_data``, or ``None`` when there are none."""
    details = load_profile_cache_details(cache_path, user_data)
    return details[0] if details is not None else None


def refresh_profile_cache(
    cache_path: Path,
    *,
    platform: str | None = None,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    find_app: FindAppFn | None = None,
) -> list[str]:
    """Re-read every installed browser's profiles into the cache.

    Run it from a process macOS lets read them (a terminal). Returns the
    browsers refreshed; errors for one browser are skipped, not raised.
    """
    platform = platform or sys.platform
    refreshed: list[str] = []
    for app in BROWSER_APPS:
        locate = find_app or (
            lambda name: find_installed_app(name, platform=platform, home=home)
        )
        if locate(app) is None:
            continue
        user_data = user_data_dir(app, platform=platform, home=home, env=env)
        if user_data is None:
            continue
        try:
            details = list_profile_details(user_data)
        except BrowserLaunchError:
            continue
        save_profile_cache(
            cache_path,
            user_data,
            {info.directory: info.name for info in details},
            {info.directory: info.account for info in details if info.account},
        )
        refreshed.append(app)
    return refreshed


class _ProfileList(dict[str, str]):
    """Profiles by directory; ``from_cache`` when a denied read fell back to memory.

    ``accounts`` maps directory to signed-in account. ``accounts_known`` is
    false for a remembered list saved before accounts were kept, where an
    email pin cannot be resolved (as opposed to matching nothing).
    """

    from_cache: bool = False
    accounts: dict[str, str]
    accounts_known: bool = True

    def __init__(
        self,
        names: Mapping[str, str] | None = None,
        accounts: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(names or {})
        self.accounts = dict(accounts or {})


def _profiles_for_launch(user_data: Path, cache_path: Path | None) -> _ProfileList:
    """Live profiles, remembered; or the remembered ones when macOS denies the read.

    The link handler app has no Full Disk Access, so it cannot read the
    browser's ``Local State``; it uses what a terminal run remembered.
    """
    try:
        details = list_profile_details(user_data)
    except BrowserProfilesAccessError as exc:
        cached = (
            load_profile_cache_details(cache_path, user_data)
            if cache_path is not None
            else None
        )
        if cached is None:
            raise BrowserProfilesAccessError(
                f"{exc}. Or, without granting anything: run `spotty-bunny links "
                "install` (or any browser shortcut) from a terminal once, which "
                "remembers the profile names for this app"
            ) from exc
        names, accounts = cached
        remembered = _ProfileList(names, accounts)
        remembered.from_cache = True
        remembered.accounts_known = accounts is not None
        return remembered
    names = {info.directory: info.name for info in details}
    accounts = {info.directory: info.account for info in details if info.account}
    profiles = _ProfileList(names, accounts)
    if cache_path is not None:
        save_profile_cache(cache_path, user_data, names, accounts)
    return profiles


def plan_launch(
    url: str,
    spec: BrowserSpec,
    *,
    platform: str | None = None,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    find_app: FindAppFn | None = None,
    default_browser: DefaultBrowserFn | None = None,
    profile_cache: Path | None = None,
) -> LaunchPlan:
    """Validate ``spec`` against this machine and build the launch command.

    ``profile_cache`` is where profile names are remembered; a read macOS
    denies falls back to it.

    Raises :class:`BrowserLaunchError` for every unsatisfiable request.
    """
    platform = platform or sys.platform
    if platform not in ("darwin", "win32"):
        raise BrowserLaunchError(
            "Per-shortcut browser selection is supported on macOS and Windows only"
        )
    app = spec.app
    if app is None:
        detect = default_browser or (
            lambda: detect_default_browser_id(platform=platform, home=home)
        )
        identifier = detect()
        app = browser_from_identifier(identifier)
        if app is None:
            raise BrowserLaunchError(
                f'Profile "{spec.profile}" needs the default browser to be Edge '
                f"or Chrome, but it is {identifier or 'unknown'}; set "
                '"app" on the shortcut to choose a browser explicitly'
            )
    locate = find_app or (
        lambda name: find_installed_app(name, platform=platform, home=home)
    )
    app_path = locate(app)
    if app_path is None:
        raise BrowserLaunchError(f"{_DISPLAY_NAMES[app]} is not installed")

    profile_dir: str | None = None
    if spec.profile is not None:
        data_dir = user_data_dir(app, platform=platform, home=home, env=env)
        if data_dir is None:
            raise BrowserLaunchError(
                f"Cannot locate {_DISPLAY_NAMES[app]} profile data on this machine"
            )
        known = _profiles_for_launch(data_dir, profile_cache)
        if (
            known.from_cache
            and not known.accounts_known
            and looks_like_account(spec.profile)
        ):
            # Without account data an email-shaped pin could match a profile by
            # name while another is signed in as that email; the live resolver
            # would call that ambiguous, so do not guess from an old list.
            raise BrowserProfileNotFoundError(
                f'Cannot resolve "{spec.profile}" (an account email) from the list '
                "remembered by an older Bunnify, which holds no account emails. "
                "Run `spotty-bunny links install` from a terminal to refresh it."
            )
        try:
            profile_dir = resolve_profile_dir(app, spec.profile, known, known.accounts)
        except BrowserProfileNotFoundError as exc:
            if not known.from_cache:
                raise
            # The list is what a terminal remembered, not what exists now: the
            # profile may simply be newer than the last refresh.
            remembered = describe_profiles(known, known.accounts)
            older = (
                " The remembered list was saved by an older Bunnify and holds no "
                "account emails, so a pin by email cannot match it."
                if not known.accounts_known and looks_like_account(spec.profile)
                else ""
            )
            account = (
                " (or signed in as that account)"
                if looks_like_account(spec.profile)
                else ""
            )
            raise BrowserProfileNotFoundError(
                f'{_DISPLAY_NAMES[app]} has no profile named "{spec.profile}"'
                f"{account} in the list remembered from the last "
                "terminal run (macOS blocks reading it from here). Remembered "
                f"profiles: {remembered}.{older} If the profile is new, was "
                "renamed or signed in since, run `spotty-bunny links install` "
                "from a terminal to refresh it."
            ) from exc

    if platform == "darwin":
        argv: list[str] = ["open"]
        if profile_dir is None:
            argv += ["-a", app_path, url]
        else:
            argv += [
                "-na",
                app_path,
                "--args",
                f"--profile-directory={profile_dir}",
                url,
            ]
    else:
        argv = [app_path]
        if profile_dir is not None:
            argv.append(f"--profile-directory={profile_dir}")
        argv.append(url)
    return LaunchPlan(
        app=app,
        profile_name=spec.profile,
        profile_dir=profile_dir,
        argv=tuple(argv),
    )


def _default_run(argv: tuple[str, ...]) -> int:
    if sys.platform == "win32":
        subprocess.Popen(
            argv,
            close_fds=True,
            creationflags=_WIN_DETACHED_PROCESS | _WIN_CREATE_NEW_PROCESS_GROUP,
        )
        return 0
    completed = subprocess.run(
        argv, check=False, timeout=LAUNCH_TIMEOUT_SECONDS, capture_output=True
    )
    return completed.returncode


def launch(plan: LaunchPlan, *, run: RunFn | None = None) -> None:
    """Run a validated plan; raises :class:`BrowserLaunchError` on failure."""
    runner = run or _default_run
    try:
        code = runner(plan.argv)
    except (OSError, subprocess.SubprocessError) as exc:
        raise BrowserLaunchError(f"Failed to launch {plan.describe()}: {exc}") from exc
    if code != 0:
        raise BrowserLaunchError(f"Failed to launch {plan.describe()} (exit {code})")
