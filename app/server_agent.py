"""Bunnify server macOS LaunchAgent (install, uninstall, status, upgrade)."""

from __future__ import annotations

import argparse
import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from html import unescape
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse
from xml.sax.saxutils import escape

from app.atomic_write import write_text_atomic
from app.client import HealthStatus, check_health, fetch_health
from app.config import run_dir
from app.local_server import port_is_free, stop_local_server
from app.process_marker import SERVER_COMPONENT, build_marker_arguments
from app.version import build_version

AGENT_COMMANDS = frozenset({"install", "status", "uninstall", "upgrade"})
AGENT_LABEL = "com.thehcma.bunnify"
AGENT_PLIST_NAME = f"{AGENT_LABEL}.plist"
COMMAND_NAME = "bunnify-server"
PROGRAM_ENV_VAR = "BUNNIFY_SERVER_PROGRAM"
PROGRAM_AUTO = "auto"
_PINNED_KEY = "BunnifyProgramPinned"
DEFAULT_PORT = 8000
HEALTH_TIMEOUT_S = 60.0
LAUNCHCTL_TIMEOUT_S = 10
NOT_MACOS_MESSAGE = f"{COMMAND_NAME}: this command is only available on macOS."
UNKNOWN_COMMAND_MESSAGE = (
    f"{COMMAND_NAME}: unknown command '{{command}}'. "
    "Use install, uninstall, status, or upgrade; "
    "or run without a subcommand to start the managed server."
)

LaunchctlFn = Callable[..., subprocess.CompletedProcess[str]]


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


def format_agent_plist(
    *, home: Path, program_arguments: Sequence[str], pinned: bool = False
) -> str:
    """Return the LaunchAgent plist for *program_arguments* and *home*.

    ``pinned`` records that the program was chosen deliberately
    (``BUNNIFY_SERVER_PROGRAM``), so a later upgrade keeps it.
    """
    args_xml = "\n".join(
        f"    <string>{escape(arg)}</string>" for arg in program_arguments
    )
    # This plist only ever runs on macOS; as_posix() keeps __HOME__ in
    # forward-slash form regardless of the host OS running this function
    # (e.g. under test on Windows), matching the template's hardcoded
    # "__HOME__/Library/Logs/..." paths.
    pin_xml = f"  <key>{_PINNED_KEY}</key>\n  <true/>\n\n" if pinned else ""
    # One pass over the template: a value that itself contains a placeholder
    # token (a program path or home directory with ``__HOME__`` in it) must
    # come out unchanged, so no value is ever substituted into another.
    values = {
        "__PINNED__": pin_xml,
        "__HOME__": escape(home.as_posix()),
        "__PROGRAM_ARGUMENTS__": args_xml,
    }
    return re.sub(
        "|".join(values), lambda match: values[match.group(0)], _PLIST_TEMPLATE
    )


