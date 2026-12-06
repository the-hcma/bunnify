"""Installed command-line entry point for Spotty Bunny."""

from __future__ import annotations

import argparse
import atexit
import logging
import logging.handlers
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from app.config import data_dir
from app.process_marker import BUILD_MARKER_FLAG
from app.spotty_bunny_launch import clear_spotty_bunny_pid, write_spotty_bunny_pid
from app.spotty_bunny_tap_health import clear_spotty_bunny_health
from app.version import build_version, get_build_info

COMMAND_NAME = "spotty-bunny"

EVENT_TAP_FAILED_MESSAGE = f"""\
{COMMAND_NAME}: could not listen for the hotkey chord.

Grant Accessibility and Input Monitoring to this Python interpreter
(or Terminal) in System Settings → Privacy & Security, then re-run.
"""

LOG_BACKUP_COUNT = 5
LOG_ENV_VAR = "BUNNIFY_SPOTTY_BUNNY_LOG_FILE"
LOG_FILE_NAME = "spotty-bunny.log"
LOG_FORMAT = (
    "[{asctime}] [{levelname}] [PID:{process}] [{name}:{funcName}:{lineno}] {message}"
)
LOG_LEVELS = ("CRITICAL", "DEBUG", "ERROR", "INFO", "WARNING")
LOG_MAX_BYTES = 10 * 1024 * 1024

MACOS_EXTRA_HINT = f"""\
{COMMAND_NAME}: PyObjC is required (installed automatically on macOS).

  pipx install --force 'bunnify[macos]'
  # or: bunnify onboard   (offers to install macOS dependencies)
  # development checkout:
  uv sync
"""

NOT_MACOS_MESSAGE = f"{COMMAND_NAME}: this command is only available on macOS."

WINDOWS_EXTRA_HINT = f"""\
{COMMAND_NAME}: pywin32 is required (installed automatically on Windows).

  pipx install --force 'bunnify[windows]'
  # development checkout:
  uv sync
"""


WINDOWS_HOOK_FAILED_MESSAGE = f"""\
{COMMAND_NAME}: could not listen for the hotkey chord.

Check that no security software is blocking a low-level keyboard hook
(WH_KEYBOARD_LL), then re-run.
"""


class SpottyBunnyEventTapError(RuntimeError):
    """Raised when a listen-only Control chord tap cannot be created."""


class SpottyBunnyHookError(RuntimeError):
    """Raised when the Windows WH_KEYBOARD_LL chord hook cannot be created."""


