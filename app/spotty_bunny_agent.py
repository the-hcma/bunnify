"""Spotty Bunny macOS LaunchAgent (install, uninstall, status, upgrade)."""

from __future__ import annotations

import importlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import escape

from app.atomic_write import write_text_atomic
from app.browser_default import load_default_browser
from app.browser_launch import (
    BrowserLaunchError,
    profile_cache_path,
    refresh_profile_cache,
)
from app.process_marker import SPOTTY_BUNNY_COMPONENT, build_marker_arguments
from app.spotty_bunny_cli import (
    COMMAND_NAME,
    MACOS_EXTRA_HINT,
    NOT_MACOS_MESSAGE,
    _spotty_bunny_log_file,
)
from app.spotty_bunny_grant import (
    ACCESSIBILITY_PANE,
    InterpreterIdentity,
    app_bundle_path,
    describe_interpreter,
    diagnose_grant,
    diagnose_running_agent,
    process_executable,
    read_recorded_grant,
    read_runtime_grant,
    record_grant,
    runtime_grant_rejection,
)
from app.spotty_bunny_launch import (
    clear_spotty_bunny_pid,
    spotty_bunny_command,
    spotty_bunny_is_running,
    stop_spotty_bunny,
)
from app.spotty_bunny_tap_health import (
    EVENT_PERSIST_INTERVAL_S,
    TAP_STATE_SILENT,
    SpottyBunnyHealth,
    format_activity_timestamp,
    read_spotty_bunny_health,
    tap_problem,
    tap_silent_problem,
)
from app.url_handler_app import (
    LinkHandlerError,
    RunFn,
    handler_app_path,
    handler_status,
    install_handler_app,
    release_default_browser,
    uninstall_handler_app,
)
from app.version import build_version

AGENT_COMMANDS = frozenset(
    {"doctor", "hotkey", "install", "links", "status", "uninstall", "upgrade"}
)
AGENT_LABEL = "com.thehcma.bunnify.spotty-bunny"
AGENT_PLIST_NAME = f"{AGENT_LABEL}.plist"
LAUNCHCTL_TIMEOUT_S = 10
LAUNCHD_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
LINKS_DEFAULT_HINT = (
    f'{COMMAND_NAME}: to route clicked links, choose "Bunnify Links" under System '
    "Settings > Desktop & Dock > Default web browser, and add [[url_rules]] to "
    "config.toml (docs/CONFIG.md)."
)
LINKS_NO_DEFAULT_WARNING = (
    f"{COMMAND_NAME}: warning: no default_browser is set in config.toml, so links "
    "no rule matches will not open (routing never uses the system default). "
    "Run: bunnify browsers default"
)
LINKS_BROKEN_HINT = (
    f"Fix: upgrade bunnify if it is older than the release with `route`, then run "
    f"{COMMAND_NAME} links install."
)
LINKS_USAGE = f"usage: {COMMAND_NAME} links [status|install|uninstall]"
CHORD_RETRY_HINT = f"""\
{COMMAND_NAME}: the overlay may need a fresh launchd process after granting
Accessibility / Input Monitoring. Restarting the agent — test again when ready.
"""
CHORD_TEST_PROMPT = f"{COMMAND_NAME}: did the search box appear? [y/N]: "
POST_INSTALL_HINT = (
    f"{COMMAND_NAME}: hold one modifier key and press the other on the same "
    "side to test the overlay (auto by default; `spotty-bunny hotkey` "
    "shows/changes the choice)."
)
SETTINGS_OPEN_TIMEOUT_S = 10
TCC_FIX_PROMPT = "Walk through fixing the missing permissions now? [Y/n]: "
TCC_GUIDE_DONE_PROMPT = (
    "Press Enter once “Python” is switched on under {pane} to re-check "
    "(Ctrl-C to cancel): "
)
TCC_GUIDE_OPEN_PROMPT = "Open System Settings at {pane} now? [Y/n]: "
TCC_INSTRUCTIONS = f"""\
{COMMAND_NAME}: Spotty Bunny needs two macOS permissions for the Python that
launchd runs (not for your terminal app), both under
System Settings → Privacy & Security:
  - {ACCESSIBILITY_PANE}
  - Input Monitoring
"""
TCC_PERMISSIONS: tuple[tuple[str, str, str], ...] = (
    (
        "accessibility",
        ACCESSIBILITY_PANE,
        "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
    ),
    (
        "input_monitoring",
        "Input Monitoring",
        "x-apple.systempreferences:com.apple.preference.security?Privacy_ListenEvent",
    ),
)
FULL_DISK_ACCESS_URL = (
    "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles"
)
TCC_PROBE_LABEL = f"{AGENT_LABEL}.tcc-probe"
TCC_PROBE_POLL_S = 0.1
TCC_PROBE_TIMEOUT_S = 15
UNKNOWN_COMMAND_MESSAGE = (
    f"{COMMAND_NAME}: unknown command '{{command}}'. "
    "Use diagnostics, doctor, hotkey, install, links, uninstall, status, or "
    "upgrade; "
    "or run with no subcommand for the foreground overlay."
)

LaunchctlFn = Callable[..., subprocess.CompletedProcess[str]]
OpenSettingsFn = Callable[[str], bool]
TccFn = Callable[[Path], "TccStatus"]


@dataclass(frozen=True)
class TccStatus:
    """Current Accessibility and Input Monitoring grants for one interpreter."""

    accessibility: bool
    input_monitoring: bool

    @property
    def ok(self) -> bool:
        return self.accessibility and self.input_monitoring


def agent_plist_path(*, home: Path | None = None) -> Path:
    """Installed LaunchAgent path under *home*."""
    root = home if home is not None else Path.home()
    return root / "Library" / "LaunchAgents" / AGENT_PLIST_NAME


def bootout_loaded_agent(
    *,
    launchctl: LaunchctlFn | None = None,
    uid: int | None = None,
) -> bool:
    """Unload the LaunchAgent when loaded so KeepAlive cannot respawn.

    Returns True when a bootout was issued.
    """
    if not is_agent_loaded(launchctl=launchctl, uid=uid):
        return False
    _bootout_agent(launchctl=launchctl, uid=uid)
    return True