def install_agent(
    *,
    bookmarks: Path | None = None,
    home: Path | None = None,
    launchctl: LaunchctlFn | None = None,
    pid_dir: Path | None = None,
    platform: str | None = None,
    port: int = DEFAULT_PORT,
    print_err: Callable[[str], None] | None = None,
    program: Path | Sequence[str] | None = None,
    timeout_s: float = HEALTH_TIMEOUT_S,
) -> int:
    """Write the LaunchAgent, bootstrap it, and wait until /health succeeds."""
    err = print_err or _print_err
    if not _is_darwin(platform):
        err(NOT_MACOS_MESSAGE)
        return 1
    if not 1 <= port <= 65535:
        err(f"{COMMAND_NAME}: port must be between 1 and 65535")
        return 1
    root = home if home is not None else Path.home()
    program_argv, pinned = _choose_program(
        program, plist=agent_plist_path(home=root), err=err
    )
    if program_argv is None:
        err(f"{COMMAND_NAME}: could not find the bunnify-server binary on PATH.")
        return 1
    launch_binary = Path(program_argv[0])
    if not _program_launch_target_ok(launch_binary):
        err(
            f"{COMMAND_NAME}: binary missing or not executable: "
            f"{launch_binary.expanduser()}"
        )
        return 1
    agent_pid_dir = pid_dir if pid_dir is not None else launchd_pid_dir()
    agent_pid_dir.mkdir(parents=True, exist_ok=True)
    argv = [
        *program_argv,
        *build_marker_arguments(SERVER_COMPONENT),
        "--foreground",
        "--noninteractive",
        "--port",
        str(port),
        "--pid-dir",
        str(agent_pid_dir),
    ]
    if bookmarks is not None:
        argv.extend(["--bookmarks", str(bookmarks.expanduser().resolve())])
    base_url = f"http://127.0.0.1:{port}"
    if (
        not port_is_free(port)
        and check_health(base_url)
        and not _port_served_by_pid_dir(port, agent_pid_dir)
        and not _port_served_by_pid_dir(port, run_dir())
    ):
        err(
            f"{COMMAND_NAME}: port {port} is held by another Bunnify server "
            f"(not managed under {run_dir()} or {agent_pid_dir})."
        )
        return 1
    # Stop a non-launchd managed server that may still hold the port.
    try:
        stop_local_server(run_dir(), port=port, port_timeout_s=5)
    except OSError, RuntimeError, ValueError:
        pass
    if _port_served_by_pid_dir(port, agent_pid_dir):
        try:
            stop_local_server(agent_pid_dir, port=port, port_timeout_s=5)
        except OSError, RuntimeError, ValueError:
            pass
    plist = agent_plist_path(home=root)
    # Preserve a previously-working plist (upgrade case) so a failed
    # reload/health-wait can restore it instead of leaving the agent fully
    # uninstalled -- see _rollback_failed_install.
    previous_plist_bytes = plist.read_bytes() if plist.is_file() else None
    _write_plist(plist, home=root, program_arguments=argv, pinned=pinned)
    if not _reload_agent(plist, launchctl=launchctl, pid_dir=agent_pid_dir):
        restored = _rollback_failed_install(
            plist,
            launchctl=launchctl,
            pid_dir=agent_pid_dir,
            port=port,
            previous_plist_bytes=previous_plist_bytes,
        )
        # Callers (e.g. app.cli's setup/restart-on-mismatch flows) surface the
        # *last* captured message as the reported error, so keep the root
        # cause last and the restore/removal note first.
        err(f"{COMMAND_NAME}: {_rollback_outcome_message(restored, plist)}")
        err(f"{COMMAND_NAME}: launchctl bootstrap failed for {plist}.")
        return 1
    if not _wait_for_managed_health(
        base_url,
        pid_dir=agent_pid_dir,
        port=port,
        timeout_s=timeout_s,
    ):
        restored = _rollback_failed_install(
            plist,
            launchctl=launchctl,
            pid_dir=agent_pid_dir,
            port=port,
            previous_plist_bytes=previous_plist_bytes,
        )
        err(f"{COMMAND_NAME}: {_rollback_outcome_message(restored, plist)}")
        err(f"{COMMAND_NAME}: server at {base_url} did not become healthy.")
        return 1
    err(f"{COMMAND_NAME}: installed LaunchAgent {AGENT_LABEL}")
    err(f"{COMMAND_NAME}: plist {plist}")
    err(f"{COMMAND_NAME}: listening at {base_url}")
    return 0


def is_agent_installed(*, home: Path | None = None) -> bool:
    """True when the LaunchAgent plist is present under *home*."""
    return agent_plist_path(home=home).is_file()


def is_agent_loaded(
    *,
    launchctl: LaunchctlFn | None = None,
    uid: int | None = None,
) -> bool:
    """True when launchd has the server agent in the gui domain."""
    completed = _launchctl(
        ["print", f"{_gui_domain(uid)}/{AGENT_LABEL}"],
        launchctl=launchctl,
    )
    return completed.returncode == 0


def launchd_pid_dir(*, environ: dict[str, str] | None = None) -> Path:
    """PID/port directory used by the LaunchAgent-managed server."""
    return run_dir(environ=environ) / "launchd"


def run_agent_command(
    command: str,
    rest: Sequence[str] = (),
    **kwargs: object,
) -> int:
    """Dispatch a LaunchAgent subcommand."""
    if command == "install":
        try:
            options = _parse_install_args(rest)
        except ValueError as exc:
            print(f"{COMMAND_NAME} install: {exc}", file=sys.stderr)
            return 2
        return install_agent(
            bookmarks=options.bookmarks,
            port=options.port,
            **kwargs,
        )
    if rest:
        print(
            f"{COMMAND_NAME} {command}: unexpected arguments.",
            file=sys.stderr,
        )
        return 2
    if command == "status":
        return status_agent(**kwargs)
    if command == "uninstall":
        return uninstall_agent(**kwargs)
    if command == "upgrade":
        return upgrade_agent(**kwargs)
    print(UNKNOWN_COMMAND_MESSAGE.format(command=command), file=sys.stderr)
    return 2


