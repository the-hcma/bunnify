"""Interactive and static onboarding after pipx install or upgrade."""

from __future__ import annotations

import shlex
import shutil
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from packaging.version import InvalidVersion, Version

from app.client import ClientError
from app.config import (
    default_bookmarks_path,
    env_file_path,
    format_server_preferences_summary,
    load_preferences,
)
from app.pipx_install import (
    install_macos_extra,
    macos_extra_installed,
    pipx_bunnify_display,
    pipx_bunnify_path,
    pipx_vcs_install_spec,
)
from app.pypi import pypi_latest_version
from app.theme import Theme
from app.version import (
    get_build_info,
    is_source_checkout,
    running_command_path,
)


@dataclass(frozen=True)
class InstallState:
    """Detected install / upgrade context for onboarding."""

    bookmarks_ready: bool
    command_path: str
    macos_extra: bool
    macos_platform: bool
    pipx_app_path: str | None
    pipx_version_label: str | None
    preferences_ready: bool
    pypi_latest: str | None
    server_agent_installed: bool
    source_checkout: bool
    spotty_agent_installed: bool
    upgrade_available: bool
    version_label: str
    vcs_install: str | None = None
    remote_mode: bool = False
    windows_platform: bool = False


def detect_install_state(
    *,
    read_executable_build: Callable[[Path], str | None],
    env_path: Path | None = None,
) -> InstallState:
    """Gather pipx, PyPI, macOS, and config state for onboarding."""
    package, commit = get_build_info()
    version_label = f"{package} ({commit})"
    command_path = running_command_path()
    pipx_app = pipx_bunnify_path()
    pipx_label = read_executable_build(pipx_app) if pipx_app is not None else None
    # A git install is judged by its commit, not by a version number PyPI
    # may share with it.
    vcs_install = pipx_vcs_install_spec()
    pypi_latest = None if vcs_install is not None else pypi_latest_version()
    upgrade_available = _upgrade_available(package, pypi_latest)
    bookmarks = default_bookmarks_path()
    preferences = load_preferences(env_path=env_path)
    spotty_installed = False
    server_installed = False
    if sys.platform == "win32":
        from app.spotty_bunny_agent_win32 import (
            is_agent_installed as windows_spotty_agent_installed,
        )

        spotty_installed = windows_spotty_agent_installed()
    if sys.platform == "darwin":
        from app.server_agent import is_agent_installed as server_agent_installed
        from app.spotty_bunny_agent import is_agent_installed as spotty_agent_installed

        spotty_installed = spotty_agent_installed()
        server_installed = server_agent_installed()
    return InstallState(
        bookmarks_ready=bookmarks.is_file(),
        command_path=command_path,
        macos_extra=macos_extra_installed(),
        macos_platform=sys.platform == "darwin",
        pipx_app_path=str(pipx_app) if pipx_app is not None else None,
        pipx_version_label=pipx_label,
        preferences_ready=preferences is not None,
        pypi_latest=pypi_latest,
        server_agent_installed=server_installed,
        source_checkout=is_source_checkout(),
        spotty_agent_installed=spotty_installed,
        upgrade_available=upgrade_available,
        version_label=version_label,
        vcs_install=vcs_install,
        remote_mode=preferences is not None and preferences.mode == "remote",
        windows_platform=sys.platform == "win32",
    )


def _quote_path(path: Path) -> str:
    """*path* quoted for one shell: POSIX sh, or PowerShell on Windows.

    ``list2cmdline`` quotes for the Windows C runtime, not for cmd.exe or
    PowerShell (a path with ``&`` would be split), so Windows gets PowerShell's
    single-quoted form and the guidance labels it.
    """
    if sys.platform == "win32":
        return "'" + str(path).replace("'", "''") + "'"
    return shlex.quote(str(path))