def doctor_agent(
    *,
    home: Path | None = None,
    launchctl: LaunchctlFn | None = None,
    open_settings: OpenSettingsFn | None = None,
    pid_dir: Path | None = None,
    platform: str | None = None,
    print_err: Callable[[str], None] | None = None,
    print_fn: Callable[[str], None] | None = None,
    probe_browser_profiles: Callable[[Path], bool | None] | None = None,
    probe_hid_idle: Callable[[], float | None] | None = None,
    probe_secure_input: Callable[[], bool] | None = None,
    probe_tcc: TccFn | None = None,
    program: Path | None = None,
    prompt_fn: Callable[[str], str] | None = None,
    request_tcc: TccFn | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> int:
    """Diagnose why the hotkey may not work; offer to walk through the fix.

    Compares the interpreter that was authorized for Input Monitoring (recorded
    by ``install`` / ``upgrade``) with the one launchd execs now. In a terminal,
    missing grants are fixed pane by pane, then the agent is restarted and the
    chord confirmed. Exit 0 when nothing is (or remains) wrong, 1 otherwise.
    """
    err = print_err or _print_err
    out = print_fn or print
    if not _is_darwin(platform):
        err(NOT_MACOS_MESSAGE)
        return 1
    root = home if home is not None else Path.home()
    plist = agent_plist_path(home=root)
    if program is not None:
        binary = program
    elif plist.is_file():
        plist_argv = _plist_program_arguments(plist)
        binary = Path(plist_argv[0]) if plist_argv else spotty_bunny_program()
    else:
        binary = spotty_bunny_program()
    if binary is None:
        out("problem: could not find the spotty-bunny binary on PATH.")
        out(f"Install it with: {COMMAND_NAME} install")
        return 1
    installed = plist.is_file()
    interpreter = interpreter_for_program(binary)
    stale_plist = False
    missing = binary if not binary.exists() else None
    if missing is None and not interpreter.exists():
        missing = interpreter
    if missing is not None:
        what = "spotty-bunny binary" if missing == binary else "interpreter"
        out(f"problem: {what} no longer exists: {missing}")
        recorded = read_recorded_grant()
        if recorded is not None:
            out(f"authorized_interpreter: {recorded.label()}")
        fresh = spotty_bunny_program() if program is None else None
        fresh_interpreter = (
            interpreter_for_program(fresh) if fresh is not None else None
        )
        if fresh_interpreter is None or not fresh_interpreter.exists():
            follow_up = (
                f"{COMMAND_NAME} upgrade" if installed else f"{COMMAND_NAME} install"
            )
            cause = (
                "The installed LaunchAgent points at a removed Python or console script"
                if installed
                else "spotty-bunny is not installed as a LaunchAgent and its "
                "Python or console script is missing"
            )
            out(
                f"{cause} (typically after a Python upgrade or pipx reinstall). "
                f"Reinstall spotty-bunny, then run: {follow_up}"
            )
            return 1
        interpreter = fresh_interpreter
        if installed:
            stale_plist = True
            out(
                f"A replacement interpreter is available: {fresh_interpreter}. "
                "Checking it instead; the LaunchAgent plist is stale."
            )
        else:
            out(f"Checking the interpreter on PATH instead: {fresh_interpreter}.")
    current = describe_interpreter(interpreter)
    running_pid = _running_agent_pid()
    running_executable = (
        process_executable(running_pid) if running_pid is not None else None
    )
    stale_running = (
        diagnose_running_agent(
            current=current, executable=running_executable, pid=running_pid
        )
        if running_pid is not None
        else ()
    )
    report = read_runtime_grant()
    rejection = (
        runtime_grant_rejection(report, pid=running_pid)
        if running_pid is not None and not stale_running
        else None
    )
    agent_report = (
        report
        if running_pid is not None and not stale_running and rejection is None
        else None
    )
    if agent_report is not None:
        tcc = TccStatus(
            accessibility=agent_report.accessibility,
            input_monitoring=agent_report.input_monitoring,
        )
    else:
        try:
            tcc = (probe_tcc or _probe_tcc)(interpreter)
        except ImportError:
            err(MACOS_EXTRA_HINT)
            return 1
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            out(f"problem: could not verify TCC for {interpreter}: {exc}")
            return 1
    recorded = read_recorded_grant()
    diagnosis = diagnose_grant(
        accessibility=tcc.accessibility,
        agent_installed=installed,
        current=current,
        input_monitoring=tcc.input_monitoring,
        recorded=recorded,
    )
    profiles_state = _check_browser_profiles(
        interpreter, probe=probe_browser_profiles, probe_tcc=probe_tcc
    )
    hid_idle = (
        _check_hid_idle(probe_hid_idle, probe_tcc) if running_pid is not None else None
    )
    # Read the snapshot after the HID sample so a tap event that lands during
    # the idle probe is not compared against a stale last_event_at.
    health = read_spotty_bunny_health()
    stale_health = _health_from_earlier_process(health, running_pid=running_pid)
    if stale_health:
        health = None
    silent_issue = None
    if running_pid is not None and not _secure_input_blocks_silent_check(
        probe_tcc, probe_secure_input
    ):
        silent_issue = tap_silent_problem(health, hid_idle_s=hid_idle, now=time.time())
        # Ordinary keys are persisted on a 5-second timer. A snapshot read
        # just after typing resumes can still hold the previous idle event,
        # including a tap the overlay has already marked silent.
        snapshot_silent = health is not None and health.tap == TAP_STATE_SILENT
        if silent_issue is not None or snapshot_silent:
            (sleep_fn or time.sleep)(EVENT_PERSIST_INTERVAL_S + 1.0)
            # launchd can replace the overlay during that wait. The pid sampled
            # before the wait must not discard the successor's snapshot.
            resampled_pid = _running_agent_pid()
            if resampled_pid != running_pid:
                running_pid = resampled_pid
                running_executable = (
                    process_executable(running_pid) if running_pid is not None else None
                )
                stale_running = (
                    diagnose_running_agent(
                        current=current,
                        executable=running_executable,
                        pid=running_pid,
                    )
                    if running_pid is not None
                    else ()
                )
                report = read_runtime_grant()
                rejection = (
                    runtime_grant_rejection(report, pid=running_pid)
                    if running_pid is not None and not stale_running
                    else None
                )
                agent_report = (
                    report
                    if running_pid is not None
                    and not stale_running
                    and rejection is None
                    else None
                )
                if agent_report is not None:
                    tcc = TccStatus(
                        accessibility=agent_report.accessibility,
                        input_monitoring=agent_report.input_monitoring,
                    )
                else:
                    try:
                        tcc = (probe_tcc or _probe_tcc)(interpreter)
                    except ImportError:
                        err(MACOS_EXTRA_HINT)
                        return 1
                    except (OSError, subprocess.SubprocessError, ValueError) as exc:
                        out(f"problem: could not verify TCC for {interpreter}: {exc}")
                        return 1
                diagnosis = diagnose_grant(
                    accessibility=tcc.accessibility,
                    agent_installed=installed,
                    current=current,
                    input_monitoring=tcc.input_monitoring,
                    recorded=recorded,
                )
            hid_idle = (
                _check_hid_idle(probe_hid_idle, probe_tcc)
                if running_pid is not None
                else None
            )
            health = read_spotty_bunny_health()
            stale_health = _health_from_earlier_process(health, running_pid=running_pid)
            if stale_health:
                health = None
            # Secure Input can start during the persist wait, before the
            # overlay's 5-second poll records it on the snapshot.
            if _secure_input_blocks_silent_check(probe_tcc, probe_secure_input):
                silent_issue = None
            else:
                silent_issue = tap_silent_problem(
                    health, hid_idle_s=hid_idle, now=time.time()
                )
    out(f"interpreter: {current.label()}")
    if running_executable is not None:
        out(f"running_executable: {running_executable} (pid {running_pid})")
    if agent_report is not None:
        age = max(0, int(time.time() - agent_report.updated_at))
        source = f"running spotty-bunny (pid {running_pid}, reported {age}s ago)"
    else:
        source = "launchd probe" + (f" ({rejection})" if rejection else "")
    out(f"permissions_source: {source}")
    out(f"accessibility: {'yes' if tcc.accessibility else 'no'}")
    out(f"input_monitoring: {'yes' if tcc.input_monitoring else 'no'}")
    if profiles_state is not None:
        out(f"browser_profiles: {profiles_state}")
    if health is not None:
        out(f"last_event: {format_activity_timestamp(health.last_event_at)}")
        out(f"last_chord: {format_activity_timestamp(health.last_chord_at)}")
    tap_issue = tap_problem(health) if running_pid is not None else None
    profiles_configured = profiles_state == "no" and _default_profile_configured()
    extra_problem = bool(
        stale_running
        or stale_plist
        or tap_issue is not None
        or silent_issue is not None
        or stale_health
        or profiles_configured
    )
    diagnosis_state = diagnosis.state
    if diagnosis.healthy and extra_problem:
        diagnosis_state = "problem"
    out(
        "authorized_interpreter: "
        + (recorded.label() if recorded is not None else "not recorded")
    )
    out(f"diagnosis: {diagnosis_state}")
    for line in diagnosis.lines:
        out(line)
    healthy = diagnosis.healthy
    for line in stale_running:
        healthy = False
        out(line)
    if healthy and recorded is None:
        out(
            "No authorized interpreter is on record, so a future change cannot "
            f"be pinpointed. Run `{COMMAND_NAME} "
            f"{'upgrade' if installed else 'install'}` to record it."
        )
    if stale_plist:
        healthy = False
        out(f"problem: the LaunchAgent plist is stale. Run: {COMMAND_NAME} upgrade")
    if stale_health:
        healthy = False
        out(
            "problem: health snapshot is from an earlier spotty-bunny process; "
            "the running overlay has not published its own tap state"
        )
    if tap_issue is not None:
        healthy = False
        out(
            f"problem: {tap_issue}. Restart spotty-bunny (launchd relaunches it) "
            "and, if it persists, re-authorize the interpreter above."
        )
    if silent_issue is not None and (tap_issue is None or "silent" not in tap_issue):
        healthy = False
        out(
            f"problem: {silent_issue}. Restart spotty-bunny (launchd relaunches it) "
            "and, if it persists, re-authorize the interpreter above."
        )
    profiles_failed = False
    if profiles_state == "no":
        configured = profiles_configured
        for line in _browser_profiles_lines(interpreter, configured=configured):
            out(line)
        if configured:
            healthy = False
            profiles_failed = True
    if extra_problem:
        healthy = False
    if tcc.ok or not _is_interactive():
        return 0 if healthy else 1
    repaired = _fix_tcc_from_doctor(
        interpreter,
        current=current,
        installed=installed,
        launchctl=launchctl,
        open_settings=open_settings,
        out=out,
        pid_dir=pid_dir,
        plist=plist,
        probe_tcc=probe_tcc,
        prompt_fn=prompt_fn,
        request_tcc=request_tcc,
        stale_plist=stale_plist,
    )
    # Repairing Accessibility/Input Monitoring does not fix the profile grant.
    return 1 if profiles_failed else repaired


def format_agent_plist(*, home: Path, program_arguments: Sequence[str]) -> str:
    """Return the LaunchAgent plist for *program_arguments* and *home*."""
    args_xml = "\n".join(
        f"    <string>{escape(arg)}</string>" for arg in program_arguments
    )
    path = launchd_path_for_home(home)
    # This plist only ever runs on macOS; as_posix() keeps __HOME__ in
    # forward-slash form regardless of the host OS running this function
    # (e.g. under test on Windows), matching the template's hardcoded
    # "__HOME__/Library/Logs/..." paths.
    return (
        _PLIST_TEMPLATE.replace("__PROGRAM_ARGUMENTS__", args_xml)
        .replace("__HOME__", escape(home.as_posix()))
        .replace("__LAUNCHD_PATH__", escape(path))
    )


def install_agent(
    *,
    home: Path | None = None,
    launchctl: LaunchctlFn | None = None,
    link_run: RunFn | None = None,
    open_settings: OpenSettingsFn | None = None,
    pid_dir: Path | None = None,
    platform: str | None = None,
    print_err: Callable[[str], None] | None = None,
    probe_browser_profiles: Callable[[Path], bool | None] | None = None,
    probe_tcc: TccFn | None = None,
    program: Path | None = None,
    prompt_fn: Callable[[str], str] | None = None,
    request_tcc: TccFn | None = None,
    skip_chord_confirm: bool = False,
) -> int:
    """Write the LaunchAgent, verify TCC, and bootstrap it."""
    err = print_err or _print_err
    if not _is_darwin(platform):
        err(NOT_MACOS_MESSAGE)
        return 1
    binary = program if program is not None else spotty_bunny_program()
    program_argv = (
        [str(program.resolve())]
        if program is not None
        else spotty_bunny_program_arguments()
    )
    if program_argv is None or binary is None:
        err(f"{COMMAND_NAME}: could not find the spotty-bunny binary on PATH.")
        return 1
    prepared = _prepare_program_launch(
        program_argv=program_argv,
        binary=binary,
        err=err,
        plist=None,
    )
    if prepared is None:
        return 1
    program_argv, binary, interpreter = prepared
    status = _require_current_tcc(
        interpreter,
        err=err,
        open_settings=open_settings,
        probe_tcc=probe_tcc,
        prompt_fn=prompt_fn,
        request_tcc=request_tcc,
    )
    if status is None:
        return 1
    _note_browser_profile_access(
        interpreter, err=err, probe=probe_browser_profiles, probe_tcc=probe_tcc
    )
    root = home if home is not None else Path.home()
    plist = agent_plist_path(home=root)
    _write_plist(plist, home=root, program_arguments=program_argv)
    if not _reload_agent(
        plist,
        launchctl=launchctl,
        pid_dir=pid_dir,
    ):
        err(f"{COMMAND_NAME}: launchctl bootstrap failed for {plist}.")
        return 1
    record_grant(describe_interpreter(interpreter))
    err(f"{COMMAND_NAME}: installed LaunchAgent {AGENT_LABEL}")
    err(f"{COMMAND_NAME}: plist {plist}")
    err(f"{COMMAND_NAME}: interpreter {interpreter_realpath(interpreter)}")
    _sync_link_handler(binary, home=root, err=err, run=link_run)
    if skip_chord_confirm or _confirm_chord_works(
        plist,
        err=err,
        interpreter=interpreter,
        launchctl=launchctl,
        open_settings=open_settings,
        pid_dir=pid_dir,
        probe_tcc=probe_tcc,
        prompt_fn=prompt_fn,
    ):
        return 0
    return 1


def interpreter_for_program(program: Path) -> Path:
    """Return the interpreter launchd will exec for a console-script *program*."""
    try:
        raw = program.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return program

    # pipx console-script wrappers are typically `#!/bin/sh` that `exec` a
    # concrete venv python. For TCC probing we must use that real python,
    # not the shell.
    pipx_exec = re.search(
        r"exec'\s*['\"](?P<python>[^'\"]*?/bin/python[^'\"]*)['\"]\s+\"\$0\"",
        raw,
    )
    if pipx_exec:
        return Path(pipx_exec.group("python"))

    shell_exec = _shell_exec_python_from_wrapper(raw)
    if shell_exec is not None:
        return shell_exec

    first_line = raw.splitlines()[:1]
    if not first_line or not first_line[0].startswith("#!"):
        return program

    line = first_line[0][2:].strip()
    parts = line.split()
    if not parts:
        return program

    executable = Path(parts[0])
    if executable.name == "env" and len(parts) >= 2:
        resolved = shutil.which(parts[1], path=LAUNCHD_PATH)
        if resolved is None:
            return Path(parts[1])
        return Path(resolved)
    return executable


def interpreter_realpath(interpreter: Path) -> Path:
    """Return the canonical interpreter path for TCC display and comparisons."""
    try:
        return Path(os.path.realpath(interpreter))
    except OSError:
        return interpreter


def is_agent_installed(*, home: Path | None = None) -> bool:
    """True when the LaunchAgent plist is present under *home*."""
    return agent_plist_path(home=home).is_file()


def is_agent_loaded(
    *,
    launchctl: LaunchctlFn | None = None,
    uid: int | None = None,
) -> bool:
    """True when launchd has the Spotty Bunny agent in the gui domain."""
    completed = _launchctl(
        ["print", f"{_gui_domain(uid)}/{AGENT_LABEL}"],
        launchctl=launchctl,
    )
    return completed.returncode == 0


def launchd_path_for_home(home: Path) -> str:
    """PATH for the Spotty Bunny LaunchAgent (Homebrew + ``~/.local/bin``)."""
    local_bin = str((home / ".local" / "bin").resolve())
    return f"{local_bin}:{LAUNCHD_PATH}"


def links_command(
    rest: Sequence[str] = (),
    *,
    home: Path | None = None,
    link_default_id: Callable[[], str | None] | None = None,
    link_release: Callable[[], str | None] | None = None,
    link_run: RunFn | None = None,
    platform: str | None = None,
    print_err: Callable[[str], None] | None = None,
    print_fn: Callable[[str], None] | None = None,
    program: Path | None = None,
) -> int:
    """Manage only the link handler app: ``links [status|install|uninstall]``.

    Installing it never touches the running service, so it can be tried (and
    removed) without bouncing Spotty Bunny.
    """
    err = print_err or _print_err
    out = print_fn or print
    action = rest[0] if rest else "status"
    if len(rest) > 1 or action not in {"status", "install", "uninstall"}:
        err(LINKS_USAGE)
        return 2
    if not _is_darwin(platform):
        err(NOT_MACOS_MESSAGE)
        return 1
    root = home if home is not None else Path.home()
    binary = program if program is not None else spotty_bunny_program()
    if action == "status":
        lines = _link_handler_lines(
            binary, home=root, default_id=link_default_id, run=link_run
        )
        for line in lines:
            out(line)
        return 1 if any(line.startswith("problem:") for line in lines) else 0
    if action == "uninstall":
        if handler_app_path(home=root).exists():
            _release_default(err, link_release, home=root)
        try:
            removed = uninstall_handler_app(home=root, run=link_run)
        except OSError as exc:
            err(f"{COMMAND_NAME}: could not remove the link handler app: {exc}")
            return 1
        err(
            f"{COMMAND_NAME}: removed the link handler app"
            if removed
            else f"{COMMAND_NAME}: the link handler app is not installed"
        )
        return 0
    synced = _sync_link_handler(
        binary,
        home=root,
        err=err,
        run=link_run,
        default_id=link_default_id,
        explicit=True,
    )
    return 0 if synced else 1


def _release_default(
    err: Callable[[str], None],
    release: Callable[[], str | None] | None,
    *,
    home: Path,
) -> None:
    """Give the default web browser back to Safari before the app is deleted.

    The uninstall goes on whatever happens here: a refused switch is reported,
    never raised.
    """
    try:
        message = (
            release
            or (
                lambda: release_default_browser(
                    home=home, say=lambda text: err(f"{COMMAND_NAME}: {text}")
                )
            )
        )()
    except Exception as exc:  # noqa: BLE001 - never block the uninstall
        message = f"could not restore the default web browser: {exc}"
    if message:
        err(f"{COMMAND_NAME}: {message}")


def refresh_agent_plist(
    *,
    home: Path | None = None,
    platform: str | None = None,
    print_err: Callable[[str], None] | None = None,
    program: Path | None = None,
) -> int:
    """Rewrite the LaunchAgent plist for this binary without bouncing launchd."""
    err = print_err or _print_err
    if not _is_darwin(platform):
        err(NOT_MACOS_MESSAGE)
        return 1
    root = home if home is not None else Path.home()
    plist = agent_plist_path(home=root)
    if not plist.is_file():
        err(
            f"{COMMAND_NAME}: LaunchAgent is not installed. Run: {COMMAND_NAME} install"
        )
        return 1
    binary = program if program is not None else spotty_bunny_program()
    program_argv = (
        [str(program.resolve())]
        if program is not None
        else spotty_bunny_program_arguments()
    )
    if program_argv is None or binary is None:
        err(f"{COMMAND_NAME}: could not find the spotty-bunny binary on PATH.")
        return 1
    _write_plist(plist, home=root, program_arguments=program_argv)
    err(f"{COMMAND_NAME}: refreshed LaunchAgent plist {plist}")
    err(f"{COMMAND_NAME}: binary {binary}")
    return 0


def run_agent_command(
    command: str,
    rest: Sequence[str] = (),
    **kwargs: object,
) -> int:
    """Dispatch a LaunchAgent subcommand. Extra argv is an error."""
    if command == "hotkey":
        return hotkey_command(rest)
    if command == "links":
        return links_command(rest, **kwargs)
    if rest:
        print(
            f"{COMMAND_NAME} {command}: unexpected arguments.",
            file=sys.stderr,
        )
        return 2
    if command == "doctor":
        return doctor_agent(**kwargs)
    if command == "install":
        return install_agent(**kwargs)
    if command == "status":
        return status_agent(**kwargs)
    if command == "uninstall":
        return uninstall_agent(**kwargs)
    if command == "upgrade":
        return upgrade_agent(**kwargs)
    print(UNKNOWN_COMMAND_MESSAGE.format(command=command), file=sys.stderr)
    return 2


def hotkey_command(rest: Sequence[str] = ()) -> int:
    """Show or set the ``spotty_bunny_hotkey`` chord choice in config.toml."""
    from app.config import (
        SPOTTY_BUNNY_HOTKEY_CHOICES,
        ConfigParseError,
        load_spotty_bunny_hotkey,
        save_spotty_bunny_hotkey,
    )

    if len(rest) > 1:
        print(f"{COMMAND_NAME} hotkey: unexpected arguments.", file=sys.stderr)
        return 2
    if not rest:
        try:
            print(load_spotty_bunny_hotkey())
        except ValueError as exc:
            print(f"{COMMAND_NAME} hotkey: {exc}", file=sys.stderr)
            return 2
        return 0
    choice = rest[0].strip().lower()
    try:
        save_spotty_bunny_hotkey(choice)
    except ConfigParseError as exc:
        # A corrupt config.toml is not the same failure as an invalid
        # choice; name the parse failure so the operator fixes the right
        # thing instead of re-checking their (perfectly valid) choice.
        print(f"{COMMAND_NAME} hotkey: {exc}", file=sys.stderr)
        return 2
    except ValueError:
        choices = ", ".join(SPOTTY_BUNNY_HOTKEY_CHOICES)
        print(
            f"{COMMAND_NAME} hotkey: '{rest[0]}' is not one of: {choices}.",
            file=sys.stderr,
        )
        return 2
    print(
        f"{COMMAND_NAME} hotkey: set to '{choice}'. "
        "Restart spotty-bunny (or wait for the next health check) to apply."
    )
    return 0


def spotty_bunny_program() -> Path | None:
    """Primary executable path for status display (first ProgramArguments entry)."""
    argv = spotty_bunny_program_arguments()
    if not argv:
        return None
    return Path(argv[0])


def spotty_bunny_program_arguments() -> list[str] | None:
    """Absolute argv launchd should use in ProgramArguments."""
    command = spotty_bunny_command()
    if not command:
        return None
    resolved: list[str] = []
    for index, part in enumerate(command):
        if index == 0:
            path = Path(part).expanduser()
            if path.is_absolute():
                resolved.append(str(path))
                continue
            found = shutil.which(part)
            resolved.append(found if found else str(path.resolve()))
            continue
        resolved.append(part)
    resolved.extend(build_marker_arguments(SPOTTY_BUNNY_COMPONENT))
    return resolved


def status_agent(
    *,
    home: Path | None = None,
    launchctl: LaunchctlFn | None = None,
    pid_dir: Path | None = None,
    platform: str | None = None,
    print_err: Callable[[str], None] | None = None,
    print_fn: Callable[[str], None] | None = None,
    probe_tcc: TccFn | None = None,
    program: Path | None = None,
    link_default_id: Callable[[], str | None] | None = None,
    link_run: RunFn | None = None,
) -> int:
    """Print agent, process, log, version, and TCC state. Exit 0 if healthy.

    The link handler app is reported too (a broken one prints a ``problem:``
    line), but it is optional and does not change this exit code: the service
    itself is what this command is about. ``links status`` exits 1 for it.
    """
    err = print_err or _print_err
    out = print_fn or print
    if not _is_darwin(platform):
        err(NOT_MACOS_MESSAGE)
        return 1
    root = home if home is not None else Path.home()
    plist = agent_plist_path(home=root)
    installed = plist.is_file()
    if program is not None:
        binary = program
    elif installed:
        plist_argv = _plist_program_arguments(plist)
        binary = Path(plist_argv[0]) if plist_argv else spotty_bunny_program()
    else:
        binary = spotty_bunny_program()
    loaded = is_agent_loaded(launchctl=launchctl) if installed else False
    running = spotty_bunny_is_running(pid_dir=pid_dir)
    pid_text = "none"
    if running:
        pid_text = _pid_text(pid_dir=pid_dir)
    interpreter = interpreter_for_program(binary) if binary is not None else None
    binary_ok = binary is not None and _program_launch_target_ok(Path(binary))
    tcc = _probe_tcc_for_status(
        interpreter,
        err=err,
        probe_tcc=probe_tcc,
    )
    accessibility, input_monitoring = (
        ("unknown", "unknown")
        if tcc is None
        else (
            "yes" if tcc.accessibility else "no",
            "yes" if tcc.input_monitoring else "no",
        )
    )
    stdout_path, stderr_path = _launchd_log_paths(plist)
    app_log = _spotty_bunny_log_file(None)
    out(f"running: {'yes' if running else 'no'}")
    out(f"pid: {pid_text}")
    if not installed:
        out("launchd: not installed")
    else:
        out(f"launchd: {'loaded' if loaded else 'not loaded'}")
    if binary is None:
        out("binary: none")
    elif binary_ok:
        out(f"binary: {binary}")
    else:
        out(f"binary: {binary} (missing or not executable)")
    if interpreter is None:
        out("interpreter: none")
    else:
        out(f"interpreter: {interpreter_realpath(interpreter)}")
    out(f"application_log: {app_log}")
    out(f'follow_logs: tail --follow=name --retry "{app_log}"')
    out(f'follow_logs_alt: tail -f "{app_log}"')
    out(f"launchd_stdout: {stdout_path or 'none'}")
    out(f"launchd_stderr: {stderr_path or 'none'}")
    out(f"version: {build_version()}")
    out(f"accessibility: {accessibility}")
    out(f"input_monitoring: {input_monitoring}")
    for line in _link_handler_lines(
        binary, home=root, default_id=link_default_id, run=link_run
    ):
        out(line)
    health = read_spotty_bunny_health()
    if health is None:
        out("tap: unknown")
        out("last_chord: unknown")
    else:
        out(f"tap: {health.tap}")
        out(f"reinstall_failures: {health.reinstall_failures}")
        out(f"last_event: {format_activity_timestamp(health.last_event_at)}")
        out(f"last_chord: {format_activity_timestamp(health.last_chord_at)}")
    problem = tap_problem(health) if health is not None else "tap state unknown"
    if running and health is not None and problem is not None:
        out(
            f"hint: {problem}. Run `bunnify doctor` to check Accessibility and "
            "Input Monitoring for the interpreter above and walk through the fix."
        )
    if running and problem is not None:
        healthy = False
    else:
        healthy = installed and loaded and running and binary_ok
    return 0 if healthy else 1


def uninstall_agent(
    *,
    home: Path | None = None,
    launchctl: LaunchctlFn | None = None,
    pid_dir: Path | None = None,
    link_release: Callable[[], str | None] | None = None,
    link_run: RunFn | None = None,
    platform: str | None = None,
    print_err: Callable[[str], None] | None = None,
) -> int:
    """Remove the plist, then boot out, stop leftovers, and clear the pid."""
    err = print_err or _print_err
    if not _is_darwin(platform):
        err(NOT_MACOS_MESSAGE)
        return 1
    root = home if home is not None else Path.home()
    plist = agent_plist_path(home=root)
    # Hand the default browser back first: the person may need a while to
    # answer macOS's prompt, and the bootout below can end the process that is
    # waiting for it when this runs from the menu bar.
    if handler_app_path(home=root).exists():
        _release_default(err, link_release, home=root)
    loaded = is_agent_loaded(launchctl=launchctl)
    # Unlink first so an in-process bootout cannot leave the plist behind.
    plist.unlink(missing_ok=True)
    if loaded:
        _bootout_agent(launchctl=launchctl)
    stop_spotty_bunny(pid_dir=pid_dir)
    clear_spotty_bunny_pid(pid_dir=pid_dir)
    try:
        if uninstall_handler_app(home=root, run=link_run):
            err(f"{COMMAND_NAME}: removed the link handler app")
    except OSError as exc:
        err(f"{COMMAND_NAME}: could not remove the link handler app: {exc}")
    err(f"{COMMAND_NAME}: uninstalled LaunchAgent {AGENT_LABEL}")
    return 0


def upgrade_agent(
    *,
    home: Path | None = None,
    launchctl: LaunchctlFn | None = None,
    link_run: RunFn | None = None,
    open_settings: OpenSettingsFn | None = None,
    pid_dir: Path | None = None,
    platform: str | None = None,
    print_err: Callable[[str], None] | None = None,
    probe_browser_profiles: Callable[[Path], bool | None] | None = None,
    probe_tcc: TccFn | None = None,
    program: Path | None = None,
    prompt_fn: Callable[[str], str] | None = None,
    request_tcc: TccFn | None = None,
    skip_chord_confirm: bool = False,
) -> int:
    """Rewrite the plist for the current binary, re-check TCC, and bounce."""
    err = print_err or _print_err
    if not _is_darwin(platform):
        err(NOT_MACOS_MESSAGE)
        return 1
    root = home if home is not None else Path.home()
    plist = agent_plist_path(home=root)
    if not plist.is_file():
        err(
            f"{COMMAND_NAME}: LaunchAgent is not installed. Run: {COMMAND_NAME} install"
        )
        return 1
    binary = program if program is not None else spotty_bunny_program()
    program_argv = (
        [str(program.resolve())]
        if program is not None
        else spotty_bunny_program_arguments()
    )
    if program_argv is None or binary is None:
        err(f"{COMMAND_NAME}: could not find the spotty-bunny binary on PATH.")
        return 1
    prepared = _prepare_program_launch(
        program_argv=program_argv,
        binary=binary,
        err=err,
        plist=plist,
    )
    if prepared is None:
        return 1
    program_argv, binary, interpreter = prepared
    status = _require_current_tcc(
        interpreter,
        err=err,
        open_settings=open_settings,
        probe_tcc=probe_tcc,
        prompt_fn=prompt_fn,
        request_tcc=request_tcc,
        rerun_command="upgrade",
    )
    if status is None:
        return 1
    _note_browser_profile_access(
        interpreter, err=err, probe=probe_browser_profiles, probe_tcc=probe_tcc
    )
    _write_plist(plist, home=root, program_arguments=program_argv)
    if not _reload_agent(
        plist,
        launchctl=launchctl,
        pid_dir=pid_dir,
    ):
        err(f"{COMMAND_NAME}: launchctl bootstrap failed for {plist}.")
        return 1
    record_grant(describe_interpreter(interpreter))
    err(f"{COMMAND_NAME}: refreshed LaunchAgent {AGENT_LABEL}")
    err(f"{COMMAND_NAME}: binary {binary}")
    err(f"{COMMAND_NAME}: interpreter {interpreter_realpath(interpreter)}")
    _sync_link_handler(binary, home=root, err=err, run=link_run)
    if skip_chord_confirm or _confirm_chord_works(
        plist,
        err=err,
        interpreter=interpreter,
        launchctl=launchctl,
        open_settings=open_settings,
        pid_dir=pid_dir,
        probe_tcc=probe_tcc,
        prompt_fn=prompt_fn,
    ):
        return 0
    return 1


def _bunnify_beside(binary: Path | None) -> Path | None:
    """The ``bunnify`` installed next to *binary* (both come from one package)."""
    if binary is None:
        return None
    candidate = Path(binary).parent / "bunnify"
    return candidate if candidate.is_file() else None


def _link_handler_lines(
    binary: Path | None,
    *,
    home: Path,
    default_id: Callable[[], str | None] | None,
    run: RunFn | None = None,
) -> list[str]:
    handler = handler_status(
        bunnify=_bunnify_beside(binary), home=home, default_id=default_id, run=run
    )
    if not handler.installed:
        return ["link_handler: not installed"]
    use = "default browser" if handler.is_default else "not the default browser"
    if handler.problem:
        return [
            f"link_handler: {handler.path} (broken, {use})",
            f"problem: {handler.problem}; every clicked link would fail.",
            LINKS_BROKEN_HINT,
        ]
    state = "current" if handler.current else "stale (run upgrade)"
    return [f"link_handler: {handler.path} ({state}, {use})"]


def _sync_link_handler(
    binary: Path | None,
    *,
    home: Path,
    err: Callable[[str], None],
    run: RunFn | None,
    default_id: Callable[[], str | None] | None = None,
    explicit: bool = False,
) -> bool:
    """Install or refresh the link handler app. Never fails the caller's command.

    Skipped quietly when no ``bunnify`` sits beside *binary* (said out loud when
    the person asked for the app, ``explicit``); a build failure is a warning
    because the service itself does not depend on the app.
    """
    bunnify = _bunnify_beside(binary)
    if run is None and (bunnify is not None or explicit):
        # A real install or an explicit request: remember the profile names now,
        # while a terminal can read them (the app itself cannot).
        refresh_profile_cache(profile_cache_path())
    if bunnify is None:
        if explicit:
            err(
                f"{COMMAND_NAME}: cannot find a bunnify executable next to "
                f"{binary or COMMAND_NAME}; reinstall bunnify so both come from "
                "one package."
            )
        return False
    try:
        path = install_handler_app(bunnify=bunnify, home=home, run=run)
    except (LinkHandlerError, OSError) as exc:
        err(f"{COMMAND_NAME}: warning: link handler app not installed: {exc}")
        return False
    err(f"{COMMAND_NAME}: link handler app {path}")
    if not handler_status(
        bunnify=bunnify, home=home, default_id=default_id, check_bunnify=False
    ).is_default:
        err(LINKS_DEFAULT_HINT)
    try:
        configured = load_default_browser() is not None
    except BrowserLaunchError, ValueError:
        configured = False
    if not configured:
        err(LINKS_NO_DEFAULT_WARNING)
    return True


def _bootstrap_agent(
    plist: Path, *, launchctl: LaunchctlFn | None = None, uid: int | None = None
) -> bool:
    completed = _launchctl(
        ["bootstrap", _gui_domain(uid), str(plist)],
        launchctl=launchctl,
    )
    return completed.returncode == 0


def _bootout_agent(
    *, launchctl: LaunchctlFn | None = None, uid: int | None = None
) -> None:
    _launchctl(
        ["bootout", f"{_gui_domain(uid)}/{AGENT_LABEL}"],
        launchctl=launchctl,
    )


def _expand_shell_vars(token: str, assignments: Mapping[str, str]) -> str:
    """Expand ``$HOME`` / ``$name`` / ``${name}`` with longest-name-first passes."""
    home = str(Path.home())
    values: dict[str, str] = {"HOME": home}
    for name in sorted(assignments, key=len, reverse=True):
        values[name] = _substitute_shell_vars(
            assignments[name].replace("${HOME}", home).replace("$HOME", home),
            values,
        )
    return _substitute_shell_vars(
        token.replace("${HOME}", home).replace("$HOME", home),
        values,
    )


def _gui_domain(uid: int | None = None) -> str:
    if uid is None:
        uid = os.getuid() if hasattr(os, "getuid") else 0
    return f"gui/{uid}"


def _health_from_earlier_process(
    health: SpottyBunnyHealth | None, *, running_pid: int | None
) -> bool:
    """True when *health* was written by a process other than *running_pid*."""
    return (
        health is not None
        and running_pid is not None
        and health.pid is not None
        and health.pid != running_pid
    )


def _is_darwin(platform: str | None) -> bool:
    return (sys.platform if platform is None else platform) == "darwin"


def _launchctl(
    args: Sequence[str],
    *,
    launchctl: LaunchctlFn | None = None,
) -> subprocess.CompletedProcess[str]:
    argv = ["launchctl", *args]
    runner = launchctl or subprocess.run
    try:
        return runner(
            argv,
            capture_output=True,
            check=False,
            text=True,
            timeout=LAUNCHCTL_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(argv, 1, "", str(exc))


def _launchd_log_paths(plist: Path) -> tuple[str | None, str | None]:
    if not plist.is_file():
        return None, None
    try:
        text = plist.read_text(encoding="utf-8")
    except OSError:
        return None, None
    return (
        _plist_string(text, "StandardOutPath"),
        _plist_string(text, "StandardErrorPath"),
    )


def _pid_text(*, pid_dir: Path | None) -> str:
    from app.spotty_bunny_launch import read_spotty_bunny_runtime

    runtime = read_spotty_bunny_runtime(pid_dir=pid_dir)
    if runtime is None:
        return "none"
    return str(runtime[0])


def _plist_program_arguments(plist: Path) -> list[str] | None:
    if not plist.is_file():
        return None
    try:
        text = plist.read_text(encoding="utf-8")
    except OSError:
        return None
    marker = "<key>ProgramArguments</key>"
    start = text.find(marker)
    if start < 0:
        return None
    chunk = text[start:]
    array_start = chunk.find("<array>")
    array_end = chunk.find("</array>")
    if array_start < 0 or array_end < 0 or array_end <= array_start:
        return None
    body = chunk[array_start + len("<array>") : array_end]
    args: list[str] = []
    while True:
        open_tag = body.find("<string>")
        if open_tag < 0:
            break
        close_tag = body.find("</string>", open_tag)
        if close_tag < 0:
            break
        args.append(body[open_tag + len("<string>") : close_tag])
        body = body[close_tag + len("</string>") :]
    return args or None


def _prepare_program_launch(
    *,
    program_argv: list[str],
    binary: Path,
    err: Callable[[str], None],
    plist: Path | None,
) -> tuple[list[str], Path, Path] | None:
    launch_binary = Path(program_argv[0])
    if not _program_launch_target_ok(launch_binary):
        err(
            f"{COMMAND_NAME}: binary missing or not executable: "
            f"{launch_binary.expanduser()}"
        )
        return None
    interpreter = interpreter_for_program(launch_binary)
    if plist is not None and plist.is_file():
        old_argv = _plist_program_arguments(plist)
        if old_argv:
            old_interp = interpreter_realpath(
                interpreter_for_program(Path(old_argv[0]))
            )
            new_interp = interpreter_realpath(interpreter)
            if old_interp != new_interp:
                err(
                    f"{COMMAND_NAME}: Python interpreter changed "
                    f"({old_interp} → {new_interp})."
                )
                err(
                    f"{COMMAND_NAME}: {new_interp} needs its own "
                    f"{ACCESSIBILITY_PANE} and Input Monitoring grants; they are "
                    "checked next."
                )
    return program_argv, binary, interpreter


def _program_launch_target_ok(path: Path) -> bool:
    try:
        resolved = path.expanduser().resolve(strict=False)
    except OSError:
        return False
    return resolved.is_file() and os.access(resolved, os.X_OK)


def _plist_string(text: str, key: str) -> str | None:
    marker = f"<key>{key}</key>"
    start = text.find(marker)
    if start < 0:
        return None
    chunk = text[start:]
    open_tag = chunk.find("<string>")
    close_tag = chunk.find("</string>")
    if open_tag < 0 or close_tag < 0 or close_tag <= open_tag:
        return None
    return chunk[open_tag + len("<string>") : close_tag]


def _print_err(message: str) -> None:
    print(message, file=sys.stderr)


def _confirm_chord_works(
    plist: Path,
    *,
    err: Callable[[str], None],
    interpreter: Path,
    launchctl: LaunchctlFn | None,
    open_settings: OpenSettingsFn | None,
    pid_dir: Path | None,
    probe_tcc: TccFn | None,
    prompt_fn: Callable[[str], str] | None,
) -> bool:
    """Prompt until the user confirms the chord works, re-checking TCC on a no."""
    ask = prompt_fn or input
    probe = probe_tcc or _probe_tcc
    if not _is_interactive():
        err(POST_INSTALL_HINT)
        return True
    while True:
        err(POST_INSTALL_HINT)
        try:
            answer = ask(CHORD_TEST_PROMPT)
        except EOFError, KeyboardInterrupt:
            return False
        if answer.strip().lower() in {"y", "yes"}:
            return True
        try:
            status = probe(interpreter)
        except ImportError:
            err(MACOS_EXTRA_HINT)
            return False
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            err(f"{COMMAND_NAME}: could not verify TCC for {interpreter}: {exc}")
            return False
        if not status.ok:
            err(TCC_INSTRUCTIONS)
            if (
                _guide_tcc(
                    interpreter,
                    status,
                    err=err,
                    open_settings=open_settings,
                    probe=probe,
                    prompt_fn=prompt_fn,
                )
                is None
            ):
                return False
        err(CHORD_RETRY_HINT)
        if not _reload_agent(plist, launchctl=launchctl, pid_dir=pid_dir):
            err(f"{COMMAND_NAME}: could not restart the LaunchAgent.")
            return False


def _browser_profiles_lines(interpreter: Path, *, configured: bool) -> list[str]:
    """Explain the Full Disk Access gap for the browsers' profile lists."""
    executable = os.path.realpath(interpreter)
    level = "problem" if configured else "hint"
    return [
        f"{level}: macOS blocks this interpreter from reading the Edge/Chrome "
        "profile list, so shortcuts that open in a specific profile fail with "
        "“Operation not permitted”.",
        "Add this executable (the real python, not Python.app) under System "
        f"Settings → Privacy & Security → Full Disk Access: {executable}",
        f"Open the pane: open {shlex.quote(FULL_DISK_ACCESS_URL)}; reveal the file: "
        f"open -R {shlex.quote(executable)}",
        f"Then restart the agent: {COMMAND_NAME} upgrade",
    ]


def _probe_configured_browser_profiles(interpreter: Path) -> bool | None:
    """The real probe, limited to the browser the configured default uses."""
    return _probe_browser_profiles(interpreter, browser=_default_profile_browser())


def _check_browser_profiles(
    interpreter: Path,
    *,
    probe: Callable[[Path], bool | None] | None,
    probe_tcc: TccFn | None,
) -> str | None:
    """``yes``/``no``/``n/a``/``unknown``, or ``None`` when not probed.

    Like the TCC probe it starts a launchd job, so it only runs for real when
    the caller did not inject a TCC probe (tests and dry runs stay offline).
    """
    if probe is None and probe_tcc is not None:
        return None
    run = probe if probe is not None else _probe_configured_browser_profiles
    try:
        state = run(interpreter)
    except OSError, subprocess.SubprocessError, ValueError:
        return "unknown"
    return "n/a" if state is None else ("yes" if state else "no")


def _check_hid_idle(
    probe: Callable[[], float | None] | None,
    probe_tcc: TccFn | None,
) -> float | None:
    """HID idle seconds, or ``None`` when not probed.

    Tests inject a TCC probe and stay offline, matching the browser-profile
    check: a real HID read only runs when neither probe is injected.
    """
    if probe is None and probe_tcc is not None:
        return None
    run = probe if probe is not None else _probe_hid_idle_seconds
    try:
        return run()
    except OSError:
        return None


def _default_profile_browser() -> str | None:
    """The browser the configured default profile lives in, if it can be told.

    The default's own ``default_browser``, else the system default browser when
    that is Edge or Chrome; ``None`` (check both) when neither is known.
    """
    from app.browser_default import load_default_browser
    from app.browser_launch import (
        BrowserLaunchError,
        browser_from_identifier,
        detect_default_browser_id,
    )

    try:
        spec = load_default_browser()
    except BrowserLaunchError, OSError, ValueError:
        return None
    if spec is None:
        return None
    if spec.app is not None:
        return spec.app
    return browser_from_identifier(detect_default_browser_id())


def _default_profile_configured() -> bool:
    """True when ``config.toml`` pins a default browser profile."""
    from app.browser_default import load_default_browser
    from app.browser_launch import (
        BrowserLaunchError,
    )

    try:
        spec = load_default_browser()
    except BrowserLaunchError, OSError, ValueError:
        return False
    return spec is not None and spec.profile is not None


def _note_browser_profile_access(
    interpreter: Path,
    *,
    err: Callable[[str], None],
    probe: Callable[[Path], bool | None] | None,
    probe_tcc: TccFn | None,
) -> None:
    """Warn (never block) when the default profile cannot be read at runtime."""
    if not _default_profile_configured():
        return
    if _check_browser_profiles(interpreter, probe=probe, probe_tcc=probe_tcc) != "no":
        return
    for line in _browser_profiles_lines(interpreter, configured=True):
        err(f"{COMMAND_NAME}: {line}")


def warn_if_browser_profiles_blocked(
    *,
    print_err: Callable[[str], None] | None = None,
    probe_browser_profiles: Callable[[Path], bool | None] | None = None,
) -> None:
    """Non-blocking: warn when the installed agent cannot read the default profile.

    For callers that save a default profile after the agent was installed (the
    install-time check cannot see a default that does not exist yet). Does
    nothing off macOS, without an installed agent, or without a configured
    default profile.
    """
    if sys.platform != "darwin" or not is_agent_installed():
        return
    # The installed plist names the program the agent actually runs; a newer
    # wrapper on PATH may have a different interpreter (as in doctor_agent).
    plist_argv = _plist_program_arguments(agent_plist_path())
    binary = Path(plist_argv[0]) if plist_argv else spotty_bunny_program()
    if binary is None:
        return
    _note_browser_profile_access(
        interpreter_for_program(binary),
        err=print_err or _print_err,
        probe=probe_browser_profiles,
        probe_tcc=None,
    )


def _probe_hid_idle_seconds() -> float | None:
    """Seconds since the last HID keyboard event, or ``None`` when unavailable."""
    try:
        quartz = importlib.import_module("Quartz")
    except ImportError:
        return None
    from app.spotty_bunny_tap_health import keyboard_idle_seconds

    return keyboard_idle_seconds(
        lambda event_type: quartz.CGEventSourceSecondsSinceLastEventType(
            quartz.kCGEventSourceStateHIDSystemState, event_type
        ),
        (
            int(quartz.kCGEventFlagsChanged),
            int(quartz.kCGEventKeyDown),
            int(quartz.kCGEventKeyUp),
        ),
    )


def _probe_tcc(interpreter: Path) -> TccStatus:
    return _run_tcc_probe(interpreter, prompt=False)


def _request_tcc(interpreter: Path) -> TccStatus:
    return _run_tcc_probe(interpreter, prompt=True)


def _fix_tcc_from_doctor(
    interpreter: Path,
    *,
    current: InterpreterIdentity,
    installed: bool,
    launchctl: LaunchctlFn | None,
    open_settings: OpenSettingsFn | None,
    out: Callable[[str], None],
    pid_dir: Path | None,
    plist: Path,
    probe_tcc: TccFn | None,
    prompt_fn: Callable[[str], str] | None,
    request_tcc: TccFn | None,
    stale_plist: bool,
) -> int:
    ask = prompt_fn or input
    out("")
    try:
        answer = ask(TCC_FIX_PROMPT)
    except EOFError, KeyboardInterrupt:
        return 1
    if answer.strip().lower() in {"n", "no"}:
        return 1
    follow_up = "upgrade" if installed else "install"
    if (
        _require_current_tcc(
            interpreter,
            err=out,
            open_settings=open_settings,
            probe_tcc=probe_tcc,
            prompt_fn=prompt_fn,
            request_tcc=request_tcc,
            rerun_command=follow_up,
        )
        is None
    ):
        return 1
    record_grant(current)
    if not installed or stale_plist:
        out(
            f"{COMMAND_NAME}: ✓ permissions granted. "
            f"Now run: {COMMAND_NAME} {follow_up}"
        )
        return 1
    if not _reload_agent(plist, launchctl=launchctl, pid_dir=pid_dir):
        out(f"problem: could not restart the LaunchAgent {AGENT_LABEL}.")
        return 1
    out(f"{COMMAND_NAME}: ✓ permissions granted; restarted spotty-bunny.")
    return (
        0
        if _confirm_chord_works(
            plist,
            err=out,
            interpreter=interpreter,
            launchctl=launchctl,
            open_settings=open_settings,
            pid_dir=pid_dir,
            probe_tcc=probe_tcc,
            prompt_fn=prompt_fn,
        )
        else 1
    )


def _guide_tcc(
    interpreter: Path,
    status: TccStatus,
    *,
    err: Callable[[str], None],
    open_settings: OpenSettingsFn | None,
    probe: TccFn,
    prompt_fn: Callable[[str], str] | None,
) -> TccStatus | None:
    """Open each missing permission's pane in turn and re-check until granted."""
    ask = prompt_fn or input
    opener = open_settings or _open_settings
    bundle = app_bundle_path(describe_interpreter(interpreter)) or str(interpreter)
    total = len(TCC_PERMISSIONS)
    while not status.ok:
        step, (attribute, pane, url) = next(
            (index, permission)
            for index, permission in enumerate(TCC_PERMISSIONS, start=1)
            if not getattr(status, permission[0])
        )
        err(f"{COMMAND_NAME}: step {step}/{total}: switch on “Python” under {pane}.")
        err(
            "  If an old “Python” entry is already on, remove it with − first: "
            "after a Python upgrade it no longer matches."
        )
        err("  If “Python” is not listed, click +, press ⌘⇧G, paste this path,")
        err(f"  and click Open: {bundle}")
        try:
            if ask(TCC_GUIDE_OPEN_PROMPT.format(pane=pane)).strip().lower() not in {
                "n",
                "no",
            } and not opener(url):
                err(
                    f"{COMMAND_NAME}: could not open System Settings; open "
                    f"Privacy & Security → {pane} manually."
                )
            ask(TCC_GUIDE_DONE_PROMPT.format(pane=pane))
        except EOFError, KeyboardInterrupt:
            return None
        try:
            status = probe(interpreter)
        except ImportError:
            err(MACOS_EXTRA_HINT)
            return None
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            err(f"{COMMAND_NAME}: could not verify TCC for {interpreter}: {exc}")
            return None
        if getattr(status, attribute):
            err(f"{COMMAND_NAME}: ✓ {pane} is on.")
        else:
            err(f"{COMMAND_NAME}: {pane} is still off for Python; let's retry.")
    return status


def _is_interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _open_settings(url: str) -> bool:
    try:
        completed = subprocess.run(
            ["open", url],
            capture_output=True,
            check=False,
            timeout=SETTINGS_OPEN_TIMEOUT_S,
        )
    except OSError, subprocess.SubprocessError:
        return False
    return completed.returncode == 0


def _probe_exit_code(target: str, *, launchctl: LaunchctlFn | None) -> int | None:
    """The probe job's exit code once launchd reports it has exited, else None."""
    completed = _launchctl(["print", target], launchctl=launchctl)
    if completed.returncode != 0:
        return None
    match = re.search(r"last exit code = (-?\d+)", completed.stdout)
    return int(match.group(1)) if match else None


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _require_current_tcc(
    interpreter: Path,
    *,
    err: Callable[[str], None],
    open_settings: OpenSettingsFn | None = None,
    probe_tcc: TccFn | None,
    prompt_fn: Callable[[str], str] | None = None,
    request_tcc: TccFn | None,
    rerun_command: str = "install",
) -> TccStatus | None:
    probe = probe_tcc or _probe_tcc
    request = request_tcc or _request_tcc
    try:
        status = probe(interpreter)
        if not status.ok:
            request(interpreter)
            status = probe(interpreter)
    except ImportError:
        err(MACOS_EXTRA_HINT)
        return None
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        err(f"{COMMAND_NAME}: could not verify TCC for {interpreter}: {exc}")
        return None
    if status.ok:
        return status
    err(TCC_INSTRUCTIONS)
    err(f"{COMMAND_NAME}: interpreter {interpreter}")
    err(
        f"{COMMAND_NAME}: accessibility="
        f"{'yes' if status.accessibility else 'no'} "
        f"input_monitoring={'yes' if status.input_monitoring else 'no'}"
    )
    if not _is_interactive():
        err(
            f"Switch “Python” on in both panes, then re-run: "
            f"{COMMAND_NAME} {rerun_command}"
        )
        return None
    return _guide_tcc(
        interpreter,
        status,
        err=err,
        open_settings=open_settings,
        probe=probe,
        prompt_fn=prompt_fn,
    )


def _reload_agent(
    plist: Path,
    *,
    launchctl: LaunchctlFn | None = None,
    pid_dir: Path | None = None,
) -> bool:
    """Boot out, stop stale overlays, and bootstrap the LaunchAgent."""
    _bootout_agent(launchctl=launchctl)
    stop_spotty_bunny(pid_dir=pid_dir)
    clear_spotty_bunny_pid(pid_dir=pid_dir)
    if _bootstrap_agent(plist, launchctl=launchctl):
        return True
    _bootout_agent(launchctl=launchctl)
    return _bootstrap_agent(plist, launchctl=launchctl)


def _run_tcc_probe(
    interpreter: Path,
    *,
    launchctl: LaunchctlFn | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    prompt: bool,
    sleep: Callable[[float], None] = time.sleep,
    timeout_s: float = TCC_PROBE_TIMEOUT_S,
) -> TccStatus:
    """Probe (or request) the grants of *interpreter* as launchd would run it."""
    payload = _run_launchd_probe(
        interpreter,
        _TCC_PROBE,
        argument="1" if prompt else "0",
        launchctl=launchctl,
        monotonic=monotonic,
        sleep=sleep,
        timeout_s=timeout_s,
    )
    if isinstance(payload, dict) and payload.get("error") == "pyobjc":
        raise ImportError("PyObjC is required to probe TCC")
    try:
        return TccStatus(
            accessibility=bool(payload["accessibility"]),
            input_monitoring=bool(payload["input_monitoring"]),
        )
    except (KeyError, TypeError) as exc:
        raise OSError(f"tcc probe returned invalid JSON: {exc}") from exc


def _probe_browser_profiles(
    interpreter: Path,
    *,
    browser: str | None = None,
    launchctl: LaunchctlFn | None = None,
) -> bool | None:
    """Can *interpreter*, run by launchd, read the browser's profile list?

    ``browser`` (``edge``/``chrome``) limits the check to the browser the
    configured default uses, so a denial in an unrelated browser is not blamed
    on it; ``None`` checks both. ``True`` when it can read, ``False`` when macOS
    blocks it (Full Disk Access is missing for that executable), ``None`` when
    there is no Edge/Chrome profile data to read.
    """
    payload = _run_launchd_probe(
        interpreter,
        _PROFILES_PROBE,
        argument=browser if browser in ("edge", "chrome") else "all",
        launchctl=launchctl,
    )
    value = payload.get("browser_profiles") if isinstance(payload, dict) else None
    return value if isinstance(value, bool) else None


def _run_launchd_probe(
    interpreter: Path,
    script: str,
    *,
    argument: str,
    launchctl: LaunchctlFn | None = None,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    timeout_s: float = TCC_PROBE_TIMEOUT_S,
) -> dict[str, object]:
    """Run *script* with *interpreter* as a short-lived launchd job; its JSON.

    A child of the terminal inherits the terminal app as its TCC responsible
    process, so probing it directly reports the terminal's grants. A launchd
    job is its own responsible process, exactly like the LaunchAgent, and TCC
    attributes access to the executable launchd starts (the venv ``python``),
    not to a ``Python.app`` it may hand off to.
    """
    label = f"{TCC_PROBE_LABEL}.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    with tempfile.TemporaryDirectory(prefix="spotty-bunny-tcc-") as tmp:
        directory = Path(tmp)
        output = directory / "probe.json"
        errors = directory / "probe.err"
        plist = directory / f"{label}.plist"
        plist.write_text(
            _PROBE_PLIST_TEMPLATE.replace(
                "__PROGRAM_ARGUMENTS__",
                "\n".join(
                    f"    <string>{escape(arg)}</string>"
                    for arg in (
                        str(interpreter),
                        "-c",
                        script,
                        argument,
                        str(output),
                    )
                ),
            )
            .replace("__LABEL__", label)
            .replace("__STDERR__", escape(str(errors))),
            encoding="utf-8",
        )
        domain = _gui_domain()
        target = f"{domain}/{label}"
        started = _launchctl(["bootstrap", domain, str(plist)], launchctl=launchctl)
        if started.returncode != 0:
            raise OSError(
                f"launchctl could not start the TCC probe in {domain}; run this "
                "from a terminal in your logged-in macOS desktop session (not "
                "over SSH): " + (started.stderr.strip() or f"exit {started.returncode}")
            )
        try:
            deadline = monotonic() + timeout_s
            while not output.is_file():
                exit_code = _probe_exit_code(target, launchctl=launchctl)
                if exit_code is not None and not output.is_file():
                    detail = _read_text(errors).strip()
                    raise OSError(
                        f"tcc probe exited with code {exit_code} without reporting"
                        + (f": {detail}" if detail else "")
                    )
                if monotonic() >= deadline:
                    detail = _read_text(errors).strip()
                    raise OSError(
                        f"tcc probe did not report within {timeout_s:g}s"
                        + (f": {detail}" if detail else "")
                    )
                sleep(TCC_PROBE_POLL_S)
            raw = _read_text(output)
        finally:
            _launchctl(["bootout", target], launchctl=launchctl)
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise OSError(f"tcc probe returned invalid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise OSError("tcc probe returned invalid JSON: expected an object")
    return payload


def _running_agent_pid() -> int | None:
    from app.spotty_bunny_launch import read_spotty_bunny_runtime

    if not spotty_bunny_is_running():
        return None
    runtime = read_spotty_bunny_runtime()
    return runtime[0] if runtime is not None else None


def _probe_tcc_for_status(
    interpreter: Path | None,
    *,
    err: Callable[[str], None],
    probe_tcc: TccFn | None,
) -> TccStatus | None:
    """Grants for *interpreter*, or None when they could not be determined."""
    if interpreter is None:
        return TccStatus(False, False)
    try:
        return (probe_tcc or _probe_tcc)(interpreter)
    except ImportError:
        err(MACOS_EXTRA_HINT)
        return TccStatus(False, False)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        err(f"{COMMAND_NAME}: could not verify TCC for {interpreter}: {exc}")
        return None


def _secure_input_blocks_silent_check(
    probe_tcc: TccFn | None,
    probe_secure_input: Callable[[], bool] | None,
) -> bool:
    """Skip the silent-tap check while Secure Input hides keys from the tap.

    Tests inject a TCC probe and stay offline, matching the HID idle check.
    ``probe_secure_input`` lets a test exercise the Secure Input skip without
    calling Carbon.
    """
    if probe_secure_input is not None:
        return bool(probe_secure_input())
    if probe_tcc is not None:
        return False
    from app.spotty_bunny_tap_health import secure_event_input_enabled

    return secure_event_input_enabled()


def _shell_exec_python_from_wrapper(raw: str) -> Path | None:
    """Return the python path from a bash ``exec`` line, ignoring comments."""
    assignments: dict[str, str] = {}
    assign_pattern = re.compile(
        r"^(?P<name>[A-Za-z_][A-Za-z0-9_]*)=(?P<value>[\"']?)(?P<body>[^\"'\n]*)(?P=value)$"
    )
    pattern = re.compile(
        r"^exec\s+(?:\"|\')?(?P<python>[^\"'\n]+?/bin/python(?:3(?:\.\d+)?)?)",
    )
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        assign = assign_pattern.match(stripped)
        if assign is not None:
            assignments[assign.group("name")] = assign.group("body")
            continue
        match = pattern.match(stripped)
        if match is None:
            continue
        token = match.group("python").strip("\"'")
        expanded = _expand_shell_vars(token, assignments)
        # Prefer a partially expanded exec path over falling through to the
        # shebang shell (which misleads TCC probing).
        return Path(expanded).expanduser()
    return None


def _substitute_shell_vars(text: str, values: Mapping[str, str]) -> str:
    """Replace ``$name`` / ``${name}`` until stable (longest names first)."""
    expanded = text
    for _ in range(len(values) + 2):
        previous = expanded
        for name in sorted(values, key=len, reverse=True):
            value = values[name]
            expanded = expanded.replace(f"${{{name}}}", value).replace(
                f"${name}", value
            )
        if expanded == previous:
            break
    return expanded


def _write_plist(plist: Path, *, home: Path, program_arguments: Sequence[str]) -> None:
    plist.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(
        plist, format_agent_plist(home=home, program_arguments=program_arguments)
    )


_PLIST_TEMPLATE = """\
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.thehcma.bunnify.spotty-bunny</string>

  <key>ProgramArguments</key>
  <array>
__PROGRAM_ARGUMENTS__
  </array>

  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>__LAUNCHD_PATH__</string>
  </dict>

  <key>KeepAlive</key>
  <true/>
  <key>RunAtLoad</key>
  <true/>

  <key>StandardErrorPath</key>
  <string>__HOME__/Library/Logs/bunnify.spotty-bunny.err.log</string>
  <key>StandardOutPath</key>
  <string>__HOME__/Library/Logs/bunnify.spotty-bunny.out.log</string>
</dict>
</plist>
"""

_PROBE_PLIST_TEMPLATE = """\
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>__LABEL__</string>

  <key>ProgramArguments</key>
  <array>
__PROGRAM_ARGUMENTS__
  </array>

  <key>RunAtLoad</key>
  <true/>

  <key>StandardErrorPath</key>
  <string>__STDERR__</string>
</dict>
</plist>
"""

_PROFILES_PROBE = r"""
import json
import os
import sys

bases = {
    "edge": "~/Library/Application Support/Microsoft Edge",
    "chrome": "~/Library/Application Support/Google/Chrome",
}
# argv[1] names one browser to check (the one the configured default uses);
# anything else checks both.
wanted = sys.argv[1] if sys.argv[1] in bases else None
blocked = readable = False
for name, base in bases.items():
    if wanted is not None and name != wanted:
        continue
    path = os.path.join(os.path.expanduser(base), "Local State")
    try:
        with open(path, "rb") as handle:
            handle.read(1)
    except FileNotFoundError:
        continue
    except PermissionError as error:
        if error.errno == 1:  # EPERM: macOS privacy (TCC) denial
            blocked = True
        # EACCES is an ordinary file-mode problem, not fixed by Full Disk Access.
    except OSError:
        continue  # not a privacy denial (e.g. a directory): say nothing
    else:
        readable = True
state = False if blocked else (True if readable else None)
with open(sys.argv[2] + ".tmp", "w", encoding="utf-8") as handle:
    json.dump({"browser_profiles": state}, handle)
os.replace(sys.argv[2] + ".tmp", sys.argv[2])
"""

_TCC_PROBE = r"""
import json
import os
import sys


def report(payload):
    temp = sys.argv[2] + ".tmp"
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
    os.replace(temp, sys.argv[2])


try:
    from ApplicationServices import AXIsProcessTrusted, AXIsProcessTrustedWithOptions
    from Foundation import NSDictionary
    from Quartz import CGPreflightListenEventAccess, CGRequestListenEventAccess
except ImportError:
    report({"error": "pyobjc"})
    raise SystemExit(2)

if sys.argv[1] == "1":
    AXIsProcessTrustedWithOptions(
        NSDictionary.dictionaryWithObject_forKey_(True, "AXTrustedCheckOptionPrompt")
    )
    CGRequestListenEventAccess()
report(
    {
        "accessibility": bool(AXIsProcessTrusted()),
        "input_monitoring": bool(CGPreflightListenEventAccess()),
    }
)
"""