@dataclass(frozen=True)
class ServerOrigin:
    """Where the managed server LaunchAgent runs its code from."""

    kind: Literal["pipx", "checkout", "other"]
    program: str
    plist: str
    root: str | None = None
    port: int = DEFAULT_PORT
    pinned: bool = False
    pid_dir: str | None = None

    def describe(self) -> str:
        """One line for the About panel, its diagnostics and the upgrade hint."""
        if self.kind == "checkout":
            return f"source checkout {self.root} ({self.program})"
        if self.kind == "pipx":
            return f"pipx install ({self.program})"
        return self.program


def describe_server_origin(*, home: Path | None = None) -> ServerOrigin | None:
    """Classify the installed server LaunchAgent's program, or ``None``.

    The plist's first ``ProgramArguments`` entry is resolved through symlinks:
    a path inside a pipx venv is the pipx install, one inside a directory with
    this project's ``pyproject.toml`` and ``app`` package is a source checkout,
    anything else is reported as is.
    """
    plist = agent_plist_path(home=home)
    argv = _plist_program_arguments(plist)
    if not argv:
        return None
    program = argv[0]
    port = _port_from_argv(argv) or DEFAULT_PORT
    pinned = _plist_program_pinned(plist)
    recorded_pid_dir = _pid_dir_from_argv(argv)
    pid_dir = str(recorded_pid_dir) if recorded_pid_dir is not None else None
    try:
        resolved = Path(program).resolve(strict=False)
    except OSError, RuntimeError:
        resolved = Path(program)
    if _in_pipx_venv(resolved):
        return ServerOrigin(
            "pipx", program, str(plist), port=port, pinned=pinned, pid_dir=pid_dir
        )
    for parent in list(resolved.parents)[:4]:
        if _is_bunnify_checkout(parent):
            return ServerOrigin(
                "checkout",
                program,
                str(plist),
                str(parent),
                port=port,
                pinned=pinned,
                pid_dir=pid_dir,
            )
    return ServerOrigin(
        "other", program, str(plist), port=port, pinned=pinned, pid_dir=pid_dir
    )


def _is_bunnify_checkout(root: Path) -> bool:
    """Whether *root* is Bunnify's own source tree, not any project with ``app``."""
    if not (root / "app").is_dir():
        return False
    try:
        with (root / "pyproject.toml").open("rb") as handle:
            project = tomllib.load(handle).get("project")
    except OSError, tomllib.TOMLDecodeError:
        return False
    name = project.get("name") if isinstance(project, dict) else None
    return isinstance(name, str) and name.lower() == "bunnify"


def _in_pipx_venv(resolved: Path) -> bool:
    """Whether *resolved* is inside a pipx venv, including a custom ``PIPX_HOME``."""
    from app.pipx_install import pipx_home_candidates

    for home in pipx_home_candidates():
        try:
            resolved.relative_to((home / "venvs").resolve(strict=False))
        except ValueError:
            continue
        return True
    parts = [part.lower() for part in resolved.parts]
    return "pipx" in parts and "venvs" in parts


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def server_origin_for_url(
    base_url: str,
    *,
    home: Path | None = None,
) -> ServerOrigin | None:
    """The LaunchAgent's origin, only when it is the server at *base_url*.

    Local mode does not prove the configured server belongs to the installed
    LaunchAgent, so all of these must hold before its program is called that
    server's origin: the URL addresses this machine, its port is the plist's,
    and the process listening there is managed by the LaunchAgent's pid
    directory (a plist left on disk after a stop, or a retrying agent beside a
    manually started server, says nothing about whatever answers on that port).
    """
    origin = describe_server_origin(home=home)
    if origin is None:
        return None
    try:
        parsed = urlparse(base_url)
        url_port = parsed.port
    except ValueError:
        return None
    if (parsed.hostname or "").lower() not in _LOOPBACK_HOSTS:
        return None
    if url_port != origin.port:
        return None
    # The agent's own pid directory, as recorded in its plist (an agent installed
    # with a custom data directory is not under this process's default one).
    pid_dir = Path(origin.pid_dir) if origin.pid_dir else launchd_pid_dir()
    return origin if _port_served_by_pid_dir(origin.port, pid_dir) else None


def _pipx_server_command() -> str:
    """The pipx install's ``bunnify-server`` upgrade command, quoted for a shell."""
    from app.pipx_install import pipx_bin_dir

    return f"{shlex.quote(str(pipx_bin_dir() / COMMAND_NAME))} upgrade"