def format_onboarding_text(
    state: InstallState | None = None,
    *,
    read_executable_build: Callable[[Path], str | None] | None = None,
    include_summary: bool = True,
    env_path: Path | None = None,
) -> str:
    """Return post-install / post-upgrade next steps for the terminal.

    *include_summary* is False when the caller has already printed the install
    summary for this same state (``run_onboard`` does, before its prompts).
    """
    if state is None:
        reader = read_executable_build
        if reader is None:
            from app.cli import _read_executable_build as reader  # noqa: PLC0415

        state = detect_install_state(read_executable_build=reader, env_path=env_path)
    bookmarks = default_bookmarks_path()
    config = env_path if env_path is not None else env_file_path()
    # Follow-up commands must keep naming the same config file.
    setup_cmd = (
        f"bunnify --env-file {_quote_path(env_path)} setup"
        if env_path is not None
        else "bunnify setup"
    )
    reprint_cmd = (
        f"bunnify --env-file {_quote_path(env_path)} onboard"
        if env_path is not None
        else "bunnify onboard"
    )
    shell_note = (
        "   # PowerShell syntax"
        if env_path is not None and sys.platform == "win32"
        else ""
    )
    lines = ["Bunnify — next steps after install or upgrade", ""]
    if include_summary:
        lines.extend(_format_install_summary(state))
        lines.append("")
    step = 1
    # A remote server holds its own bookmarks; no local server starts here.
    if not state.bookmarks_ready and not state.remote_mode:
        lines.extend(
            [
                f"{step}. Bookmarks (required before the server starts):",
                "     "
                + setup_cmd
                + "   # offers to install the example shortcuts"
                + (" (PowerShell syntax)" if shell_note else ""),
                f"     # or create {bookmarks} yourself from bunnify.json.example",
                "",
            ]
        )
        step += 1
    if not state.preferences_ready:
        lines.extend(
            [
                f"{step}. Configure and start the server (local on a laptop;",
                "   remote for a home/always-on host):",
                f"     {setup_cmd}{shell_note}",
                "   Guide: https://github.com/the-hcma/bunnify/blob/main/docs/LOCAL.md",
                "",
            ]
        )
        step += 1
    lines.extend(
        [
            f"{step}. Configure Chrome or Edge using base_url from:",
            f"     {config}",
            "   Guide: https://github.com/the-hcma/bunnify/blob/main/CHROME_SETUP.md",
            "",
        ]
    )
    step += 1
    lines.extend(
        [
            f"{step}. Try it:  bunnify gh   (or address-bar keyword, e.g. b gh)",
            "",
        ]
    )
    if state.macos_platform:
        step += 1
        lines.extend(_format_spotty_bunny_section(state, step))
    elif state.windows_platform:
        step += 1
        lines.extend(_format_windows_spotty_bunny_section(state, step))
    lines.extend(
        [
            "Upgrade later (preferred):",
            "     bunnify upgrade   # shows from/to versions, then pipx upgrade",
            "   Bookmarks and config.toml are kept across upgrades.",
            "   If --version still shows a checkout SHA, PATH is using",
            "   ./scripts/bunnify or a repo .venv — the pipx app lives in",
            f"   {pipx_bunnify_display()}.",
            "",
            "Docs: https://github.com/the-hcma/bunnify",
            f"Re-print this message anytime:  {reprint_cmd}",
        ]
    )
    return "\n".join(lines)