def build_parser() -> argparse.ArgumentParser:
    """Build the ``spotty-bunny`` argument parser."""
    parser = argparse.ArgumentParser(
        prog=COMMAND_NAME,
        description=_description(),
    )  # Stamped by the launcher so `ps` identifies this process and its build.
    # Carries no behaviour, so it stays out of --help.
    parser.add_argument(
        BUILD_MARKER_FLAG,
        default=None,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--log-file",
        type=Path,
        default=None,
        help=f"Log file (default: BUNNIFY_DATA_DIR/{LOG_FILE_NAME}).",
    )
    parser.add_argument(
        "--log-level",
        type=str.upper,
        choices=LOG_LEVELS,
        default="INFO",
        help="Application log level (default: INFO). Same values as bunnify-server.",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help=(
            "DEBUG logs on stderr and in the log file (key events, chord, "
            "show/hide). Overrides --log-level."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {build_version()}",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the installed Spotty Bunny command."""
    args = list(argv) if argv is not None else sys.argv[1:]
    if args and args[0] == "diagnostics":
        return diagnostics_command(args[1:])
    if args:
        if sys.platform == "win32":
            from app.spotty_bunny_agent_win32 import (
                AGENT_COMMANDS,
                UNKNOWN_COMMAND_MESSAGE,
            )
            from app.spotty_bunny_agent_win32 import (
                run_win32_agent_command as run_agent_command,
            )
        else:
            from app.spotty_bunny_agent import (
                AGENT_COMMANDS,
                UNKNOWN_COMMAND_MESSAGE,
                run_agent_command,
            )

        token = args[0]
        if token in AGENT_COMMANDS:
            return run_agent_command(token, args[1:])
        if not token.startswith("-"):
            print(UNKNOWN_COMMAND_MESSAGE.format(command=token), file=sys.stderr)
            return 2
    parsed = build_parser().parse_args(args)
    log_level = "DEBUG" if parsed.verbose else parsed.log_level
    log_file = _spotty_bunny_log_file(parsed.log_file)
    active_log = _configure_spotty_bunny_logging(log_level, log_file)
    logging.getLogger(__name__).debug(
        "spotty-bunny starting (log_level=%s log_file=%s)",
        log_level,
        active_log or log_file,
    )
    if active_log is not None:
        print(f"{COMMAND_NAME}: logging to {active_log}", file=sys.stderr)
    else:
        print(f"{COMMAND_NAME}: logging to stderr only", file=sys.stderr)
    # PID tracking is platform-agnostic (spotty_bunny_launch.py).
    if sys.platform in ("darwin", "win32"):
        write_spotty_bunny_pid(os.getpid())
        pid = os.getpid()
        atexit.register(lambda: clear_spotty_bunny_pid(only_pid=pid))
        atexit.register(clear_spotty_bunny_health)
    return run_spotty_bunny()


def diagnostics_command(argv: Sequence[str] = ()) -> int:
    """Print the About panel's facts as plain text, for a bug report or an agent."""
    parser = argparse.ArgumentParser(
        prog=f"{COMMAND_NAME} diagnostics",
        description=(
            "Print the About panel's facts (builds, server, where it runs "
            "from) as plain text."
        ),
    )
    parser.parse_args(list(argv))
    from app.spotty_bunny_about_info import diagnostics_text, load_about_runtime_info

    package_version, commit = get_build_info()
    sys.stdout.write(
        diagnostics_text(
            load_about_runtime_info(), package_version=package_version, commit=commit
        )
    )
    return 0


def run_spotty_bunny() -> int:
    """Start Spotty Bunny, or exit with an install / permission hint."""
    if sys.platform == "win32":
        try:
            run_win32_app = _load_run_spotty_bunny_win32_app()
            return run_win32_app()
        except ImportError:
            logging.getLogger(__name__).exception("pywin32 import failed")
            print(WINDOWS_EXTRA_HINT, file=sys.stderr)
            return 1
        except SpottyBunnyHookError:
            logging.getLogger(__name__).exception("keyboard hook was not created")
            print(WINDOWS_HOOK_FAILED_MESSAGE, file=sys.stderr)
            return 1
    if sys.platform != "darwin":
        print(NOT_MACOS_MESSAGE, file=sys.stderr)
        return 1
    try:
        run_app = _load_run_spotty_bunny_app()
    except ImportError:
        logging.getLogger(__name__).exception("PyObjC import failed")
        print(MACOS_EXTRA_HINT, file=sys.stderr)
        return 1
    try:
        return run_app()
    except SpottyBunnyEventTapError:
        logging.getLogger(__name__).exception("event tap was not created")
        print(EVENT_TAP_FAILED_MESSAGE, file=sys.stderr)
        return 1


def _configure_spotty_bunny_logging(log_level: str, log_file: Path) -> Path | None:
    """Send logs to a rotating file and stderr (same format as the server).

    Returns *log_file* when the rotating handler was attached. An unwritable
    path falls back to stderr so later errors (not-macOS, missing PyObjC)
    still print their hints.
    """
    level = getattr(logging, log_level)
    formatter = logging.Formatter(LOG_FORMAT, datefmt="%Y-%m-%d %H:%M:%S", style="{")
    handlers: list[logging.Handler] = []
    active_log: Path | None = None
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            log_file,
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        file_handler.setLevel(level)
        handlers.append(file_handler)
        active_log = log_file
    except OSError as exc:
        print(
            f"{COMMAND_NAME}: cannot write log file {log_file}: {exc}",
            file=sys.stderr,
        )
    stream_handler = logging.StreamHandler(sys.stderr)
    stream_handler.setFormatter(formatter)
    stream_handler.setLevel(level)
    handlers.append(stream_handler)
    for name in (
        "app.spotty_bunny_app",
        "app.spotty_bunny_cli",
        "app.spotty_bunny_win32_app",
    ):
        logger = logging.getLogger(name)
        for handler in logger.handlers:
            handler.close()
        logger.handlers.clear()
        for handler in handlers:
            logger.addHandler(handler)
        logger.setLevel(level)
        logger.propagate = False
    return active_log


def _description(platform: str | None = None) -> str:
    """The ``--help`` description, worded for the platform it runs on."""
    if (sys.platform if platform is None else platform) == "win32":
        return (
            "Spotty Bunny: a search box for Bunnify shortcuts. Hold one "
            "Control key and press the other to show it (run `spotty-bunny "
            "hotkey` to view/change). Subcommands: hotkey, install, "
            "uninstall, status, upgrade (Scheduled Task that starts at "
            "logon). Bare invocation is foreground."
        )
    return (
        "Spotty Bunny: macOS Spotlight-style search box. Hold one modifier "
        "key, press the other on the same side to show it (auto by "
        "default: Control with an external keyboard attached, Option on "
        "laptops with no second Control key; run `spotty-bunny hotkey` "
        "to view/change). Subcommands: hotkey, install, links, "
        "uninstall, status, upgrade (login LaunchAgent; links manages the "
        "Bunnify Links app that routes clicked links). Bare invocation is "
        "foreground."
    )


def _load_run_spotty_bunny_app() -> Callable[[], int]:
    from app.spotty_bunny_app import run_spotty_bunny_app

    return run_spotty_bunny_app


def _load_run_spotty_bunny_win32_app() -> Callable[[], int]:
    from app.spotty_bunny_win32_app import run_spotty_bunny_win32_app

    return run_spotty_bunny_win32_app


def _spotty_bunny_log_file(explicit: Path | None) -> Path:
    if explicit is not None:
        return explicit.expanduser()
    env = (os.environ.get(LOG_ENV_VAR) or "").strip()
    if env:
        return Path(env).expanduser()
    return data_dir() / LOG_FILE_NAME


if __name__ == "__main__":
    raise SystemExit(main())