def server_upgrade_hint(origin: ServerOrigin | None) -> str:
    """The command to realign an outdated local server, given where it runs.

    A plain ``bunnify-server upgrade`` only helps when the server is not on a
    source checkout and its program is not pinned: a checkout stays on that
    checkout, and a pinned program survives the upgrade until the pin is
    cleared, so those cases name what actually moves the server.
    """
    pipx_command = _pipx_server_command()
    clear_pin = f"{PROGRAM_ENV_VAR}={PROGRAM_AUTO} {pipx_command}"
    if origin is not None and origin.kind == "checkout":
        # Always clear the pin: one inherited from the shell would also keep
        # the server on the checkout.
        return (
            f"The server runs from a source checkout ({origin.root}), which "
            "a plain `bunnify-server upgrade` keeps in place: update that "
            f"checkout, or run `{clear_pin}` (the pipx install's command) to move "
            "the server to the pipx install."
        )
    if origin is not None and origin.pinned:
        return (
            f"The server's program is pinned to {origin.program}, which a plain "
            "`bunnify-server upgrade` keeps: update that install, or run "
            f"`{clear_pin}` to clear the pin and use the pipx install."
        )
    return "Run: bunnify-server upgrade"


def server_program() -> Path | None:
    """Primary executable path for status display (first ProgramArguments entry)."""
    argv = server_program_arguments()
    if not argv:
        return None
    return Path(argv[0])


def server_program_arguments(
    *,
    environ: Mapping[str, str] | None = None,
    executable: str | None = None,
) -> list[str] | None:
    """Absolute argv launchd should use as the program prefix.

    The program belongs to the install that is running this command, so an
    upgrade from the pipx install does not re-point the agent at whichever
    ``bunnify-server`` happens to come first on ``PATH`` (a stale source
    checkout, say). Order: ``BUNNIFY_SERVER_PROGRAM`` (a deliberate choice),
    the ``bunnify-server`` beside the running interpreter, then ``PATH``.
    """
    env = os.environ if environ is None else environ
    explicit = env.get(PROGRAM_ENV_VAR)
    if explicit and explicit != PROGRAM_AUTO:
        return [str(Path(explicit).expanduser().absolute())]
    python = Path(executable if executable is not None else sys.executable)
    beside = python.parent / COMMAND_NAME
    if beside.is_file() and os.access(beside, os.X_OK):
        return [str(beside)]
    found = shutil.which(COMMAND_NAME)
    if found:
        return [found]
    module = python.resolve()
    if module.is_file() and os.access(module, os.X_OK):
        return [str(module), "-m", "app.server_cli"]
    return None


def status_agent(
    *,
    home: Path | None = None,
    launchctl: LaunchctlFn | None = None,
    platform: str | None = None,
    print_err: Callable[[str], None] | None = None,
    print_fn: Callable[[str], None] | None = None,
    program: Path | Sequence[str] | None = None,
) -> int:
    """Print agent and health state. Exit 0 when installed, loaded, and healthy."""
    err = print_err or _print_err
    out = print_fn or print
    if not _is_darwin(platform):
        err(NOT_MACOS_MESSAGE)
        return 1
    root = home if home is not None else Path.home()
    plist = agent_plist_path(home=root)
    installed = plist.is_file()
    loaded = is_agent_loaded(launchctl=launchctl) if installed else False
    plist_argv = _plist_program_arguments(plist) if installed else None
    if program is not None:
        binary = Path(program[0] if isinstance(program, Sequence) else program)
    elif plist_argv:
        binary = Path(plist_argv[0])
    else:
        binary = server_program()
    binary_ok = binary is not None and _program_launch_target_ok(Path(binary))
    port = _port_from_argv(plist_argv) if plist_argv else None
    base_url = f"http://127.0.0.1:{port}" if port else None
    # One probe feeds both `healthy:` and the build lines, so a server that
    # answers the first request cannot read "unknown" a moment later.
    health = fetch_health(base_url) if base_url else None
    healthy = bool(health and health.ok)
    stdout_path, stderr_path = _launchd_log_paths(plist)
    out(f"healthy: {'yes' if healthy else 'no'}")
    if base_url is None:
        out("url: none")
    else:
        out(f"url: {base_url}")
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
    out(f"launchd_stdout: {stdout_path or 'none'}")
    out(f"launchd_stderr: {stderr_path or 'none'}")
    live_url = base_url if healthy else None
    _print_server_build(
        out,
        health=health if healthy else None,
        origin=describe_server_origin(home=root) if installed else None,
        # The plist says where the agent runs from, not that it is what
        # answered: only a verified owner picks the upgrade hint.
        owner=server_origin_for_url(live_url, home=root)
        if installed and live_url
        else None,
    )
    ok = installed and loaded and binary_ok and healthy
    return 0 if ok else 1


