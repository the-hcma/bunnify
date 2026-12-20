"""Bunnify CLI — open shortcuts in the default browser."""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
import webbrowser
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import click
from prompt_toolkit.enums import EditingMode
from prompt_toolkit.shortcuts import CompleteStyle

from app.browser_default import apply_default_browser
from app.browser_launch import launch, plan_launch, profile_cache_path
from app.browser_spec import BrowserSpec
from app.client import (
    DEFAULT_BASE_URL,
    ClientError,
    HealthStatus,
    KeyEntry,
    check_health,
    fetch_health,
    fetch_key_entries,
    fetch_keys,
    fetch_suggestions,
    lookup_key_entry,
    resolve_shortcut,
)
from app.coherence import (
    assess_local_coherence,
    builds_match,
    classify_server_skew,
    cli_is_newer_than,
    ensure_local_spotty_aligned,
    format_build_label,
    offer_remote_build_mismatch,
    running_spotty_commit,
)
from app.config import (
    LOCAL_PORT_FILE_NAME,
    MIN_LOCAL_PORT,
    ConfigParseError,
    ServerPreferences,
    completion_script_bytes,
    ensure_user_bookmarks,
    env_file_path,
    format_server_preferences_summary,
    legacy_config_env_file_path,
    legacy_env_file_path,
    load_preferences,
    read_base_url_from_env_file,
    resolve_base_url,
    run_dir,
    save_preferences,
    seed_config_from_example,
)
from app.github_complete import (
    bootstrap_github_completion_cache,
    ensure_github_authenticated,
    gh_install_guidance,
    gh_is_available,
    github_doctor_report,
    suggest_param_values,
)
from app.interactive import (
    REPL_META_COMMANDS,
    REPL_META_NAMES,
    create_repl_session,
    default_edit_mode_from_environ,
    editing_mode_enum,
    normalize_edit_mode_choice,
    read_shortcut_query,
    repl_prompt_message,
)
from app.local_server import ensure_local_server, port_is_free, stop_local_server
from app.onboard import run_onboard
from app.pipx_install import (
    install_macos_extra,
    macos_extra_installed,
    pipx_bunnify_display,
    pipx_bunnify_path,
    pipx_vcs_install_spec,
)
from app.pypi import github_latest_release_version as _github_latest_release_version
from app.pypi import pypi_cache_lag_notice as _pypi_cache_lag_notice
from app.pypi import pypi_latest_version as _pypi_latest_version
from app.theme import Theme, stdout_color_enabled
from app.usage import format_key_usage_lines
from app.version import (
    build_info,
    build_version,
    get_build_info,
    is_source_checkout,
    running_command_path,
)

BUILD_INFO = build_info()

if TYPE_CHECKING:
    from app.server_agent import ServerOrigin