def run_onboard(
    *,
    confirm_yes: Callable[[Callable[[str], str], str], bool] | None = None,
    print_fn: Callable[[str], None] | None = None,
    prompt_fn: Callable[[str], str] | None = None,
    read_executable_build: Callable[[Path], str | None] | None = None,
    run_upgrade: Callable[..., None] | None = None,
    theme: Theme | None = None,
    env_path: Path | None = None,
) -> None:
    """Print onboarding guidance; interactively upgrade and install macOS extras.

    ``env_path`` is the config file the browser-profile step saves to (the
    CLI's ``--env-file``); ``None`` means the default location.
    """
    from app.cli import _command_banner, _read_executable_build  # noqa: PLC0415

    log = print_fn or print
    ask = prompt_fn or input
    colors = theme if theme is not None else Theme(enabled=False)
    reader = read_executable_build or _read_executable_build
    state = detect_install_state(read_executable_build=reader, env_path=env_path)
    yes = confirm_yes
    if yes is None:
        from app.cli import _confirm_explicit_yes as yes  # noqa: PLC0415

    interactive = sys.stdin.isatty() and sys.stdout.isatty()
    log(colors.header(_command_banner("onboard")))
    summary = _format_install_summary(state)
    for line in summary:
        log(line)
    preferences = load_preferences(env_path=env_path)
    if preferences is not None and preferences.base_url:
        log("")
        log(colors.header("Current configuration"))
        for line in format_server_preferences_summary(preferences):
            log(line)
        if interactive:
            from app.cli import _retry_requested  # noqa: PLC0415

            if not _retry_requested(
                ask,
                colors.brand("Keep this configuration?") + colors.dim(" [Y/n]") + ": ",
            ):
                from app.cli import run_setup  # noqa: PLC0415

                log(colors.dim("Opening setup to reconfigure…"))
                try:
                    run_setup(
                        prompt_fn=ask,
                        env_path=env_path,
                        print_fn=log,
                        skip_keep_confirmation=True,
                        theme=colors,
                    )
                except ClientError as exc:
                    log(colors.err(f"error: {exc}"))
                else:
                    state = detect_install_state(
                        read_executable_build=reader, env_path=env_path
                    )
    log("")

    if interactive and state.upgrade_available and state.pypi_latest is not None:
        if yes(
            ask,
            colors.brand(f"Upgrade pipx install to {state.pypi_latest} now? [y/N]: "),
        ):
            upgrade = run_upgrade
            if upgrade is None:
                from app.cli import run_upgrade as upgrade  # noqa: PLC0415

            try:
                upgrade(print_fn=log, prompt_fn=ask, theme=colors, env_path=env_path)
            except ClientError as exc:
                log(colors.err(f"error: {exc}"))
            else:
                state = detect_install_state(
                    read_executable_build=reader, env_path=env_path
                )

    if interactive and state.macos_platform and not state.macos_extra:
        if yes(
            ask,
            colors.brand(
                "Install macOS dependencies for Spotty Bunny (PyObjC)? [y/N]: "
            ),
        ):
            pipx = shutil.which("pipx")
            if pipx is None:
                log(colors.warn("pipx not found on PATH; install PyObjC manually:"))
                log("  pipx install --force 'bunnify[macos]'")
            elif install_macos_extra(pipx):
                log(colors.ok("✓ Installed bunnify[macos] (PyObjC) via pipx"))
                state = detect_install_state(
                    read_executable_build=reader, env_path=env_path
                )
            else:
                log(colors.warn("pipx install --force 'bunnify[macos]' failed."))

    if interactive and state.macos_platform and state.macos_extra:
        preferences = load_preferences(env_path=env_path)
        installed_local_port: int | None = None
        if preferences is not None and preferences.mode == "local":
            if not state.server_agent_installed or yes(
                ask,
                colors.brand(
                    "Install or refresh the local Bunnify server LaunchAgent? [y/N]: "
                ),
            ):
                from app.server_agent import install_agent as install_server_agent

                port = preferences.local_port or 8000
                code = install_server_agent(
                    port=port,
                    print_err=lambda message: log(message),
                )
                if code == 0:
                    installed_local_port = port
                    log(colors.ok("✓ Local Bunnify server LaunchAgent is installed."))
                    state = detect_install_state(
                        read_executable_build=reader, env_path=env_path
                    )
                else:
                    log(
                        colors.warn(
                            "Server LaunchAgent install did not finish; "
                            "see messages above."
                        )
                    )
        reachability = preferences
        if installed_local_port is not None:
            from app.config import ServerPreferences

            reachability = ServerPreferences(
                mode="local",
                base_url=f"http://127.0.0.1:{installed_local_port}",
                local_port=installed_local_port,
            )
        if not _confirm_server_reachable_for_install(
            reachability,
            ask=ask,
            log=log,
            colors=colors,
            yes=yes,
        ):
            log(colors.warn("Skipping Spotty Bunny install (server not confirmed)."))
        else:
            prompt = (
                "Install or refresh Spotty Bunny (LaunchAgent + hotkey chord test)? "
                "[y/N]: "
            )
            if not state.spotty_agent_installed or yes(ask, colors.brand(prompt)):
                from app.spotty_bunny_agent import install_agent

                code = install_agent(
                    print_err=lambda message: log(message), prompt_fn=ask
                )
                if code == 0:
                    log(
                        colors.ok(
                            "✓ Spotty Bunny is installed and the hotkey chord works."
                        )
                    )
                    state = detect_install_state(
                        read_executable_build=reader, env_path=env_path
                    )
                else:
                    log(
                        colors.warn(
                            "Spotty Bunny install did not finish; see messages above."
                        )
                    )

    if interactive:
        from app.browsers import offer_default_profile  # noqa: PLC0415

        offer_default_profile(ask=ask, log=log, colors=colors, env_path=env_path)
        if state.macos_platform:
            # The agent was installed above, before any default existed, so its
            # install-time check could not see one; check now (non-blocking).
            from app.spotty_bunny_agent import (  # noqa: PLC0415
                warn_if_browser_profiles_blocked,
            )

            warn_if_browser_profiles_blocked(print_err=log)

    log("")
    # The summary above is repeated only if the flow changed the install
    # (an upgrade, PyObjC, a new agent), so it is never printed twice for
    # the same state.
    log(
        format_onboarding_text(
            state,
            include_summary=_format_install_summary(state) != summary,
            env_path=env_path,
        )
    )


def _confirm_server_reachable_for_install(
    preferences: object | None,
    *,
    ask: Callable[[str], str],
    log: Callable[[str], None],
    colors: Theme,
    yes: Callable[[Callable[[str], str], str], bool],
) -> bool:
    """Return True when healthy, or when the user confirms continuing anyway."""
    from app.client import check_health
    from app.config import ServerPreferences

    if preferences is None or not isinstance(preferences, ServerPreferences):
        return True
    base_url = preferences.base_url
    if not base_url:
        return True
    if check_health(base_url):
        return True
    kind = "Remote" if preferences.mode == "remote" else "Local"
    log(colors.warn(f"{kind} Bunnify at {base_url} is not reachable."))
    return yes(
        ask,
        colors.warn("Continue installing Spotty Bunny anyway? [y/N]: "),
    )