def _print_server_build(
    out: Callable[[str], None],
    *,
    health: HealthStatus | None,
    origin: ServerOrigin | None,
    owner: ServerOrigin | None = None,
) -> None:
    """Print the running server's own build, how it compares, and where it runs.

    *origin* is the LaunchAgent's configured program (``runs_from:``); *owner*
    is that origin only when it is verified to own the listener, and only it
    tailors the upgrade hint.

    ``version:`` is what the server reports, not this CLI's build (they differ
    after an upgrade that left the server on old code); ``cli:`` is this
    install. A mismatch is a warning, never a failure of the status exit code.
    """
    from app.coherence import classify_server_skew, format_build_label

    if health is None:
        out("version: unknown (the server is not reachable)")
    else:
        out(f"version: {format_build_label(health)}")
    out(f"cli: {build_version()}")
    if origin is not None:
        out(f"runs_from: {origin.describe()}")
    if health is None:
        return
    skew = classify_server_skew(health)
    if skew == "server_behind":
        out(
            f"warning: the running server ({format_build_label(health)}) is older "
            f"than this CLI ({build_version()}). {server_upgrade_hint(owner)}"
        )
    elif skew == "server_ahead":
        out(
            f"warning: the running server ({format_build_label(health)}) is newer "
            f"than this CLI ({build_version()})."
        )
    elif skew == "unknown" and _same_version_other_commit(health):
        out(
            f"warning: the running server ({format_build_label(health)}) is a "
            f"different build from this CLI ({build_version()}), and which is "
            f"newer is unknown. {server_upgrade_hint(owner)}"
        )


def _same_version_other_commit(health: HealthStatus) -> bool:
    """Same package version, different commit: a real mismatch with no ordering."""
    from app.coherence import get_build_info

    local_version, local_commit = get_build_info()
    # "unknown" is the build's own sentinel for a missing revision; a known one
    # on a single side proves nothing, so both must be real commits.
    known = (
        bool(health.commit)
        and health.commit != "unknown"
        and bool(local_commit)
        and local_commit != "unknown"
    )
    return health.version == local_version and known and health.commit != local_commit


def uninstall_agent(
    *,
    home: Path | None = None,
    launchctl: LaunchctlFn | None = None,
    pid_dir: Path | None = None,
    platform: str | None = None,
    print_err: Callable[[str], None] | None = None,
) -> int:
    """Remove the plist, boot out, and stop the launchd-managed server."""
    err = print_err or _print_err
    if not _is_darwin(platform):
        err(NOT_MACOS_MESSAGE)
        return 1
    root = home if home is not None else Path.home()
    plist = agent_plist_path(home=root)
    agent_pid_dir = pid_dir if pid_dir is not None else launchd_pid_dir()
    port = None
    if plist.is_file():
        port = _port_from_argv(_plist_program_arguments(plist))
    loaded = is_agent_loaded(launchctl=launchctl)
    plist.unlink(missing_ok=True)
    if loaded:
        _bootout_agent(launchctl=launchctl)
    try:
        stop_local_server(agent_pid_dir, port=port, port_timeout_s=5)
    except OSError, RuntimeError, ValueError:
        pass
    err(f"{COMMAND_NAME}: uninstalled LaunchAgent {AGENT_LABEL}")
    return 0


def upgrade_agent(
    *,
    bookmarks: Path | None = None,
    home: Path | None = None,
    launchctl: LaunchctlFn | None = None,
    pid_dir: Path | None = None,
    platform: str | None = None,
    port: int | None = None,
    print_err: Callable[[str], None] | None = None,
    program: Path | Sequence[str] | None = None,
    timeout_s: float = HEALTH_TIMEOUT_S,
) -> int:
    """Rewrite the plist for the current binary and bounce launchd."""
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
    chosen_port = port
    if chosen_port is None:
        chosen_port = _port_from_argv(_plist_program_arguments(plist))
    if chosen_port is None:
        chosen_port = DEFAULT_PORT
    plist_argv = _plist_program_arguments(plist)
    chosen_bookmarks = bookmarks
    if chosen_bookmarks is None:
        chosen_bookmarks = _bookmarks_from_argv(plist_argv)
    previous_program = plist_argv[0] if plist_argv else None
    code = install_agent(
        bookmarks=chosen_bookmarks,
        home=root,
        launchctl=launchctl,
        pid_dir=pid_dir,
        platform=platform,
        port=chosen_port,
        print_err=err,
        program=program,
        timeout_s=timeout_s,
    )
    if code == 0 and previous_program is not None:
        current = _plist_program_arguments(plist)
        if current and current[0] != previous_program:
            err(f"{COMMAND_NAME}: program changed: {previous_program} -> {current[0]}")
    return code