def ensure_ready_base_url(
    *,
    cli_value: str | None = None,
    environ: dict[str, str] | None = None,
    env_path: Path | None = None,
    prompt_fn: Callable[[str], str] | None = None,
    allow_prompt: bool | None = None,
    print_fn: Callable[[str], None] | None = None,
) -> str:
    """Resolve preferences and return a verified or explicitly overridden URL."""
    ask = prompt_fn or input
    log = print_fn or click.echo
    interactive = (
        allow_prompt
        if allow_prompt is not None
        else sys.stdin.isatty() and sys.stdout.isatty()
    )
    if cli_value is not None and cli_value.strip():
        base_url = resolve_base_url(cli_value=cli_value, persist=False)
        if not check_health(base_url):
            log(f"warning: Bunnify health check failed for {base_url}")
        return base_url

    preferences = load_preferences(environ=environ, env_path=env_path)
    if preferences is None and env_path is None:
        legacy_base_url = read_base_url_from_env_file(legacy_env_file_path())
        if legacy_base_url:
            preferences = ServerPreferences(
                mode="remote",
                base_url=resolve_base_url(
                    cli_value=legacy_base_url,
                    persist=False,
                ),
                local_port=None,
            )
    if preferences is None:
        if interactive:
            return run_setup(
                prompt_fn=ask,
                environ=environ,
                env_path=env_path,
                print_fn=log,
            )
        return DEFAULT_BASE_URL

    if preferences.mode == "remote":
        if not preferences.base_url:
            raise ClientError("Remote mode requires base_url in config.toml")
        base_url = _wait_for_healthy_remote(
            preferences.base_url,
            prompt_fn=ask,
            interactive=interactive,
            print_fn=log,
        )
        if interactive:
            health = fetch_health(base_url)
            if health.ok and not offer_remote_build_mismatch(
                ask,
                base_url=base_url,
                health=health,
                print_fn=log,
                theme=Theme(enabled=stdout_color_enabled()),
            ):
                raise ClientError("Remote server version mismatch")
        return base_url

    bookmarks = ensure_user_bookmarks(
        environ=environ,
        prompt_fn=ask,
        allow_prompt=interactive,
        print_fn=log,
    )
    preferred_port = preferences.local_port
    pid_dir = run_dir(environ=environ)
    while True:
        try:
            base_url, actual_port = ensure_local_server(
                port=preferred_port,
                pid_dir=pid_dir,
                bookmarks=bookmarks,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            if not interactive or not _retry_requested(
                ask, f"Local server failed: {exc}\nRetry? [Y/n]: "
            ):
                raise ClientError(str(exc)) from exc
            preferred_port = None
            continue
        if not check_health(base_url):
            message = f"Local server health check failed for {base_url}"
            if not interactive or not _retry_requested(
                ask, f"{message}\nRetry? [Y/n]: "
            ):
                raise ClientError(message)
            continue
        if interactive:
            try:
                base_url, actual_port = _restart_local_server_if_build_mismatch(
                    base_url=base_url,
                    bookmarks=bookmarks,
                    pid_dir=pid_dir,
                    port=actual_port,
                    print_fn=log,
                    prompt_fn=ask,
                )
            except (OSError, RuntimeError, ValueError) as exc:
                if not interactive or not _retry_requested(
                    ask, f"Local server failed: {exc}\nRetry? [Y/n]: "
                ):
                    raise ClientError(str(exc)) from exc
                preferred_port = None
                continue
        if actual_port != preferences.local_port or base_url != preferences.base_url:
            path = env_path if env_path is not None else env_file_path(environ=environ)
            save_preferences(
                ServerPreferences(
                    mode="local",
                    base_url=base_url,
                    local_port=actual_port,
                ),
                env_path=path,
                environ=environ,
            )
        return base_url


def format_browser_setup_text(base_url: str) -> str:
    """Return Chrome/Edge OpenSearch instructions for ``base_url``."""
    normalized = base_url.rstrip("/")
    search_url = f"{normalized}/search/?q=%s"
    return "\n".join(
        [
            "Configure Chrome or Edge for address-bar shortcuts",
            "(use this exact URL — it must match the server you just set up):",
            "",
            "1. Open search-engine settings:",
            "     Chrome → chrome://settings/searchEngines",
            "     Edge   → edge://settings/searchEngines",
            "2. Add (or edit) a site search entry:",
            "     Search engine name: Bunnify",
            "     Shortcut / keyword: b",
            f"     URL: {search_url}",
            "3. Save, then in the address bar type: b gh",
            "",
            f"Saved server base URL: {normalized}",
            "Guide: https://github.com/the-hcma/bunnify/blob/main/CHROME_SETUP.md",
        ]
    )


def open_url(
    url: str,
    *,
    opener: Callable[[str], bool] | None = None,
    browser: BrowserSpec | None = None,
    env_path: Path | None = None,
) -> None:
    """Open ``url`` in the platform default browser.

    When ``browser`` is given (or ``default_browser`` in ``config.toml`` fills
    one in), open it in that browser/profile instead and raise
    :class:`BrowserLaunchError` (opening nothing) if it is unavailable.
    """
    browser = apply_default_browser(browser, env_path=env_path)
    if browser is not None:
        launch(plan_launch(url, browser, profile_cache=profile_cache_path()))
        return
    open_fn = opener or webbrowser.open
    opened = open_fn(url)
    if opened is False:
        raise ClientError(f"Failed to open browser for {url}")


def pick_key_with_fzf(
    keys: list[str],
    *,
    query: str = "",
    fzf_bin: str | None = None,
) -> str | None:
    """Fuzzy-pick a shortcut key via fzf. Returns ``None`` if cancelled."""
    binary = fzf_bin or shutil.which("fzf")
    if not binary:
        raise ClientError(
            "fzf not found on PATH. Install fzf or pass an exact shortcut."
        )
    command = [
        binary,
        "--prompt=bunnify> ",
        "--height=40%",
        "--layout=reverse",
        "--exit-0",
    ]
    if query:
        command.extend(["--query", query, "--select-1"])
    try:
        completed = subprocess.run(
            command,
            input="\n".join(keys) + ("\n" if keys else ""),
            capture_output=True,
            text=True,
            check=False,
            timeout=300,
        )
    except subprocess.TimeoutExpired as exc:
        raise ClientError("fzf timed out") from exc
    if completed.returncode != 0:
        return None
    selected = completed.stdout.strip()
    return selected or None


def run_doctor(
    *,
    env_path: Path | None = None,
    print_fn: Callable[[str], None] | None = None,
    prompt_fn: Callable[[str], str] | None = None,
    theme: Theme | None = None,
) -> int:
    """Comprehensive diagnostics: the server, plus Spotty Bunny when present.

    On macOS, runs Spotty Bunny's own doctor (privacy-grant diagnosis with the
    exact System Settings fix) when it is installed or running. Returns 0 when
    nothing is wrong, 1 otherwise.
    """
    log = print_fn or click.echo
    colors = theme if theme is not None else Theme(enabled=False)
    log(colors.header(_command_banner("doctor")))
    log("")
    log(colors.header("Server"))
    code = run_status(env_path=env_path, print_fn=log, theme=colors)
    log("")
    log(colors.header("GitHub"))
    overlay_present = False
    if sys.platform == "darwin":
        from app.spotty_bunny_agent import is_agent_installed
        from app.spotty_bunny_launch import spotty_bunny_is_running

        agent_installed = is_agent_installed()
        overlay_present = agent_installed or spotty_bunny_is_running()
    else:
        agent_installed = False
    github_lines, github_failed = github_doctor_report(
        overlay_credentials=agent_installed
    )
    for line in github_lines:
        log(colors.warn(line) if line.startswith("problem:") else line)
    if github_failed:
        code = max(code, 1)
    log("")
    log(colors.header("Spotty Bunny"))
    if sys.platform != "darwin":
        log("Privacy-grant diagnostics are only available on macOS.")
        return code
    from app.doctor_checks import run_links_checks
    from app.spotty_bunny_agent import doctor_agent

    if not overlay_present:
        log("Not installed. Install with: bunnify spotty-bunny install")
    else:
        code = max(
            code,
            doctor_agent(
                print_err=lambda message: log(colors.warn(message)),
                print_fn=lambda line: log(
                    colors.warn(line) if line.startswith("problem:") else line
                ),
                prompt_fn=prompt_fn,
            ),
        )
    log("")
    log(colors.header("Bunnify Links"))
    return max(code, run_links_checks(print_fn=log, theme=colors))


def run_setup(
    *,
    prompt_fn: Callable[[str], str] | None = None,
    environ: dict[str, str] | None = None,
    env_path: Path | None = None,
    print_fn: Callable[[str], None] | None = None,
    skip_keep_confirmation: bool = False,
    theme: Theme | None = None,
) -> str:
    """Interactively configure a verified local or remote Bunnify server.

    When *skip_keep_confirmation* is True (upgrade/onboard after the operator
    already declined Keep), skip the keep prompt and reconfigure with the
    previous mode as the bracket default.
    """
    ask = prompt_fn or input
    log = print_fn or click.echo
    colors = theme if theme is not None else Theme(enabled=False)
    path = env_path if env_path is not None else env_file_path(environ=environ)

    log(colors.header(_command_banner("setup")))
    log(colors.dim(f"running from {running_command_path()}"))
    log(colors.dim("Press Enter to accept the value in [brackets]."))

    try:
        existing = load_preferences(environ=environ, env_path=path)
    except ConfigParseError as exc:
        log(colors.warn(f"{path} could not be loaded: {exc}"))
        if not _retry_requested(
            ask,
            "Recreate config.toml from a fresh, documented example? [Y/n]: ",
        ):
            raise ClientError(
                f"Setup aborted; fix or remove {path}, then retry."
            ) from exc
        if path.is_file():
            backup = _backup_unreadable_config(path)
            log(f"Backed up the unreadable file to {backup}.")
        else:
            # The error came from a broken legacy config.env instead (path
            # itself was never written). Quarantine it too, otherwise the
            # next write to config.toml re-runs the same failing migration.
            legacy_path = legacy_config_env_file_path(environ=environ)
            if legacy_path.is_file():
                legacy_backup = _backup_unreadable_config(legacy_path)
                log(f"Backed up the unreadable legacy file to {legacy_backup}.")
        existing = None

    seeded_example = False
    if existing is None and not path.is_file():
        seeded_example = _offer_and_seed_example_config(path, ask=ask, print_fn=log)
        if seeded_example:
            try:
                existing = load_preferences(environ=environ, env_path=path)
            except ConfigParseError:
                existing = None

    if not seeded_example and existing is not None and existing.base_url:
        log("")
        log(colors.header("Current configuration"))
        for line in format_server_preferences_summary(existing):
            log(line)
        if not skip_keep_confirmation and _retry_requested(
            ask,
            colors.brand("Keep this configuration?") + colors.dim(" [Y/n]") + ": ",
        ):
            return _complete_setup_keeping_preferences(
                existing,
                ask=ask,
                environ=environ,
                env_path=path,
                print_fn=log,
                theme=colors,
            )
        log(colors.dim("Reconfigure from here…"))

    default_mode = existing.mode if existing is not None else "local"
    while True:
        try:
            answer = ask(
                colors.brand("Server mode")
                + colors.dim(f" [{default_mode}]")
                + colors.dim(" (Enter accepts)")
                + ": "
            )
        except EOFError as exc:
            raise ClientError("Setup aborted") from exc
        mode = answer.strip().lower() or default_mode
        if mode in {"l", "local"}:
            mode = "local"
            break
        if mode in {"r", "remote"}:
            mode = "remote"
            break
        log(colors.warn("Please enter 'local' or 'remote'."))

    if mode == "local":
        bookmarks = ensure_user_bookmarks(
            environ=environ,
            prompt_fn=ask,
            allow_prompt=True,
            print_fn=log,
        )
        pid_dir = run_dir(environ=environ)
        preferred_port = _prompt_local_port(
            ask,
            existing_port=(
                existing.local_port
                if existing is not None and existing.mode == "local"
                else None
            ),
            pid_dir=pid_dir,
            print_fn=log,
            theme=colors,
        )
        while True:
            try:
                base_url, actual_port = _ensure_local_server_for_setup(
                    port=preferred_port,
                    pid_dir=pid_dir,
                    bookmarks=bookmarks,
                    print_fn=log,
                    prompt_fn=ask,
                    theme=colors,
                )
            except (OSError, RuntimeError, ValueError) as exc:
                if _retry_requested(
                    ask,
                    colors.warn(f"Local server failed: {exc}\n") + "Retry? [Y/n]: ",
                ):
                    preferred_port = None
                    continue
                raise ClientError("Setup aborted; settings were not changed") from exc
            health = fetch_health(base_url)
            if health.ok:
                preferences = ServerPreferences(
                    mode="local",
                    base_url=base_url,
                    local_port=actual_port,
                )
                save_preferences(preferences, env_path=path, environ=environ)
                build_label = format_build_label(health)
                if build_label == "unknown build":
                    local_version, local_commit = get_build_info()
                    log(
                        colors.ok(
                            "✓ Local Bunnify is healthy (unknown build; "
                            f"this CLI is {local_version} ({local_commit}))"
                        )
                    )
                else:
                    log(colors.ok(f"✓ Local Bunnify is healthy ({build_label})"))
                log(colors.ok(f"✓ Configured local Bunnify server at {base_url}"))
                log("")
                log(colors.header("Browser"))
                for line in format_browser_setup_text(base_url).splitlines():
                    log(line)
                _ensure_spotty_after_setup(
                    print_fn=log,
                    prompt_fn=ask,
                    theme=colors,
                )
                return base_url
            if not _retry_requested(
                ask,
                colors.warn(f"Health check failed for {base_url}.\n")
                + "Retry? [Y/n]: ",
            ):
                raise ClientError("Setup aborted; settings were not changed")

    suggestion = (
        existing.base_url
        if existing is not None and existing.mode == "remote" and existing.base_url
        else DEFAULT_BASE_URL
    )
    while True:
        try:
            answer = ask(
                colors.brand("Remote Bunnify URL")
                + colors.dim(f" [{suggestion}]")
                + colors.dim(" (Enter accepts)")
                + ": "
            )
        except EOFError as exc:
            raise ClientError("Setup aborted; settings were not changed") from exc
        base_url = resolve_base_url(
            cli_value=answer.strip() or suggestion,
            persist=False,
        )
        reachable = check_health(base_url)
        if not reachable:
            log(colors.warn(f"Health check failed for {base_url}."))
            if not _confirm_explicit_yes(
                ask,
                colors.warn(
                    "The remote server is not reachable. Continue with this URL "
                    "anyway? [y/N]: "
                ),
            ):
                if not _retry_requested(
                    ask,
                    colors.warn(f"Health check failed for {base_url}.\n")
                    + "Try another URL? [Y/n]: ",
                ):
                    raise ClientError("Setup aborted; settings were not changed")
                continue
        preferences = ServerPreferences(
            mode="remote",
            base_url=base_url,
            local_port=None,
        )
        if reachable:
            health = fetch_health(base_url)
            log(colors.ok(f"✓ Health check passed for {base_url}"))
            if not offer_remote_build_mismatch(
                ask,
                base_url=base_url,
                health=health,
                print_fn=log,
                theme=colors,
            ):
                raise ClientError("Setup aborted; settings were not changed")
        save_preferences(preferences, env_path=path, environ=environ)
        if existing is not None and existing.mode == "local":
            _stop_local_server_on_switch_to_remote(
                environ=environ,
                fallback_port=existing.local_port,
                print_fn=log,
                theme=colors,
            )
        if reachable:
            log(colors.ok(f"✓ Configured remote Bunnify server at {base_url}"))
        else:
            log(
                colors.warn(
                    f"⚠ Configured remote Bunnify server at {base_url} "
                    "(unreachable; continuing by confirmation)"
                )
            )
        log("")
        log(colors.header("Browser"))
        for line in format_browser_setup_text(base_url).splitlines():
            log(line)
        _ensure_spotty_after_setup(
            print_fn=log,
            prompt_fn=ask,
            theme=colors,
        )
        return base_url


def run_stop(
    *,
    environ: dict[str, str] | None = None,
    env_path: Path | None = None,
    print_fn: Callable[[str], None] | None = None,
    theme: Theme | None = None,
) -> None:
    """Stop the managed local server recorded for this CLI install."""
    log = print_fn or click.echo
    colors = theme if theme is not None else Theme(enabled=False)
    path = env_path if env_path is not None else env_file_path(environ=environ)
    preferences = load_preferences(environ=environ, env_path=path)
    if preferences is not None and preferences.mode == "remote":
        raise ClientError(
            "Configured mode is remote; `bunnify stop` only stops a local "
            "managed server. Re-run `bunnify setup` and choose local, or stop "
            "the remote host yourself."
        )
    pid_dir = run_dir(environ=environ)
    port = _managed_local_port(pid_dir)
    if port is None and preferences is not None:
        port = preferences.local_port
    if sys.platform == "darwin":
        from app.server_agent import (
            bootout_loaded_agent,
            is_agent_installed,
            launchd_pid_dir,
        )

        if is_agent_installed():
            bootout_loaded_agent()
            agent_pid_dir = launchd_pid_dir(environ=environ)
            if port is None:
                port = _managed_local_port(agent_pid_dir)
            log(colors.header("Stopping local Bunnify LaunchAgent"))
            if port is not None:
                base_url = f"http://127.0.0.1:{port}"
                log(f"URL: {base_url}")
                health = fetch_health(base_url)
                if health.ok:
                    log(f"Running build: {format_build_label(health)}")
            try:
                stop_local_server(agent_pid_dir, port=port)
            except (OSError, RuntimeError, ValueError) as exc:
                raise ClientError(
                    f"Failed to stop the LaunchAgent-managed server: {exc}"
                ) from exc
            if port is not None:
                log(colors.ok(f"Stopped local Bunnify at http://127.0.0.1:{port}"))
            else:
                log(colors.ok("Stopped local Bunnify LaunchAgent"))
            return
    if port is None:
        raise ClientError(
            "No local Bunnify server is recorded. Start one with `bunnify setup`."
        )
    base_url = f"http://127.0.0.1:{port}"
    log(colors.header("Stopping local Bunnify"))
    log(f"URL: {base_url}")
    log(f"Runtime directory: {pid_dir}")
    health = fetch_health(base_url)
    if health.ok:
        log(f"Running build: {format_build_label(health)}")
    else:
        log(
            colors.dim(
                "Server did not respond to /health; stopping the managed "
                "process anyway."
            )
        )
    stop_local_server(pid_dir, port=port)
    log(colors.ok(f"Stopped local Bunnify at {base_url}"))


def _log_default_browser_status(
    *,
    print_fn: Callable[[str], None],
    theme: Theme | None = None,
    env_path: Path | None = None,
) -> None:
    """Say who handles web links when the Bunnify Links app is installed (macOS)."""
    if sys.platform != "darwin":
        return
    from app.default_browser_guard import check_enabled, read_handlers, status_lines
    from app.url_handler_app import app_environment, handler_status

    handler = handler_status(check_bunnify=False)
    if not handler.installed:
        return
    colors = theme if theme is not None else Theme(enabled=False)
    handlers = read_handlers()
    # The running guard reads the Links app's configuration, so report that one.
    # Only when the app recorded no overrides does ``--env-file`` apply.
    environ = app_environment(handler.route_env)
    current, watching = status_lines(
        handlers,
        enabled=check_enabled(
            env_path=env_path if environ is None else None, environ=environ
        ),
    )
    print_fn(colors.ok(current) if handlers.ok else colors.warn(current))
    print_fn(watching)


def run_status(
    *,
    environ: dict[str, str] | None = None,
    env_path: Path | None = None,
    print_fn: Callable[[str], None] | None = None,
    theme: Theme | None = None,
) -> int:
    """Report configured mode, target URL, and reachability in one shot.

    Returns 0 when the configured target is reachable and healthy, 1
    otherwise (including when Bunnify has never been configured).
    """
    log = print_fn or click.echo
    colors = theme if theme is not None else Theme(enabled=False)
    path = env_path if env_path is not None else env_file_path(environ=environ)
    preferences = load_preferences(environ=environ, env_path=path)
    if preferences is None:
        log("mode: unconfigured")
        log("url: none")
        log(colors.dim("Run `bunnify setup` to configure a local or remote server."))
        return 1

    if preferences.mode == "remote":
        log("mode: remote")
        base_url = preferences.base_url or "none"
        log(f"url: {base_url}")
        if not preferences.base_url:
            log(colors.warn("Remote mode is configured without a base_url."))
            return 1
        health = fetch_health(base_url)
        log(f"healthy: {'yes' if health.ok else 'no'}")
        if health.ok:
            log(f"build: {format_build_label(health)}")
            log(colors.ok(f"Remote Bunnify is reachable at {base_url}"))
            return 0
        log(colors.warn(f"Remote Bunnify at {base_url} is not reachable."))
        return 1

    log("mode: local")
    pid_dir = run_dir(environ=environ)
    port = _managed_local_port(pid_dir) or preferences.local_port
    if sys.platform == "darwin":
        from app.server_agent import is_agent_installed, launchd_pid_dir
        from app.server_agent import status_agent as _status_agent

        agent_pid_dir = launchd_pid_dir(environ=environ)
        if is_agent_installed():
            return _status_agent(
                print_fn=log,
                print_err=lambda message: log(colors.warn(message)),
            )
        if port is None:
            port = _managed_local_port(agent_pid_dir)
    if port is None:
        log("url: none")
        log(
            colors.dim(
                "No local Bunnify server is recorded. Start one with `bunnify setup`."
            )
        )
        return 1
    base_url = f"http://127.0.0.1:{port}"
    log(f"url: {base_url}")
    health = fetch_health(base_url)
    log(f"healthy: {'yes' if health.ok else 'no'}")
    if health.ok:
        log(f"build: {format_build_label(health)}")
        log(colors.ok(f"Local Bunnify is reachable at {base_url}"))
        return 0
    log(colors.warn(f"Local Bunnify at {base_url} is not reachable."))
    return 1


def run_upgrade(
    *,
    print_fn: Callable[[str], None] | None = None,
    pipx_bin: str | None = None,
    prompt_fn: Callable[[str], str] | None = None,
    refresh_launch_agents: bool | Literal["server"] = True,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    theme: Theme | None = None,
    env_path: Path | None = None,
) -> None:
    """Upgrade the pipx install and report from/to versions with commits.

    *env_path* is the config file to read and to reconfigure (the CLI's
    ``--env-file``); ``None`` means the default location. The LaunchAgents
    always use the default file, so refreshing them is unchanged.

    When *refresh_launch_agents* is True (CLI default), rewrite and bounce both
    macOS LaunchAgents (or, on Windows, just the Spotty Bunny Scheduled Task --
    there is no Windows server-as-a-service equivalent yet) after a successful
    pipx upgrade. Pass ``\"server\"`` from the Spotty Bunny overlay so only the
    server agent is bounced (the overlay refreshes its own plist/Scheduled
    Task and quits for relaunch); on Windows that value is a no-op here since
    there's no separate server agent to bounce.
    """
    log = print_fn or click.echo
    colors = theme if theme is not None else Theme(enabled=False)
    ask = prompt_fn or input
    package, commit = get_build_info()
    from_label = f"{package} ({commit})"
    command_path = running_command_path()
    log(colors.header(_command_banner("upgrade")))
    log(f"From: {from_label}")
    log(f"      {command_path}")
    reconfigure_after_upgrade = False
    preferences = load_preferences(env_path=env_path)
    if preferences is not None and preferences.base_url:
        log("")
        log(colors.header("Current configuration"))
        for line in format_server_preferences_summary(preferences):
            log(line)
        interactive = sys.stdin.isatty() and sys.stdout.isatty()
        if interactive or prompt_fn is not None:
            if not _retry_requested(
                ask,
                colors.brand("Keep this configuration?") + colors.dim(" [Y/n]") + ": ",
            ):
                reconfigure_after_upgrade = True
                log(colors.dim("Will open setup after the package upgrade…"))
    if is_source_checkout():
        log(
            "This process is a git checkout, not the pipx app. "
            f"`bunnify upgrade` updates {pipx_bunnify_display()} and will not "
            "change this checkout's pyproject version or commit."
        )

    pipx = pipx_bin or shutil.which("pipx")
    if pipx is None:
        raise ClientError(
            "pipx not found on PATH. Install pipx, then run: bunnify upgrade"
        )
    vcs_install = _pipx_vcs_install_spec()
    pypi_version = None if vcs_install is not None else _pypi_latest_version()
    pipx_app = _pipx_bunnify_path()
    before_pipx = _read_executable_build(pipx_app) if pipx_app is not None else None
    had_macos_extra = macos_extra_installed()
    if before_pipx is not None and pipx_app is not None:
        log(f"pipx app now: {before_pipx}")
        log(f"              {pipx_app}")
    if vcs_install is not None:
        log(
            f"To:   re-install from {vcs_install} "
            "(git install: PyPI is not consulted; commit shown after upgrade)"
        )
    elif pypi_version is not None:
        log(f"To:   {pypi_version} (PyPI latest; commit confirmed after upgrade)")
        lag_notice = _pypi_cache_lag_notice(
            pypi_version, _github_latest_release_version()
        )
        if lag_notice is not None:
            log(colors.warn(lag_notice))
    else:
        log("To:   (querying PyPI failed; will show the pipx app after upgrade)")

    runner = run_fn or subprocess.run
    try:
        completed = runner(
            [pipx, "upgrade", "bunnify"],
            check=False,
            text=True,
            timeout=120,
        )
    except subprocess.TimeoutExpired as exc:
        raise ClientError("Timed out running `pipx upgrade bunnify`") from exc
    if completed.returncode != 0:
        raise ClientError("pipx upgrade bunnify failed")

    if had_macos_extra and not macos_extra_installed():
        log(
            colors.dim(
                "Restoring macOS optional dependencies (PyObjC) after pipx upgrade…"
            )
        )
        if not install_macos_extra(pipx, run_fn=runner):
            log(
                colors.warn(
                    "Could not restore bunnify[macos] after upgrade. "
                    "Run: pipx install --force 'bunnify[macos]'"
                )
            )

    pipx_app = _pipx_bunnify_path() or pipx_app
    after_pipx = _read_executable_build(pipx_app) if pipx_app is not None else None
    if after_pipx is not None and pipx_app is not None:
        log(f"To:   {after_pipx}")
        log(f"      {pipx_app}")
    else:
        log(
            f"pipx upgrade finished, but could not read {pipx_bunnify_display()} "
            "--version. Run that binary directly to confirm."
        )
    if from_label != after_pipx and is_source_checkout():
        log(
            "This process is still the checkout. Use the pipx path above "
            "(after `pipx ensurepath`) for the upgraded app."
        )
    refresh_result: str = "in-process"
    if refresh_launch_agents and sys.platform in ("darwin", "win32"):
        refresh_result = _refresh_agents_after_upgrade(
            pipx_app=pipx_app,
            include_spotty=refresh_launch_agents is True,
            runner=runner,
            print_fn=log,
            theme=colors,
            env_path=env_path,
        )
    agents_refreshed = refresh_result != "failed"
    if refresh_result == "failed":
        # The coherence check can restart agents with this process's
        # half-replaced modules; leave that to the next `bunnify upgrade`.
        log(colors.dim("Skipping the post-upgrade coherence check."))
    elif refresh_result != "delegated":
        # A delegated refresh already ran the check in the upgraded process.
        _report_post_upgrade_coherence(
            print_fn=log,
            theme=colors,
            refresh_launch_agents=refresh_launch_agents,
            upgraded_build=after_pipx,
            env_path=env_path,
        )
    if not agents_refreshed:
        # Setup can install or restart agents with this process's half-replaced
        # modules, so stop here; the next `bunnify upgrade` finishes the job.
        raise ClientError(
            "The package was upgraded, but the agent refresh failed. "
            "Run: bunnify upgrade"
        )
    if reconfigure_after_upgrade:
        log(colors.dim("Opening setup to reconfigure…"))
        try:
            if refresh_result == "delegated" and pipx_app is not None:
                # Setup imports the agent modules too: run it in the upgraded
                # install, with the terminal, not with half-replaced modules.
                _run_setup_in_upgraded_binary(
                    pipx_app=pipx_app, env_path=env_path, runner=runner
                )
            else:
                run_setup(
                    prompt_fn=ask,
                    env_path=env_path,
                    print_fn=log,
                    skip_keep_confirmation=True,
                    theme=colors,
                )
        except ClientError as exc:
            # Package upgrade already succeeded; do not fail the CLI on setup abort.
            log(colors.warn(f"Setup after upgrade did not finish: {exc}"))
            log(colors.dim("Run `bunnify setup` when ready to reconfigure."))


def _spotty_bunny_agent_installed() -> bool:
    """True when the current platform's Spotty Bunny agent is registered."""
    if sys.platform == "win32":
        from app.spotty_bunny_agent_win32 import is_agent_installed
    else:
        from app.spotty_bunny_agent import is_agent_installed

    return is_agent_installed()


def _install_spotty_bunny_agent(
    *, print_fn: Callable[[str], None], prompt_fn: Callable[[str], str]
) -> int:
    """Install the Spotty Bunny overlay for the current platform."""
    if sys.platform == "win32":
        from app.spotty_bunny_agent_win32 import install_agent

        return install_agent(print_err=print_fn)
    from app.spotty_bunny_agent import install_agent

    return install_agent(print_err=print_fn, prompt_fn=prompt_fn)


def _ensure_spotty_after_setup(
    *,
    print_fn: Callable[[str], None],
    prompt_fn: Callable[[str], str],
    theme: Theme,
) -> None:
    """Offer to install, or restart to match this CLI, Spotty Bunny.

    Runs after both local and remote setup on macOS and Windows -- the
    overlay isn't tied to which Bunnify server mode is configured. Once
    installed, the older restart-to-match-CLI alignment below only has a
    real implementation on macOS (:func:`ensure_local_spotty_aligned` is
    darwin-only, LaunchAgent-specific bounce logic); Windows gets the
    install offer but not yet the auto-realign-on-setup follow-up.
    """
    if sys.platform not in ("darwin", "win32"):
        return
    from app.spotty_bunny_launch import spotty_bunny_is_running

    if not _spotty_bunny_agent_installed() and not spotty_bunny_is_running():
        if _retry_requested(prompt_fn, "Install Spotty Bunny now? [Y/n]: "):
            code = _install_spotty_bunny_agent(print_fn=print_fn, prompt_fn=prompt_fn)
            if code == 0:
                print_fn(theme.ok("✓ Spotty Bunny installed"))
            else:
                print_fn(
                    theme.warn(
                        "Spotty Bunny install failed; run: bunnify spotty-bunny install"
                    )
                )
        else:
            print_fn(
                theme.dim("Skipped. Install later with: bunnify spotty-bunny install")
            )
        return

    if sys.platform != "darwin":
        return

    def offer_restart(recorded: str | None, current: str) -> bool:
        running = recorded or "unknown"
        print_fn(
            theme.warn(
                f"Spotty Bunny is running commit {running}; this CLI is {current}."
            )
        )
        return _confirm_explicit_yes(
            prompt_fn,
            "Restart Spotty Bunny with this CLI? [y/N]: ",
        )

    print_fn(theme.dim("Ensuring Spotty Bunny matches this install…"))
    ensure_local_spotty_aligned(
        print_fn=print_fn,
        restart=offer_restart,
    )
    running, spotty_commit = running_spotty_commit()
    _local_version, local_commit = get_build_info()
    if running and spotty_commit is not None and spotty_commit != local_commit:
        print_fn(
            theme.warn(
                "Spotty Bunny is still running an older build. "
                "Run: bunnify spotty-bunny upgrade"
            )
        )
    elif running:
        print_fn(theme.ok("✓ Spotty Bunny is running"))
    else:
        print_fn(
            theme.warn(
                "Spotty Bunny is not running. Install with: "
                "bunnify spotty-bunny install"
            )
        )


def _local_server_origin(base_url: str) -> ServerOrigin | None:
    """Where the macOS LaunchAgent runs the server at *base_url* from, if it does."""
    if sys.platform != "darwin":
        return None
    from app.server_agent import server_origin_for_url

    return server_origin_for_url(base_url)


def _report_post_upgrade_coherence(
    *,
    print_fn: Callable[[str], None],
    theme: Theme,
    refresh_launch_agents: bool | Literal["server"],
    upgraded_build: str | None = None,
    env_path: Path | None = None,
) -> None:
    """Verify local server and Spotty match the upgraded pipx build.

    *env_path* is the config the upgrade was started with; the LaunchAgents'
    own settings still come from the default file.
    """
    from app.coherence import (
        builds_match_values,
        classify_server_skew_values,
        parse_build_label,
    )

    parsed = parse_build_label(upgraded_build) if upgraded_build else None
    if parsed is None:
        print_fn(
            theme.dim(
                "Could not read the upgraded pipx build; skipping version "
                f"coherence checks. Run {pipx_bunnify_display()} --version to "
                "confirm."
            )
        )
        return
    local_version, local_commit = parsed
    local_label = f"{local_version} ({local_commit})"
    preferences = load_preferences(env_path=env_path)
    if preferences is not None and preferences.mode == "remote":
        if not preferences.base_url:
            return
        health = fetch_health(preferences.base_url)
        if health.ok and not builds_match_values(
            health,
            local_commit=local_commit,
            local_version=local_version,
        ):
            print_fn(
                theme.warn(
                    f"Remote server is {format_build_label(health)}; "
                    f"this install is {local_label}."
                )
            )
            skew = classify_server_skew_values(
                health,
                local_commit=local_commit,
                local_commit_timestamp="",
                local_version=local_version,
            )
            if skew == "server_behind":
                print_fn(
                    theme.dim(
                        "Upgrade or redeploy the remote host to match, or continue "
                        "with client/server version skew."
                    )
                )
            elif skew == "server_ahead":
                print_fn(
                    theme.dim(
                        "The remote server is newer than this install; no upgrade "
                        "is available here."
                    )
                )
        return

    if preferences is not None and preferences.base_url:
        base_url = preferences.base_url
    else:
        base_url = resolve_base_url(persist=False, allow_prompt=False)
    report = assess_local_coherence(base_url=base_url)
    server = report.server
    if (
        server is not None
        and server.ok
        and not builds_match_values(
            server,
            local_commit=local_commit,
            local_version=local_version,
        )
    ):
        print_fn(
            theme.warn(
                f"Local server is {format_build_label(server)}; "
                f"this CLI is {local_label}."
            )
        )
        origin = _local_server_origin(base_url)
        if origin is not None:
            print_fn(theme.dim(f"The server runs from: {origin.describe()}"))
        # The upgraded build's commit time isn't known here, so ordering is
        # version-level only: never suggest an upgrade unless server is older.
        if (
            classify_server_skew_values(
                server,
                local_commit=local_commit,
                local_commit_timestamp="",
                local_version=local_version,
            )
            == "server_behind"
        ):
            from app.server_agent import server_upgrade_hint

            print_fn(theme.dim(server_upgrade_hint(origin)))
    if sys.platform != "darwin":
        return
    if refresh_launch_agents is not True:
        return
    spotty_commit = report.spotty_commit
    if report.spotty_running and spotty_commit != local_commit:
        print_fn(theme.dim("Restarting Spotty Bunny to match the upgraded CLI…"))
        if not ensure_local_spotty_aligned(
            cli_commit=local_commit,
            force_restart=True,
            print_fn=print_fn,
        ):
            print_fn(
                theme.warn(
                    "Spotty Bunny did not restart. Run: bunnify spotty-bunny upgrade"
                )
            )
            return
        running, aligned_commit = running_spotty_commit()
        if running and aligned_commit == local_commit:
            print_fn(theme.ok("✓ Spotty Bunny restarted on the upgraded build"))
        else:
            print_fn(
                theme.warn(
                    "Spotty Bunny did not restart. Run: bunnify spotty-bunny upgrade"
                )
            )


def _command_banner(action: str) -> str:
    """Return ``Bunnify version X.Y.Z (commit) - action`` for CLI headers."""
    return f"Bunnify version {build_version()} - {action}"


def _complete_setup_keeping_preferences(
    existing: ServerPreferences,
    *,
    ask: Callable[[str], str],
    environ: dict[str, str] | None,
    env_path: Path,
    print_fn: Callable[[str], None],
    theme: Theme,
) -> str:
    """Finish setup by retaining *existing* preferences after confirmation."""
    log = print_fn
    colors = theme
    if existing.mode == "local":
        bookmarks = ensure_user_bookmarks(
            environ=environ,
            prompt_fn=ask,
            allow_prompt=True,
            print_fn=log,
        )
        pid_dir = run_dir(environ=environ)
        preferred_port = existing.local_port
        if preferred_port is not None and not (
            MIN_LOCAL_PORT <= preferred_port <= 65535
        ):
            log(
                colors.warn(
                    f"Saved local port {preferred_port} is outside "
                    f"{MIN_LOCAL_PORT}-65535; prompting for a new port."
                )
            )
            preferred_port = _prompt_local_port(
                ask,
                existing_port=None,
                pid_dir=pid_dir,
                print_fn=log,
                theme=colors,
            )
        while True:
            try:
                base_url, actual_port = _ensure_local_server_for_setup(
                    port=preferred_port,
                    pid_dir=pid_dir,
                    bookmarks=bookmarks,
                    print_fn=log,
                    prompt_fn=ask,
                    theme=colors,
                )
            except (OSError, RuntimeError, ValueError) as exc:
                if _retry_requested(
                    ask,
                    colors.warn(f"Local server failed: {exc}\n") + "Retry? [Y/n]: ",
                ):
                    preferred_port = None
                    continue
                raise ClientError("Setup aborted; settings were not changed") from exc
            health = fetch_health(base_url)
            if health.ok:
                preferences = ServerPreferences(
                    mode="local",
                    base_url=base_url,
                    local_port=actual_port,
                )
                save_preferences(preferences, env_path=env_path, environ=environ)
                log(colors.ok(f"✓ Kept local Bunnify server at {base_url}"))
                log("")
                log(colors.header("Browser"))
                for line in format_browser_setup_text(base_url).splitlines():
                    log(line)
                _ensure_spotty_after_setup(
                    print_fn=log,
                    prompt_fn=ask,
                    theme=colors,
                )
                return base_url
            if not _retry_requested(
                ask,
                colors.warn(f"Health check failed for {base_url}.\n")
                + "Retry? [Y/n]: ",
            ):
                raise ClientError("Setup aborted; settings were not changed")

    base_url = existing.base_url
    reachable = check_health(base_url)
    if not reachable:
        log(colors.warn(f"Health check failed for {base_url}."))
        if not _confirm_explicit_yes(
            ask,
            colors.warn(
                "The remote server is not reachable. Keep this URL anyway? [y/N]: "
            ),
        ):
            raise ClientError("Setup aborted; settings were not changed")
    else:
        health = fetch_health(base_url)
        log(colors.ok(f"✓ Health check passed for {base_url}"))
        if not offer_remote_build_mismatch(
            ask,
            base_url=base_url,
            health=health,
            print_fn=log,
            theme=colors,
        ):
            raise ClientError("Setup aborted; settings were not changed")
    save_preferences(existing, env_path=env_path, environ=environ)
    if reachable:
        log(colors.ok(f"✓ Kept remote Bunnify server at {base_url}"))
    else:
        log(
            colors.warn(
                f"⚠ Kept remote Bunnify server at {base_url} "
                "(unreachable; continuing by confirmation)"
            )
        )
    log("")
    log(colors.header("Browser"))
    for line in format_browser_setup_text(base_url).splitlines():
        log(line)
    _ensure_spotty_after_setup(
        print_fn=log,
        prompt_fn=ask,
        theme=colors,
    )
    return base_url


def _confirm_explicit_yes(prompt_fn: Callable[[str], str], message: str) -> bool:
    """Return True only for an explicit yes (empty input is no)."""
    try:
        answer = prompt_fn(message)
    except EOFError:
        return False
    return answer.strip().lower() in {"y", "yes"}


def _ensure_local_server_for_setup(
    *,
    port: int | None,
    pid_dir: Path,
    bookmarks: Path | None,
    print_fn: Callable[[str], None],
    prompt_fn: Callable[[str], str] | None = None,
    theme: Theme | None = None,
) -> tuple[str, int]:
    """Start a healthy local server; on macOS prefer the login LaunchAgent."""
    if sys.platform != "darwin":
        return ensure_local_server(port=port, pid_dir=pid_dir, bookmarks=bookmarks)

    from app.server_agent import (
        PROGRAM_AUTO,
        PROGRAM_ENV_VAR,
        install_agent,
        is_agent_installed,
        launchd_pid_dir,
        server_program_arguments,
    )

    if port is None or port == 0:
        chosen = _find_usable_local_port(MIN_LOCAL_PORT)
    else:
        chosen = port
    base_url = f"http://127.0.0.1:{chosen}"
    colors = theme if theme is not None else Theme(enabled=False)
    ask = prompt_fn or input
    health = fetch_health(base_url)
    program: list[str] | None = None
    if health.ok:
        if builds_match(health):
            if is_agent_installed():
                return base_url, chosen
        else:
            decided = _offer_restart_mismatched_server(
                ask,
                port=chosen,
                health=health,
                pid_dir=pid_dir,
                print_fn=print_fn,
                theme=colors,
            )
            if decided is None:
                raise RuntimeError(
                    f"Could not stop the mismatched server on port {chosen}"
                )
            chosen, restart = decided
            base_url = f"http://127.0.0.1:{chosen}"
            if not restart:
                return base_url, chosen
            # Confirmed: run this CLI's build, even when the agent is pinned
            # to another program (restarting that one keeps the mismatch).
            program = server_program_arguments(environ={PROGRAM_ENV_VAR: PROGRAM_AUTO})

    agent_pid_dir = launchd_pid_dir()
    messages: list[str] = []

    def capture(message: str) -> None:
        messages.append(message)
        print_fn(message)

    code = install_agent(
        bookmarks=bookmarks,
        pid_dir=agent_pid_dir,
        port=chosen,
        print_err=capture,
        program=program,
        timeout_s=60,
    )
    if code != 0:
        detail = messages[-1] if messages else "LaunchAgent install failed"
        raise RuntimeError(detail)
    return base_url, chosen


def _find_usable_local_port(start: int) -> int:
    """Return the next free port or healthy Bunnify at or above ``start``."""
    candidate = max(start, MIN_LOCAL_PORT)
    while candidate <= 65535:
        if port_is_free(candidate):
            return candidate
        if check_health(f"http://127.0.0.1:{candidate}"):
            return candidate
        candidate += 1
    raise ClientError(f"No free local port found between {MIN_LOCAL_PORT} and 65535")


def build_query_from_args(args: tuple[str, ...]) -> str:
    return " ".join(args).strip()


def matching_keys(keys: list[str], prefix: str) -> list[str]:
    """Return keys that start with ``prefix`` (case-insensitive)."""
    needle = prefix.lower()
    return [key for key in keys if key.lower().startswith(needle)]


def _managed_local_port(pid_dir: Path) -> int | None:
    """Return the port recorded for this CLI run dir, if any."""
    try:
        port = int((pid_dir / LOCAL_PORT_FILE_NAME).read_text(encoding="utf-8").strip())
    except OSError, ValueError:
        return None
    if not 1 <= port <= 65535:
        return None
    return port


def _stop_local_server_on_switch_to_remote(
    *,
    environ: dict[str, str] | None,
    fallback_port: int | None,
    print_fn: Callable[[str], None],
    theme: Theme,
) -> None:
    """Stop a still-running local server left behind by switching to remote.

    Without this, a previously configured local server (plain managed
    process or, on macOS, an installed LaunchAgent) keeps running and
    listening on its port after `config.toml` is repointed at a remote URL,
    leaving two servers active and only one of them reachable at the
    configured `base_url`. Never raises: the remote configuration has
    already been verified and must still be saved even if the old local
    server cannot be stopped; failures are reported with the exact
    `--pid-dir` command that can stop it, since `bunnify stop` itself
    refuses once `config.toml` records remote mode (which it already does by
    the time this runs).

    `fallback_port` (the port recorded in `config.toml` for the local server
    being switched away from) is used when the CLI run directory's port file
    is missing or stale, mirroring the fallback `run_stop` applies.
    """
    pid_dir = run_dir(environ=environ)
    port = _managed_local_port(pid_dir) or fallback_port
    agent_pid_dir: Path | None = None
    agent_installed = False
    if sys.platform == "darwin":
        from app.server_agent import is_agent_installed, launchd_pid_dir

        agent_installed = is_agent_installed()
        if agent_installed:
            agent_pid_dir = launchd_pid_dir(environ=environ)
            if port is None:
                port = _managed_local_port(agent_pid_dir) or fallback_port
    if port is None and not agent_installed:
        return
    stale_pid_dir = agent_pid_dir if agent_installed else pid_dir
    try:
        if agent_installed:
            from app.server_agent import bootout_loaded_agent

            bootout_loaded_agent()
            stop_local_server(agent_pid_dir, port=port)
            print_fn(theme.ok("✓ Stopped the local Bunnify LaunchAgent"))
        else:
            stop_local_server(pid_dir, port=port)
            print_fn(
                theme.ok(f"✓ Stopped the previous local Bunnify server (port {port})")
            )
    except (OSError, RuntimeError, ValueError) as exc:
        manual_command = (
            f"{sys.executable} -m app.server_cli --stop --pid-dir {stale_pid_dir}"
        )
        print_fn(
            theme.warn(
                f"⚠ Could not stop the previous local Bunnify server: {exc}. "
                f"`bunnify stop` will refuse now that mode is remote; stop it "
                f"manually with `{manual_command}`."
            )
        )


def _offer_restart_mismatched_server(
    prompt_fn: Callable[[str], str],
    *,
    port: int,
    health: HealthStatus,
    pid_dir: Path,
    print_fn: Callable[[str], None],
    theme: Theme,
) -> tuple[int, bool] | None:
    """Offer a restart when a busy port serves a different Bunnify build.

    Returns ``(port, restart)`` when the caller should reuse (*restart* False)
    or start this CLI's build on *port* (*restart* True). ``None`` means stop
    failed and the prompt loop should continue.
    """
    local_version, local_commit = get_build_info()
    local_label = f"{local_version} ({local_commit})"
    running_label = format_build_label(health)
    print_fn(theme.ok(f"✓ Port {port} is already serving Bunnify {running_label}"))
    if builds_match(health):
        return port, False
    if health.version is None or health.commit is None:
        print_fn(
            theme.warn(
                f"Could not determine the running build (this CLI is {local_label})."
            )
        )
        prompt = f"Stop it and start {local_label} on port {port}? [y/N]: "
    elif cli_is_newer_than(health):
        print_fn(theme.warn(f"That server is older than this CLI ({local_label})."))
        prompt = f"Stop {running_label} and start {local_label} on port {port}? [y/N]: "
    elif classify_server_skew(health) == "server_ahead":
        print_fn(theme.warn(f"That server is newer than this CLI ({local_label})."))
        prompt = (
            f"Replace {running_label} with the older {local_label} on port {port}? "
            "[y/N]: "
        )
    else:
        print_fn(theme.warn(f"Running build differs from this CLI ({local_label})."))
        prompt = f"Restart with this CLI ({local_label}) on port {port}? [y/N]: "
    managed = _managed_local_port(pid_dir)
    if managed != port:
        print_fn(
            theme.warn(
                "Not recorded in this CLI run directory; confirming will stop "
                "the Bunnify process listening on that port."
            )
        )
        if managed is not None:
            print_fn(
                theme.warn(
                    f"This CLI's managed server on port {managed} will also be stopped."
                )
            )
    if not _confirm_explicit_yes(prompt_fn, prompt):
        print_fn(theme.dim(f"Reusing the running server ({running_label})."))
        return port, False
    if sys.platform == "darwin":
        from app.server_agent import bootout_loaded_agent, is_agent_installed

        if is_agent_installed():
            bootout_loaded_agent()
    try:
        stop_local_server(
            pid_dir,
            port=port,
            replace_foreign_bunnify=True,
        )
    except RuntimeError as exc:
        print_fn(theme.warn(f"Could not stop the managed server: {exc}"))
        return None
    print_fn(theme.ok(f"✓ Stopped previous server; port {port} is free"))
    return port, True


def _parse_version_line(output: str) -> str | None:
    """Return ``0.5.0 (abc1234)`` from a ``bunnify --version`` first line."""
    first = output.splitlines()[0].strip() if output else ""
    if not first:
        return None
    prefix = "bunnify "
    if first.startswith(prefix):
        return first[len(prefix) :].strip() or None
    return first or None


def _pipx_bunnify_path() -> Path | None:
    """Return the pipx ``bunnify`` app path when it exists."""
    return pipx_bunnify_path()


def _pipx_vcs_install_spec() -> str | None:
    """Return the pip VCS spec the pipx app was installed from, if any."""
    return pipx_vcs_install_spec()


def _prompt_local_port(
    prompt_fn: Callable[[str], str],
    *,
    existing_port: int | None,
    pid_dir: Path,
    print_fn: Callable[[str], None] | None = None,
    theme: Theme | None = None,
) -> int:
    """Ask for a free non-privileged local server port."""
    log = print_fn or (lambda _message: None)
    colors = theme if theme is not None else Theme(enabled=False)
    default_port = existing_port if existing_port is not None else 8000
    if default_port != 0 and not MIN_LOCAL_PORT <= default_port <= 65535:
        default_port = 8000

    while True:
        try:
            answer = prompt_fn(
                colors.brand("Local server port")
                + colors.dim(f" [{default_port}]")
                + colors.dim(" (Enter accepts)")
                + ": "
            )
        except EOFError as exc:
            raise ClientError("Setup aborted") from exc
        stripped = answer.strip()
        port = default_port if not stripped else None
        if not stripped:
            pass
        else:
            try:
                port = int(stripped)
            except ValueError:
                log(colors.warn(f"Invalid port: {stripped!r}. Try again."))
                continue
        if port is None:
            raise RuntimeError("port prompt produced no value")
        if port == 0:
            log(colors.dim("Using an OS-assigned ephemeral port (0)."))
            return 0
        if not MIN_LOCAL_PORT <= port <= 65535:
            log(
                colors.warn(
                    f"Port must be {MIN_LOCAL_PORT}-65535 "
                    "(or 0 for an OS-assigned port). Try again."
                )
            )
            continue
        if port_is_free(port):
            log(colors.ok(f"✓ Port {port} is free"))
            return port
        health = fetch_health(f"http://127.0.0.1:{port}")
        if health.ok:
            chosen = _offer_restart_mismatched_server(
                prompt_fn,
                port=port,
                health=health,
                pid_dir=pid_dir,
                print_fn=log,
                theme=colors,
            )
            if chosen is not None:
                return chosen[0]
            continue
        log(colors.warn(f"Port {port} is already in use. Searching for a free port…"))
        found = _find_usable_local_port(port + 1)
        if port_is_free(found):
            log(colors.ok(f"✓ Found free port {found}"))
        else:
            found_health = fetch_health(f"http://127.0.0.1:{found}")
            log(
                colors.ok(
                    f"✓ Found healthy Bunnify on port {found} "
                    f"({format_build_label(found_health)})"
                )
            )
        return found


def _read_executable_build(executable: Path) -> str | None:
    """Return version/commit from ``executable --version``, if readable."""
    try:
        completed = subprocess.run(
            [str(executable), "--version"],
            capture_output=True,
            check=False,
            text=True,
            timeout=15,
        )
    except OSError, subprocess.TimeoutExpired:
        return None
    if completed.returncode != 0:
        return None
    return _parse_version_line(completed.stdout or "")


REFRESH_AGENTS_TIMEOUT_S = 300


def _refresh_agents_after_upgrade(
    *,
    pipx_app: Path | None,
    include_spotty: bool,
    runner: Callable[..., subprocess.CompletedProcess[str]],
    print_fn: Callable[[str], None],
    theme: Theme,
    env_path: Path | None = None,
) -> Literal["delegated", "in-process", "failed"]:
    """Refresh the agents with the upgraded ``bunnify``, in its own process.

    pipx has just replaced the files this process was loaded from, so importing
    more of the package here mixes old and new modules (an ``ImportError`` the
    moment a release adds a name that an already-imported module needs). The
    upgraded binary imports everything fresh. With no upgraded binary to hand
    over to, refresh in this process as before.

    Returns ``"delegated"`` when the upgraded binary refreshed the agents and
    ran the coherence check itself, ``"in-process"`` when this process did the
    refresh (so the caller runs the coherence check), and ``"failed"``.

    From a terminal the child inherits stdin, stdout and stderr, so the guided
    permission repair (which prompts on a terminal) works and its questions
    show immediately. An older binary that rejects the option is recognised by
    its usage-error exit code (2), which the child itself never returns.
    """
    mode = "all" if include_spotty else "server"
    if pipx_app is not None and pipx_app.is_file():
        interactive = sys.stdin.isatty() and sys.stdout.isatty()
        streams: dict[str, Any] = {} if interactive else {"capture_output": True}
        try:
            completed = runner(
                [
                    str(pipx_app),
                    *(["--env-file", str(env_path)] if env_path is not None else []),
                    "--refresh-agents",
                    mode,
                ],
                check=False,
                text=True,
                timeout=REFRESH_AGENTS_TIMEOUT_S,
                **streams,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            print_fn(
                theme.warn(
                    f"Could not run the upgraded bunnify to refresh the agents "
                    f"({exc}). Run: bunnify upgrade"
                )
            )
            return "failed"
        if _lacks_refresh_option(completed):
            # An upgraded bunnify older than this option (a checkout run
            # before the release, a pinned git install): refresh here instead.
            return _in_process_status(
                include_spotty=include_spotty, print_fn=print_fn, theme=theme
            )
        for stream in (completed.stdout, completed.stderr):
            for line in (stream or "").splitlines():
                print_fn(line)
        if completed.returncode != 0:
            print_fn(
                theme.warn("The agent refresh did not finish. Run: bunnify upgrade")
            )
            return "failed"
        return "delegated"
    return _in_process_status(
        include_spotty=include_spotty, print_fn=print_fn, theme=theme
    )


def _in_process_status(
    *, include_spotty: bool, print_fn: Callable[[str], None], theme: Theme
) -> Literal["in-process", "failed"]:
    refreshed = _refresh_agents_in_process(
        include_spotty=include_spotty, print_fn=print_fn, theme=theme
    )
    return "in-process" if refreshed else "failed"


def _run_setup_in_upgraded_binary(
    *,
    pipx_app: Path,
    env_path: Path | None,
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> None:
    """Run the post-upgrade setup in the upgraded ``bunnify`` (inherits the tty)."""
    argv = [str(pipx_app)]
    if env_path is not None:
        argv += ["--env-file", str(env_path)]
    argv.append("--setup-after-upgrade")
    try:
        completed = runner(argv, check=False, text=True)
    except OSError as exc:
        raise ClientError(f"could not run the upgraded bunnify: {exc}") from exc
    if completed.returncode != 0:
        raise ClientError(f"the upgraded bunnify exited {completed.returncode}")


def _lacks_refresh_option(completed: subprocess.CompletedProcess[str]) -> bool:
    """Whether the upgraded bunnify rejected ``--refresh-agents`` as unknown.

    A usage error exits 2; the stderr text confirms it when it was captured
    (``None`` from a terminal run, where only the exit code is available).
    """
    if completed.returncode != 2:
        return False
    return completed.stderr is None or "--refresh-agents" in completed.stderr


def _refresh_agents_in_process(
    *, include_spotty: bool, print_fn: Callable[[str], None], theme: Theme
) -> bool:
    """Refresh the agents of this platform; ``False`` when one refresh failed."""
    if sys.platform == "darwin":
        return _refresh_macos_launch_agents(
            include_spotty=include_spotty, print_fn=print_fn, theme=theme
        )
    if sys.platform == "win32" and include_spotty:
        return _refresh_windows_spotty_bunny_task(print_fn=print_fn, theme=theme)
    return True


def _refresh_macos_launch_agents(
    *,
    include_spotty: bool,
    print_fn: Callable[[str], None],
    theme: Theme,
) -> bool:
    """Rewrite and bounce installed LaunchAgents after a local pipx upgrade.

    Returns ``False`` when a refresh failed.
    """
    ok = True
    from app.server_agent import (
        is_agent_installed as server_agent_installed,
    )
    from app.server_agent import (
        upgrade_agent as upgrade_server_agent,
    )

    if server_agent_installed():
        print_fn(theme.dim("Refreshing Bunnify server LaunchAgent…"))
        code = upgrade_server_agent(
            print_err=print_fn,
            timeout_s=60,
        )
        if code == 0:
            print_fn(theme.ok("✓ Bunnify server LaunchAgent refreshed"))
        else:
            ok = False
            print_fn(
                theme.warn(
                    "Server LaunchAgent refresh failed; run: bunnify-server upgrade"
                )
            )
    if not include_spotty:
        return ok
    from app.spotty_bunny_agent import (
        is_agent_installed as spotty_agent_installed,
    )
    from app.spotty_bunny_agent import (
        upgrade_agent as upgrade_spotty_agent,
    )

    if spotty_agent_installed():
        print_fn(theme.dim("Refreshing Spotty Bunny LaunchAgent…"))
        code = upgrade_spotty_agent(
            print_err=print_fn,
            skip_chord_confirm=True,
        )
        if code == 0:
            print_fn(theme.ok("✓ Spotty Bunny LaunchAgent refreshed"))
        else:
            ok = False
            print_fn(
                theme.warn(
                    "Spotty Bunny LaunchAgent refresh failed; "
                    "run: bunnify spotty-bunny upgrade"
                )
            )
    return ok


def _refresh_windows_spotty_bunny_task(
    *, print_fn: Callable[[str], None], theme: Theme
) -> bool:
    """Rewrite and restart the Spotty Bunny Scheduled Task after a pipx
    upgrade -- the Windows counterpart of the Spotty Bunny half of
    :func:`_refresh_macos_launch_agents`. There is no Windows equivalent
    of the Bunnify server LaunchAgent refresh (no server-as-a-service
    feature on Windows yet), so only Spotty Bunny is handled here.
    Returns ``False`` when the refresh failed (an absent task is a success).
    """
    from app.spotty_bunny_agent_win32 import (
        is_agent_installed as spotty_agent_installed,
    )
    from app.spotty_bunny_agent_win32 import (
        upgrade_agent as upgrade_spotty_agent,
    )

    if not spotty_agent_installed():
        return True
    print_fn(theme.dim("Refreshing Spotty Bunny Scheduled Task…"))
    code = upgrade_spotty_agent(print_err=print_fn)
    if code == 0:
        print_fn(theme.ok("✓ Spotty Bunny Scheduled Task refreshed"))
        return True
    print_fn(
        theme.warn(
            "Spotty Bunny Scheduled Task refresh failed; "
            "run: bunnify spotty-bunny upgrade"
        )
    )
    return False


def _retry_requested(prompt_fn: Callable[[str], str], message: str) -> bool:
    try:
        answer = prompt_fn(message)
    except EOFError:
        return False
    return answer.strip().lower() not in {"abort", "n", "no", "q", "quit"}


def _offer_and_seed_example_config(
    path: Path,
    *,
    ask: Callable[[str], str],
    print_fn: Callable[[str], None],
) -> bool:
    """Offer to install the annotated example config.toml when none exists yet.

    Mirrors ``ensure_user_bookmarks``' offer-to-seed pattern. The interactive
    Q&A that follows still overwrites ``mode``/``base_url``/``local_port``
    with real, verified values -- but those writes go through tomlkit, which
    preserves comments/formatting on mutation, so accepting this keeps the
    documented example as the operator's real config.toml, updated in place
    rather than replaced.
    """
    print_fn(f"No config.toml found at {path}.")
    try:
        answer = ask("Install the documented example as a starting point? [Y/n]: ")
    except EOFError, click.Abort:
        return False
    normalized = answer.strip().lower()
    if normalized not in {"y", "yes"} and not (normalized == "" and sys.stdin.isatty()):
        return False
    try:
        seeded = seed_config_from_example(path)
    except FileExistsError:
        # Another process created config.toml while we were prompting.
        return False
    except FileNotFoundError:
        # Packaged/repo example missing; fall through to a blank Q&A.
        return False
    print_fn(f"Installed the annotated example config at {seeded}.")
    print_fn("Your answers below will update it in place, keeping its comments.")
    return True


def _backup_unreadable_config(path: Path) -> Path:
    """Rename an unreadable/corrupt config file aside so setup can recreate it."""
    backup = path.with_name(f"{path.name}.bak-{int(time.time())}")
    path.rename(backup)
    return backup


def _restart_local_server_if_build_mismatch(
    *,
    base_url: str,
    bookmarks: Path,
    pid_dir: Path,
    port: int,
    print_fn: Callable[[str], None],
    prompt_fn: Callable[[str], str],
    theme: Theme | None = None,
) -> tuple[str, int]:
    """Reuse a healthy local server, or restart it when the CLI commit differs."""
    colors = theme if theme is not None else Theme(enabled=False)
    health = fetch_health(base_url)
    if not health.ok or builds_match(health):
        return base_url, port
    decided = _offer_restart_mismatched_server(
        prompt_fn,
        port=port,
        health=health,
        pid_dir=pid_dir,
        print_fn=print_fn,
        theme=colors,
    )
    if decided is None:
        if check_health(base_url):
            return base_url, port
        raise RuntimeError(f"Could not stop the mismatched server on port {port}")
    chosen, restart = decided
    if not restart:
        return base_url, port
    # After an explicit restart confirmation, start this CLI's build without
    # re-entering the mismatch prompt (health may still report the old build
    # until the replacement process is up).
    if sys.platform == "darwin":
        from app.server_agent import (
            PROGRAM_AUTO,
            PROGRAM_ENV_VAR,
            install_agent,
            is_agent_installed,
            launchd_pid_dir,
            server_program_arguments,
        )

        if is_agent_installed():
            agent_pid_dir = launchd_pid_dir()
            messages: list[str] = []

            def capture(message: str) -> None:
                messages.append(message)
                print_fn(message)

            # The person just confirmed running *this* CLI's build, so follow
            # this install even when the agent is pinned to another program;
            # restarting the pinned one would leave the mismatch in place.
            code = install_agent(
                bookmarks=bookmarks,
                pid_dir=agent_pid_dir,
                port=chosen,
                print_err=capture,
                program=server_program_arguments(
                    environ={PROGRAM_ENV_VAR: PROGRAM_AUTO}
                ),
                timeout_s=60,
            )
            if code != 0:
                detail = messages[-1] if messages else "LaunchAgent install failed"
                raise RuntimeError(detail)
            return f"http://127.0.0.1:{chosen}", chosen
    started_url, started_port = ensure_local_server(
        port=chosen,
        pid_dir=pid_dir,
        bookmarks=bookmarks,
    )
    return started_url, started_port


def _wait_for_healthy_remote(
    base_url: str,
    *,
    prompt_fn: Callable[[str], str],
    interactive: bool,
    print_fn: Callable[[str], None],
) -> str:
    while not check_health(base_url):
        message = f"Cannot reach a healthy Bunnify server at {base_url}"
        if not interactive:
            raise ClientError(message)
        print_fn(message)
        if not _retry_requested(prompt_fn, "Retry connection? [Y/n]: "):
            raise ClientError("Connection aborted")
    return base_url


def _print_repl_help(theme: Theme) -> None:
    click.echo(theme.header("Commands"))
    rows: list[tuple[str, str]] = [
        ("<shortcut> [args]", "Resolve and open a bookmark / special"),
        *REPL_META_COMMANDS,
    ]
    width = max(len(name) for name, _ in rows)
    for name, blurb in rows:
        gap = " " * (width - len(name) + 2)
        click.echo(f"  {theme.cmd(name)}{gap}{theme.dim(blurb)}")
    click.echo()
    click.echo(
        theme.dim(
            "Tip: Tab fuzzy-completes shortcuts and meta-commands; history "
            "auto-suggests prior lines. edit-mode emacs | vim switches keys. "
            "Ctrl-D / Ctrl-C leave the REPL."
        )
    )


def _echo_version() -> None:
    """Print package version, commit, and the path of this process."""
    click.echo(BUILD_INFO)
    click.echo(f"running from {running_command_path()}")


def _expand_query(
    query: str,
    *,
    keys: list[str],
    fzf_picker: Callable[..., str | None],
) -> str:
    """Expand an ambiguous sole-token prefix via unique match or fzf."""
    parts = query.split(None, 1)
    key_token = parts[0]
    rest = parts[1] if len(parts) > 1 else ""
    if key_token in keys:
        return query
    matches = matching_keys(keys, key_token)
    if len(matches) > 1:
        selected = fzf_picker(matches, query=key_token)
        if selected is None:
            raise ClientError("No shortcut selected")
        return f"{selected} {rest}".strip()
    if len(matches) == 1:
        return f"{matches[0]} {rest}".strip()
    return query


def _handle_resolved(
    query: str,
    *,
    base_url: str,
    theme: Theme,
    print_url: bool,
    open_browser: bool,
    env_path: Path | None = None,
    opener: Callable[[str], bool] | None,
) -> None:
    resolved = resolve_shortcut(query, base_url=base_url, strict=True)
    if print_url:
        click.echo(resolved.url)
    effective_browser = apply_default_browser(resolved.browser, env_path=env_path)
    if effective_browser is not None and not open_browser:
        # Validate (and report) the pin without launching anything.
        plan = plan_launch(
            resolved.url, effective_browser, profile_cache=profile_cache_path()
        )
        click.echo(f"{theme.meta('browser:')} {plan.describe()}", err=True)
    if open_browser:
        open_url(
            resolved.url,
            opener=opener,
            browser=resolved.browser,
            env_path=env_path,
        )
        kind = resolved.kind or "url"
        key = resolved.key or ""
        meta = f"{kind}" + (f":{key}" if key else "")
        click.echo(
            f"{theme.ok('opened')} {theme.url(resolved.url)} {theme.meta(f'({meta})')}",
            err=True,
        )


def _apply_edit_mode(
    session: object | None,
    arg: str,
    *,
    theme: Theme,
) -> None:
    sub = arg.strip().lower()
    if sub in ("emacs", "e"):
        mode = EditingMode.EMACS
        label = "Emacs"
    elif sub in ("vim", "vi", "v"):
        mode = EditingMode.VI
        label = "Vim"
    else:
        click.echo(theme.err("Usage: edit-mode emacs | vim"), err=True)
        return
    if session is not None and hasattr(session, "editing_mode"):
        session.editing_mode = mode  # type: ignore[attr-defined]
    click.echo(theme.ok(f"Line editing: {label}"))


def _run_repl(
    *,
    base_url: str,
    theme: Theme,
    print_url: bool,
    open_browser: bool,
    env_path: Path | None = None,
    opener: Callable[[str], bool] | None,
    input_fn: Callable[[str], str] | None,
    fzf_picker: Callable[..., str | None],
    editing_mode: EditingMode,
) -> None:
    entries = fetch_key_entries(base_url=base_url)
    keys = [entry.key for entry in entries]
    if sys.platform == "darwin" and input_fn is None:
        from app.spotty_bunny_launch import ensure_spotty_bunny_running

        def offer_restart(recorded: str | None, current: str) -> bool:
            running = recorded or "unknown"
            click.echo(
                theme.warn(
                    f"Spotty Bunny is running commit {running}; this CLI is {current}."
                ),
                err=True,
            )
            return _confirm_explicit_yes(
                lambda message: click.prompt(
                    message.rstrip(": "),
                    default="",
                    show_default=False,
                ),
                "Restart Spotty Bunny with this CLI? [y/N]: ",
            )

        if ensure_spotty_bunny_running(restart=offer_restart):
            click.echo(
                theme.dim(
                    "Spotty Bunny overlay ready (hold one modifier key, tap "
                    "the other — see `spotty-bunny hotkey` for the choice)"
                )
            )
    click.echo(
        f"{theme.brand('bunnify')} {theme.dim(build_version())} "
        f"{theme.dim('interactive — Tab fuzzy-completes; quit to exit')}"
    )
    click.echo(
        theme.meta(
            f"server {base_url} · {len(keys)} shortcuts · "
            f"edit-mode {'emacs' if editing_mode == EditingMode.EMACS else 'vim'}"
        )
    )

    if input_fn is not None:
        # Test / non-TTY injection path: loop until EOF (None).
        while True:
            line = read_shortcut_query(
                keys=list(REPL_META_NAMES) + keys,
                prompt="bunnify> ",
                input_fn=input_fn,
            )
            if line is None:
                break
            if not line:
                continue
            if not _dispatch_repl_line(
                line,
                keys=keys,
                base_url=base_url,
                theme=theme,
                print_url=print_url,
                open_browser=open_browser,
                env_path=env_path,
                opener=opener,
                fzf_picker=fzf_picker,
                session=None,
                set_keys=None,
                set_entries=None,
            ):
                break
        return

    interactive_auth = sys.stdin.isatty() and sys.stdout.isatty()
    github_token = ensure_github_authenticated(
        interactive=interactive_auth,
        confirm_install=(
            (lambda message: click.confirm(message, default=True))
            if interactive_auth
            else None
        ),
    )
    if github_token:
        bootstrapped = bootstrap_github_completion_cache(
            url_templates=[entry.url for entry in entries],
            token=github_token,
        )
        status = (
            f"GitHub completion · {bootstrapped['orgs']} orgs · "
            f"{bootstrapped['repos']} repos"
        )
        if bootstrapped.get("entries"):
            status += " (loaded from disk"
            if bootstrapped.get("refreshing"):
                status += ", refreshing…"
            status += ")"
        elif bootstrapped.get("refreshing"):
            status += " (warming in background…)"
        click.echo(theme.dim(status))
    else:
        if not gh_is_available():
            click.echo(theme.meta(gh_install_guidance()))
        else:
            click.echo(
                theme.meta(
                    "GitHub not authenticated — set GITHUB_TOKEN / GH_TOKEN "
                    "or run `gh auth login` for repo Tab completion"
                )
            )

    def suggestions_fn(query: str) -> list[str]:
        return fetch_suggestions(query, base_url=base_url)

    session, completer = create_repl_session(
        keys=keys,
        theme=theme,
        editing_mode=editing_mode,
        suggestions_fn=suggestions_fn,
        entries=entries,
    )

    def set_keys(new_keys: list[str]) -> None:
        nonlocal keys
        keys = new_keys
        completer.set_keys(new_keys)

    def set_entries(new_entries: list[KeyEntry]) -> None:
        completer.set_entries(new_entries)
        set_keys([entry.key for entry in new_entries])

    while True:
        try:
            line = session.prompt(
                repl_prompt_message(theme),
                complete_style=CompleteStyle.MULTI_COLUMN,
            )
        except EOFError:
            # domesti-bot parity: both Ctrl-D and Ctrl-C leave the REPL.
            click.echo()
            break
        except KeyboardInterrupt:
            click.echo()
            break
        stripped = line.strip()
        if not stripped:
            continue
        if not _dispatch_repl_line(
            stripped,
            keys=keys,
            base_url=base_url,
            theme=theme,
            print_url=print_url,
            open_browser=open_browser,
            env_path=env_path,
            opener=opener,
            fzf_picker=fzf_picker,
            session=session,
            set_keys=set_keys,
            set_entries=set_entries,
        ):
            break


def _dispatch_repl_line(
    line: str,
    *,
    keys: list[str],
    base_url: str,
    theme: Theme,
    print_url: bool,
    open_browser: bool,
    env_path: Path | None = None,
    opener: Callable[[str], bool] | None,
    fzf_picker: Callable[..., str | None],
    session: object | None,
    set_keys: Callable[[list[str]], None] | None,
    set_entries: Callable[[list[KeyEntry]], None] | None = None,
) -> bool:
    """Handle one REPL line. Returns False when the REPL should exit."""
    parts = line.split(None, 1)
    head = parts[0]
    rest = parts[1] if len(parts) > 1 else ""
    lowered = head.lower()
    key_set = {key.lower() for key in keys}

    # Meta commands only when they do not collide with a real shortcut key.
    if lowered in {"quit", "exit"} and lowered not in key_set:
        return False
    if lowered == "help" and "help" not in key_set:
        _print_repl_help(theme)
        return True
    if lowered == "keys" and "keys" not in key_set:
        try:
            entries = fetch_key_entries(base_url=base_url)
        except ClientError as exc:
            click.echo(theme.err(f"error: {exc}"), err=True)
            return True
        for usage_line in format_key_usage_lines(entries, theme=theme):
            click.echo(usage_line)
        click.echo(theme.meta(f"{len(entries)} keys"))
        return True
    if lowered == "refresh" and "refresh" not in key_set:
        try:
            new_entries = fetch_key_entries(base_url=base_url)
        except ClientError as exc:
            click.echo(theme.err(f"error: {exc}"), err=True)
            return True
        new_keys = [entry.key for entry in new_entries]
        if set_entries is not None:
            set_entries(new_entries)
        elif set_keys is not None:
            set_keys(new_keys)
        else:
            keys[:] = new_keys
        click.echo(theme.ok(f"refreshed · {len(new_keys)} shortcuts"))
        return True
    if lowered == "edit-mode" and "edit-mode" not in key_set:
        _apply_edit_mode(session, rest, theme=theme)
        return True

    try:
        query = _expand_query(line, keys=keys, fzf_picker=fzf_picker)
        _handle_resolved(
            query,
            base_url=base_url,
            theme=theme,
            print_url=print_url,
            open_browser=open_browser,
            env_path=env_path,
            opener=opener,
        )
    except ClientError as exc:
        click.echo(theme.err(f"error: {exc}"), err=True)
    return True


def _run_complete_param(
    *,
    key: str,
    filled_args: tuple[str, ...],
    prefix: str,
    base_url: str,
) -> None:
    """Emit shell Tab-completion candidates for one shortcut parameter."""
    entries = fetch_key_entries(base_url=base_url)
    entry = lookup_key_entry(entries, key)
    if entry is None:
        raise ClientError(f"Unknown shortcut: {key!r}")
    if not entry.params:
        return
    arg_index = len(filled_args)
    if arg_index >= len(entry.params):
        return
    param_name = entry.params[arg_index]
    token = ensure_github_authenticated(interactive=False)
    if token:
        bootstrap_github_completion_cache(
            url_templates=[entry.url],
            token=token,
        )
    suggest_kwargs: dict[str, object] = {
        "param_name": param_name,
        "url_template": entry.url,
        "filled_args": list(filled_args),
        "prefix": prefix,
    }
    if entry.complete:
        suggest_kwargs["complete"] = entry.complete
    if token:
        suggest_kwargs["token"] = token
    values = suggest_param_values(**suggest_kwargs)  # type: ignore[arg-type]
    for value in values:
        click.echo(value)


def _run(
    *,
    shortcut_args: tuple[str, ...],
    base_url: str,
    list_keys: bool,
    list_usage: bool = False,
    complete_param_key: str | None = None,
    complete_prefix: str = "",
    use_fzf: bool,
    fzf_query: str,
    print_url: bool,
    open_browser: bool,
    env_path: Path | None = None,
    theme: Theme | None = None,
    opener: Callable[[str], bool] | None = None,
    input_fn: Callable[[str], str] | None = None,
    fzf_picker: Callable[..., str | None] | None = None,
    editing_mode: EditingMode = EditingMode.VI,
) -> None:
    active_theme = theme or Theme(enabled=False)
    picker = fzf_picker or pick_key_with_fzf

    if list_usage:
        entries = fetch_key_entries(base_url=base_url)
        for usage_line in format_key_usage_lines(entries, theme=active_theme):
            click.echo(usage_line)
        return

    if complete_param_key is not None:
        _run_complete_param(
            key=complete_param_key,
            filled_args=shortcut_args,
            prefix=complete_prefix,
            base_url=base_url,
        )
        return

    if list_keys:
        for key in fetch_keys(base_url=base_url):
            click.echo(key)
        return

    query = build_query_from_args(shortcut_args)

    if use_fzf:
        keys = fetch_keys(base_url=base_url)
        selected = picker(keys, query=fzf_query)
        if selected is None:
            raise ClientError("No shortcut selected")
        query = f"{selected} {query}".strip()
        _handle_resolved(
            query,
            base_url=base_url,
            theme=active_theme,
            print_url=print_url,
            open_browser=open_browser,
            env_path=env_path,
            opener=opener,
        )
        return

    if not query:
        _run_repl(
            base_url=base_url,
            theme=active_theme,
            print_url=print_url,
            open_browser=open_browser,
            env_path=env_path,
            opener=opener,
            input_fn=input_fn,
            fzf_picker=picker,
            editing_mode=editing_mode,
        )
        return

    keys = fetch_keys(base_url=base_url)
    query = _expand_query(query, keys=keys, fzf_picker=picker)
    _handle_resolved(
        query,
        base_url=base_url,
        theme=active_theme,
        print_url=print_url,
        open_browser=open_browser,
        env_path=env_path,
        opener=opener,
    )


def _print_cli_version(
    ctx: click.Context,
    _param: click.Parameter,
    value: bool,
) -> None:
    if not value or ctx.resilient_parsing:
        return
    _echo_version()
    ctx.exit()


_SUPPORTED_COMPLETION_SHELLS = ("bash",)


def _print_completion_script(
    ctx: click.Context,
    _param: click.Parameter,
    value: str | None,
) -> None:
    if value is None or ctx.resilient_parsing:
        return
    if value not in _SUPPORTED_COMPLETION_SHELLS:
        click.echo(f"bunnify: --completion {value} is not yet supported", err=True)
        ctx.exit(2)
    script = completion_script_bytes()
    if script is None:
        click.echo("bunnify: unable to locate the bash completion script", err=True)
        ctx.exit(1)
    click.echo(script.decode("utf-8"), nl=False)
    ctx.exit(0)


@click.command(
    context_settings={"help_option_names": ["-h", "--help"]},
)
@click.option(
    "--version",
    is_flag=True,
    is_eager=True,
    expose_value=False,
    callback=_print_cli_version,
    help="Show the version and exit.",
)
@click.option(
    "--completion",
    type=click.Choice(_SUPPORTED_COMPLETION_SHELLS + ("zsh", "fish")),
    is_eager=True,
    expose_value=False,
    callback=_print_completion_script,
    metavar="SHELL",
    help="Print the shell completion script for SHELL and exit (bash only, for now).",
)
@click.argument("shortcut_args", nargs=-1)
@click.option(
    "--base-url",
    "base_url_option",
    default=None,
    help=(
        "Base URL of the local Bunnify server. "
        "Falls back to ~/.config/bunnify/config.toml, then legacy "
        "bunnify.env; prompts and persists to config.toml if unset."
    ),
)
@click.option(
    "--list-keys",
    is_flag=True,
    help="Print shortcut keys (one per line) for fzf / shell completion.",
)
@click.option(
    "--list-usage",
    is_flag=True,
    help="Print short usage for each shortcut (params, description, target).",
)
@click.option(
    "--complete-param",
    "complete_param_key",
    default=None,
    metavar="KEY",
    help=(
        "Emit Tab-completion candidates for shortcut KEY (one per line). "
        "Positional args are already-filled parameters; use --prefix to filter."
    ),
)
@click.option(
    "--prefix",
    "complete_prefix",
    default="",
    help="Filter prefix when used with --complete-param.",
)
@click.option(
    "--fzf",
    "use_fzf",
    is_flag=True,
    help="Fuzzy-pick a shortcut with fzf, then open it (optional params follow).",
)
@click.option(
    "--query",
    "fzf_query",
    default="",
    help="Seed the fzf picker in --fzf mode without consuming shortcut params.",
)
@click.option(
    "--print-url",
    is_flag=True,
    help="Print the resolved URL instead of opening a browser.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Resolve and print the URL without opening a browser.",
)
@click.option(
    "--color",
    "color_mode",
    type=click.Choice(["auto", "always", "never"], case_sensitive=False),
    default="auto",
    show_default=True,
    help="ANSI color output (disabled when NO_COLOR is set).",
)
@click.option(
    "--edit-mode",
    "edit_mode",
    type=click.Choice(["emacs", "vim"], case_sensitive=False),
    default=None,
    help=(
        "REPL line-editing bindings (default: vim; BUNNIFY_EDIT_MODE can set "
        "emacs / e / vim / vi / v). Switch mid-session with `edit-mode`."
    ),
)
@click.option(
    "--env-file",
    type=click.Path(path_type=Path),
    default=None,
    help=(
        "Path to the config file (default: ~/.config/bunnify/config.toml, "
        "XDG-aware; a legacy per-user config.env or repo-root bunnify.env is "
        "migrated into it once, then ignored)."
    ),
)
@click.option(
    "--onboard",
    "onboard_requested",
    is_flag=True,
    help="Print post-install / upgrade next steps (also: `bunnify onboard`).",
)
@click.option(
    "--setup",
    "setup_requested",
    is_flag=True,
    help="Configure a verified local or remote server (also: `bunnify setup`).",
)
@click.option(
    "--stop",
    "stop_requested",
    is_flag=True,
    help="Stop the managed local server (also: `bunnify stop`).",
)
@click.option(
    "--status",
    "status_requested",
    is_flag=True,
    help="Show configured mode, target URL, and reachability (also: `bunnify status`).",
)
@click.option(
    "--upgrade",
    "upgrade_requested",
    is_flag=True,
    help="Upgrade the pipx install (also: `bunnify upgrade`).",
)
@click.option(
    "--setup-after-upgrade",
    "setup_after_upgrade",
    is_flag=True,
    hidden=True,
    help="Internal: reconfigure after `bunnify upgrade`, in the upgraded install.",
)
@click.option(
    "--refresh-agents",
    "refresh_agents_mode",
    type=click.Choice(["all", "server"]),
    default=None,
    hidden=True,
    help="Internal: refresh the agents (run by `bunnify upgrade` after pipx).",
)
def main(
    shortcut_args: tuple[str, ...],
    base_url_option: str | None,
    list_keys: bool,
    list_usage: bool,
    complete_param_key: str | None,
    complete_prefix: str,
    use_fzf: bool,
    fzf_query: str,
    print_url: bool,
    dry_run: bool,
    color_mode: str,
    edit_mode: str | None,
    env_file: Path | None,
    onboard_requested: bool,
    setup_requested: bool,
    stop_requested: bool,
    status_requested: bool,
    upgrade_requested: bool,
    setup_after_upgrade: bool,
    refresh_agents_mode: str | None,
) -> None:
    """
    Open a Bunnify shortcut in your default browser.

    \b
    Interactive REPL (loop with fuzzy Tab completion + history):
      bunnify

    \b
    Direct:
      bunnify vault
      bunnify pr 12345

    \b
    After pipx install or upgrade (`onboard` is a reserved shortcut name):
      bunnify onboard
      bunnify --onboard

    \b
    Spotty Bunny -- macOS LaunchAgent, Windows Scheduled Task (`spotty-bunny` is
    a reserved shortcut name):
      bunnify spotty-bunny
      bunnify spotty-bunny install
      bunnify spotty-bunny status
      bunnify spotty-bunny upgrade
      bunnify spotty-bunny uninstall
      spotty-bunny
      spotty-bunny --verbose

    \b
    List Edge/Chrome profiles and choose the default one
    (`browsers` is a reserved shortcut name):
      bunnify browsers
      bunnify browsers default          # this host only
      bunnify browsers default global   # every host

    \b
    Open a link in the browser/profile your `url_rules` in config.toml pick
    (`route` is a reserved shortcut name):
      bunnify route https://github.com/brk-tech-labs/engage
      bunnify route --dry-run https://github.com/brk-tech-labs/engage

    \b
    Diagnose a dead Spotty Bunny hotkey and get the exact System Settings
    fix (`doctor` is a reserved shortcut name):
      bunnify doctor

    \b
    Server setup (`setup` is a reserved shortcut name):
      bunnify setup
      bunnify --setup

    \b
    Stop the local managed server (`stop` is a reserved shortcut name):
      bunnify stop
      bunnify --stop

    \b
    Show configured mode, URL, and reachability (`status` is reserved):
      bunnify status
      bunnify --status

    \b
    Build identity (`version` is a reserved shortcut name):
      bunnify version
      bunnify --version

    \b
    Upgrade the pipx install (`upgrade` is a reserved shortcut name):
      bunnify upgrade
      bunnify --upgrade

    \b
    Fuzzy pick (fzf) for argv / shell completion workflows:
      bunnify --fzf
      bunnify --list-keys | fzf
      bunnify --list-usage
    """
    if shortcut_args == ("version",):
        _echo_version()
        return

    theme = Theme(enabled=stdout_color_enabled(color_mode.lower()))

    def prompt_fn(message: str) -> str:
        return click.prompt(
            message.rstrip(": "),
            default="",
            show_default=False,
        )

    if onboard_requested or shortcut_args == ("onboard",):
        run_onboard(
            print_fn=click.echo,
            prompt_fn=prompt_fn,
            theme=theme,
            env_path=env_file,
        )
        return

    if shortcut_args and shortcut_args[0] == "browsers":
        from app.browsers import run_browsers

        raise SystemExit(
            run_browsers(
                list(shortcut_args[1:]),
                env_path=env_file,
                print_fn=click.echo,
                prompt_fn=prompt_fn,
                theme=theme,
                interactive=sys.stdin.isatty() and sys.stdout.isatty(),
            )
        )

    if shortcut_args and shortcut_args[0] == "route":
        from app.url_router import run_route

        raise SystemExit(
            run_route(
                list(shortcut_args[1:]),
                env_path=env_file,
                dry_run=print_url or dry_run,
                print_fn=click.echo,
                theme=theme,
            )
        )

    if shortcut_args and shortcut_args[0] == "spotty-bunny":
        from app.spotty_bunny_cli import main as spotty_bunny_main

        raise SystemExit(spotty_bunny_main(list(shortcut_args[1:])))

    mode_name = (
        normalize_edit_mode_choice(edit_mode)
        if edit_mode is not None
        else default_edit_mode_from_environ()
    )
    try:
        if stop_requested or shortcut_args == ("stop",):
            run_stop(
                env_path=env_file,
                print_fn=click.echo,
                theme=theme,
            )
            return
        if setup_after_upgrade:
            run_setup(
                prompt_fn=prompt_fn,
                env_path=env_file,
                print_fn=click.echo,
                skip_keep_confirmation=True,
                theme=theme,
            )
            return
        if refresh_agents_mode is not None:
            # Run by `bunnify upgrade` in the freshly upgraded install, so the
            # agents are refreshed with the new code in a clean process.
            refreshed = _refresh_agents_in_process(
                include_spotty=refresh_agents_mode == "all",
                print_fn=click.echo,
                theme=theme,
            )
            if refreshed:
                package, commit = get_build_info()
                _report_post_upgrade_coherence(
                    print_fn=click.echo,
                    theme=theme,
                    refresh_launch_agents=(
                        True if refresh_agents_mode == "all" else "server"
                    ),
                    upgraded_build=f"{package} ({commit})",
                    env_path=env_file,
                )
            raise SystemExit(0 if refreshed else 1)
        if upgrade_requested or shortcut_args == ("upgrade",):
            run_upgrade(print_fn=click.echo, theme=theme, env_path=env_file)
            return
        if shortcut_args == ("doctor",):
            raise SystemExit(
                run_doctor(
                    env_path=env_file,
                    print_fn=click.echo,
                    prompt_fn=prompt_fn,
                    theme=theme,
                )
            )
        if status_requested or shortcut_args == ("status",):
            status_code = run_status(
                env_path=env_file, print_fn=click.echo, theme=theme
            )
            _log_default_browser_status(
                print_fn=click.echo, theme=theme, env_path=env_file
            )
            raise SystemExit(status_code)
        if setup_requested or shortcut_args == ("setup",):
            run_setup(
                prompt_fn=prompt_fn,
                env_path=env_file,
                print_fn=click.echo,
                theme=theme,
            )
            return
        resolved_url = ensure_ready_base_url(
            cli_value=base_url_option,
            env_path=env_file,
            prompt_fn=prompt_fn,
        )
        _run(
            shortcut_args=shortcut_args,
            base_url=resolved_url,
            list_keys=list_keys,
            list_usage=list_usage,
            complete_param_key=complete_param_key,
            complete_prefix=complete_prefix,
            use_fzf=use_fzf,
            fzf_query=fzf_query,
            print_url=print_url or dry_run,
            open_browser=not (print_url or dry_run),
            env_path=env_file,
            theme=theme,
            editing_mode=editing_mode_enum(mode_name),
        )
    except (ClientError, FileNotFoundError, ValueError, OSError, RuntimeError) as exc:
        click.echo(theme.err(f"error: {exc}"), err=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