def _format_install_summary(state: InstallState) -> list[str]:
    lines = [f"Already installed: {state.version_label}", f"  {state.command_path}"]
    if state.pipx_app_path is not None:
        lines.append("pipx app:")
        if state.pipx_version_label is not None:
            lines.append(f"  {state.pipx_version_label}")
        lines.append(f"  {state.pipx_app_path}")
    elif not state.source_checkout:
        lines.append(f"pipx app: not found ({pipx_bunnify_display()})")
    if state.source_checkout:
        lines.append(
            "Note: this process is a git checkout; `bunnify upgrade` updates the "
            "pipx app, not this tree."
        )
    if state.vcs_install is not None:
        lines.append(f"Installed from git: {state.vcs_install}")
        lines.append("  (PyPI is not consulted; `bunnify upgrade` re-installs from it)")
    elif state.pypi_latest is not None:
        if state.upgrade_available:
            lines.append(f"PyPI latest: {state.pypi_latest} (upgrade available)")
        else:
            lines.append(f"PyPI latest: {state.pypi_latest} (up to date)")
    if state.macos_platform:
        extra = "installed" if state.macos_extra else "not installed"
        lines.append(f"macOS Spotty Bunny dependencies (PyObjC): {extra}")
        if state.server_agent_installed:
            lines.append("Bunnify server LaunchAgent: installed")
        else:
            lines.append("Bunnify server LaunchAgent: not installed")
        if state.spotty_agent_installed:
            lines.append("Spotty Bunny LaunchAgent: installed")
        else:
            lines.append("Spotty Bunny LaunchAgent: not installed")
    if state.windows_platform:
        task = "installed" if state.spotty_agent_installed else "not installed"
        lines.append(f"Spotty Bunny Scheduled Task: {task}")
    return lines


_LINK_ROUTING_LINES = (
    "   Link routing (optional): install also builds the Bunnify Links app, which",
    "   sends clicked links to the browser profile your url_rules pick:",
    "     bunnify spotty-bunny links status   # then choose Bunnify Links as the",
    "     # default web browser in System Settings (see docs/CONFIG.md, url_rules)",
)


def _format_spotty_bunny_section(state: InstallState, step: int) -> list[str]:
    if state.macos_extra and state.spotty_agent_installed:
        return [
            f"{step}. macOS Spotty Bunny (optional search box): installed",
            "     bunnify spotty-bunny status",
            "     bunnify upgrade && bunnify spotty-bunny upgrade",
            "     # (`bunnify upgrade` also refreshes both LaunchAgents)",
            "     bunnify spotty-bunny uninstall",
            *_LINK_ROUTING_LINES,
            "   Guide: https://github.com/the-hcma/bunnify/blob/main/docs/LOCAL.md",
            "",
        ]
    if state.macos_extra:
        return [
            f"{step}. macOS Spotty Bunny (optional search box):",
            "     bunnify spotty-bunny install    # LaunchAgent + chord test",
            "     bunnify spotty-bunny status",
            *_LINK_ROUTING_LINES,
            "   Guide: https://github.com/the-hcma/bunnify/blob/main/docs/LOCAL.md",
            "",
        ]
    return [
        f"{step}. macOS Spotty Bunny (optional search box):",
        "     bunnify onboard                 # offers macOS deps + install",
        "     pipx install --force 'bunnify[macos]'",
        "     bunnify spotty-bunny install",
        *_LINK_ROUTING_LINES,
        "   Guide: https://github.com/the-hcma/bunnify/blob/main/docs/LOCAL.md",
        "",
    ]


def _format_windows_spotty_bunny_section(state: InstallState, step: int) -> list[str]:
    if state.spotty_agent_installed:
        return [
            f"{step}. Windows Spotty Bunny (optional search box): installed",
            "     bunnify spotty-bunny status",
            "     bunnify upgrade   # also refreshes the Scheduled Task",
            "     bunnify spotty-bunny uninstall",
            "   Guide: https://github.com/the-hcma/bunnify/blob/main/docs/LOCAL.md",
            "",
        ]
    return [
        f"{step}. Windows Spotty Bunny (optional search box):",
        "     bunnify spotty-bunny install    # Scheduled Task, starts at logon",
        "     bunnify spotty-bunny status",
        "   Guide: https://github.com/the-hcma/bunnify/blob/main/docs/LOCAL.md",
        "",
    ]


def _upgrade_available(package: str, pypi_latest: str | None) -> bool:
    if pypi_latest is None:
        return False
    try:
        return Version(package) < Version(pypi_latest)
    except InvalidVersion:
        return False