@dataclass(frozen=True)
class _InstallOptions:
    bookmarks: Path | None
    port: int


def _bookmarks_from_argv(argv: Sequence[str] | None) -> Path | None:
    if not argv:
        return None
    for index, part in enumerate(argv):
        if part == "--bookmarks" and index + 1 < len(argv):
            return Path(argv[index + 1])
    return None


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


def _gui_domain(uid: int | None = None) -> str:
    if uid is None:
        uid = os.getuid() if hasattr(os, "getuid") else 0
    return f"gui/{uid}"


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


def _parse_install_args(rest: Sequence[str]) -> _InstallOptions:
    parser = argparse.ArgumentParser(prog=f"{COMMAND_NAME} install", add_help=True)
    parser.add_argument(
        "-f",
        "--bookmarks",
        type=Path,
        default=None,
        help="Bookmarks JSON file passed to the LaunchAgent.",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"TCP port for the LaunchAgent server (default: {DEFAULT_PORT}).",
    )
    try:
        namespace = parser.parse_args(list(rest))
    except SystemExit as exc:
        code = 0 if exc.code is None else int(exc.code)
        if code == 0:
            raise
        raise ValueError("invalid arguments") from None
    if not 1 <= namespace.port <= 65535:
        raise ValueError("port must be between 1 and 65535")
    return _InstallOptions(bookmarks=namespace.bookmarks, port=namespace.port)


def _plist_program_arguments(plist: Path) -> list[str] | None:
    if not plist.is_file():
        return None
    parsed = _plist_dict(plist)
    if parsed is not None:
        arguments = parsed.get("ProgramArguments")
        if isinstance(arguments, list) and all(isinstance(a, str) for a in arguments):
            return [str(a) for a in arguments] or None
    # Not a parseable plist (or no usable ProgramArguments): fall back to the
    # tolerant text scan, which still understands a hand-edited XML file.
    try:
        text = plist.read_text(encoding="utf-8")
    except OSError, UnicodeDecodeError:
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
        args.append(unescape(body[open_tag + len("<string>") : close_tag]))
        body = body[close_tag + len("</string>") :]
    return args or None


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


def _port_from_argv(argv: Sequence[str] | None) -> int | None:
    if not argv:
        return None
    for index, part in enumerate(argv):
        if part == "--port" and index + 1 < len(argv):
            try:
                port = int(argv[index + 1])
            except ValueError:
                return None
            if 1 <= port <= 65535:
                return port
            return None
    return None


def _pid_dir_from_argv(argv: Sequence[str] | None) -> Path | None:
    if not argv:
        return None
    for index, part in enumerate(argv):
        if part == "--pid-dir" and index + 1 < len(argv):
            return Path(argv[index + 1])
    return None


def _port_served_by_pid_dir(port: int, pid_dir: Path) -> bool:
    """Return whether a Bunnify listener on ``port`` uses ``pid_dir``."""
    from app.server_cli import _listener_pids, _process_managed_by_pid_dir

    for pid in _listener_pids(port):
        if _process_managed_by_pid_dir(pid, pid_dir):
            return True
    return False


def _print_err(message: str) -> None:
    print(message, file=sys.stderr)


def _program_launch_target_ok(path: Path) -> bool:
    try:
        resolved = path.expanduser().resolve(strict=False)
    except OSError:
        return False
    return resolved.is_file() and os.access(resolved, os.X_OK)


def _reload_agent(
    plist: Path,
    *,
    launchctl: LaunchctlFn | None = None,
    pid_dir: Path | None = None,
) -> bool:
    """Boot out, stop a stale managed server, and bootstrap the LaunchAgent."""
    _bootout_agent(launchctl=launchctl)
    if pid_dir is not None:
        try:
            stop_local_server(pid_dir, port_timeout_s=5)
        except OSError, RuntimeError, ValueError:
            pass
    if _bootstrap_agent(plist, launchctl=launchctl):
        return True
    _bootout_agent(launchctl=launchctl)
    return _bootstrap_agent(plist, launchctl=launchctl)


def _rollback_outcome_message(restored: bool, plist: Path) -> str:
    """Describe what `_rollback_failed_install` left behind on disk.

    *restored* means the previous configuration was re-bootstrapped and
    became healthy. Otherwise, the plist may still be present (preserved for
    a retry when there was a previous known-good config to restore) or fully
    removed (fresh install, nothing to fall back to).
    """
    if restored:
        return "restored the previous LaunchAgent configuration."
    if plist.is_file():
        return (
            "kept the previous LaunchAgent configuration on disk (unloaded) "
            f"for retry; local mode is now down. Run: {COMMAND_NAME} install"
        )
    return (
        "removed the non-functional LaunchAgent configuration; "
        f"local mode is now down. Run: {COMMAND_NAME} install"
    )


def _choose_program(
    program: Path | Sequence[str] | None,
    *,
    plist: Path,
    err: Callable[[str], None],
    environ: Mapping[str, str] | None = None,
) -> tuple[list[str] | None, bool]:
    """Pick the agent's program and say whether the choice is pinned.

    A pin (``BUNNIFY_SERVER_PROGRAM=<path>``) is recorded in the plist and kept
    by later installs and upgrades that do not set the variable, until
    ``BUNNIFY_SERVER_PROGRAM=auto`` clears it.
    """
    if program is not None:
        resolved = _resolve_program_arguments(program)
        env_for_program = os.environ if environ is None else environ
        if env_for_program.get(PROGRAM_ENV_VAR) == PROGRAM_AUTO:
            # An explicit request to follow this install clears any pin.
            return resolved, False
        # An explicit program that is the one already pinned keeps the pin
        # (a restart of the same executable must not silently unpin it).
        previous = _plist_program_arguments(plist) if resolved else None
        same = bool(
            resolved and previous and _same_program(previous[0], resolved[0])
        ) and _plist_program_pinned(plist)
        return resolved, same
    env = os.environ if environ is None else environ
    setting = env.get(PROGRAM_ENV_VAR)
    if setting == PROGRAM_AUTO:
        return server_program_arguments(environ=env), False
    if setting:
        return server_program_arguments(environ=env), True
    if _plist_program_pinned(plist):
        previous = _plist_program_arguments(plist)
        if previous and _program_launch_target_ok(Path(previous[0])):
            discovered = server_program_arguments(environ=env)
            if discovered and discovered[0] != previous[0]:
                err(
                    f"{COMMAND_NAME}: keeping the pinned program {previous[0]} "
                    f"(this install would use {discovered[0]}); "
                    f"set {PROGRAM_ENV_VAR}={PROGRAM_AUTO} to follow this install."
                )
            return [previous[0]], True
        err(
            f"{COMMAND_NAME}: the pinned program {previous[0] if previous else '?'} "
            f"is missing; using the discovered one. Set {PROGRAM_ENV_VAR}=<path> "
            "to pin another."
        )
    return server_program_arguments(environ=env), False


def _same_program(left: str, right: str) -> bool:
    """Whether two program paths name the same file (symlinks included)."""
    if left == right:
        return True
    try:
        return Path(left).expanduser().resolve() == Path(right).expanduser().resolve()
    except OSError:
        return False


def _plist_dict(plist: Path) -> dict[str, object] | None:
    """The plist as a dict (XML or binary), or None for anything unparseable."""
    try:
        data = plistlib.loads(plist.read_bytes())
    except Exception:  # any parser failure just means: no usable plist
        return None
    return data if isinstance(data, dict) else None


def _plist_program_pinned(plist: Path) -> bool:
    data = _plist_dict(plist)
    return data is not None and data.get(_PINNED_KEY) is True


def _resolve_program_arguments(
    program: Path | Sequence[str] | None,
) -> list[str] | None:
    if program is None:
        return server_program_arguments()
    if isinstance(program, (str, Path)):
        return [str(Path(program).expanduser().resolve())]
    return [str(part) for part in program]


def _rollback_failed_install(
    plist: Path,
    *,
    launchctl: LaunchctlFn | None,
    pid_dir: Path,
    port: int,
    previous_plist_bytes: bytes | None = None,
    restore_timeout_s: float = 15.0,
) -> bool:
    """Boot out a plist that never became healthy.

    If *previous_plist_bytes* names a previously-working configuration (the
    upgrade case), restore and re-bootstrap it so local mode is left running
    on the last-known-good plist rather than fully uninstalled. Returns True
    when that restore succeeded. Returns False otherwise: when there was
    nothing to restore (fresh install), the plist is removed; when a restore
    was attempted but the retry itself didn't become healthy in time, the
    restored plist is left on disk (unloaded) so a subsequent `install` can
    retry against it instead of silently deleting local mode's last-known-good
    config.
    """
    _bootout_agent(launchctl=launchctl)
    try:
        # This blocks until *port* can be bound again (or times out), so the
        # failed attempt's server is confirmed stopped before anything else
        # in this pid_dir is touched -- no extra cleanup call is safe here:
        # once the restored plist's server starts, it reuses the same
        # pid_dir's PID/port files, so a later stop_local_server(pid_dir, ...)
        # would target the just-restored (healthy) server instead.
        stop_local_server(pid_dir, port=port, port_timeout_s=5)
    except OSError, RuntimeError, ValueError:
        pass
    if previous_plist_bytes is not None:
        plist.write_bytes(previous_plist_bytes)
        # The previous plist may target a different port and/or pid_dir than
        # the failed attempt (e.g. an upgrade that also changed the data
        # dir); read both back from the restored plist rather than assuming
        # they match the failed attempt's *port*/*pid_dir*, since the health
        # gate below only accepts a listener whose pid_dir matches what it's
        # given.
        restored_argv = _plist_program_arguments(plist)
        restored_port = _port_from_argv(restored_argv) or port
        restored_pid_dir = _pid_dir_from_argv(restored_argv) or pid_dir
        base_url = f"http://127.0.0.1:{restored_port}"
        if _bootstrap_agent(plist, launchctl=launchctl) and _wait_for_managed_health(
            base_url,
            pid_dir=restored_pid_dir,
            port=restored_port,
            timeout_s=restore_timeout_s,
        ):
            return True
        _bootout_agent(launchctl=launchctl)
        try:
            stop_local_server(restored_pid_dir, port=restored_port, port_timeout_s=5)
        except OSError, RuntimeError, ValueError:
            pass
        # The restored bytes are a previously-verified-good configuration --
        # a failed re-bootstrap here means the *retry* didn't become healthy
        # in time (e.g. a slow reload), not that the configuration itself is
        # bad. Leave the plist on disk (unloaded) so `bunnify-server
        # install`/setup can retry against it instead of silently deleting
        # local mode's last-known-good config.
        return False
    plist.unlink(missing_ok=True)
    return False


def _wait_for_managed_health(
    base_url: str,
    *,
    pid_dir: Path,
    port: int,
    timeout_s: float,
) -> bool:
    """Wait until ``base_url`` is healthy and served from ``pid_dir``."""
    deadline = time.monotonic() + timeout_s
    port_file = pid_dir / ".bunnify.port"
    while time.monotonic() < deadline:
        if check_health(base_url) and _port_served_by_pid_dir(port, pid_dir):
            return True
        if check_health(base_url) and _managed_port_file_matches(port_file, port):
            return True
        time.sleep(0.1)
    return check_health(base_url) and (
        _port_served_by_pid_dir(port, pid_dir)
        or _managed_port_file_matches(port_file, port)
    )


def _managed_port_file_matches(port_file: Path, port: int) -> bool:
    try:
        recorded = int(port_file.read_text(encoding="utf-8").strip())
    except OSError, ValueError:
        return False
    return recorded == port


def _write_plist(
    plist: Path,
    *,
    home: Path,
    program_arguments: Sequence[str],
    pinned: bool = False,
) -> None:
    plist.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(
        plist,
        format_agent_plist(
            home=home, program_arguments=program_arguments, pinned=pinned
        ),
    )


_PLIST_TEMPLATE = """\
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
  "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.thehcma.bunnify</string>

  <key>ProgramArguments</key>
  <array>
__PROGRAM_ARGUMENTS__
  </array>

__PINNED__  <key>KeepAlive</key>
  <true/>
  <key>RunAtLoad</key>
  <true/>

  <key>StandardErrorPath</key>
  <string>__HOME__/Library/Logs/bunnify.err.log</string>
  <key>StandardOutPath</key>
  <string>__HOME__/Library/Logs/bunnify.out.log</string>
</dict>
</plist>
"""
