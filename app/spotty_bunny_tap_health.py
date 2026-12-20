"""Runtime health snapshot for Spotty Bunny's CGEventTap (macOS)."""

from __future__ import annotations

import ctypes
import logging
import os
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from app.config import data_dir

EVENT_PERSIST_INTERVAL_S = 5.0
HEALTH_FILE_NAME = ".spotty-bunny-health"
HID_ACTIVE_WITHIN_S = 30.0
MAX_TAP_REINSTALL_FAILURES = 3
SECURE_INPUT_POLL_INTERVAL_S = 5.0
TAP_HEALTH_CHECK_INTERVAL_S = 60.0
TAP_SILENT_AFTER_S = 90.0
TAP_STATE_DISABLED = "disabled"
TAP_STATE_MISSING = "missing"
TAP_STATE_OK = "ok"
TAP_STATE_REINSTALLING = "reinstalling"
TAP_STATE_SILENT = "silent"

logger = logging.getLogger(__name__)

_health_cache: SpottyBunnyHealth | None = None
_reinstall_failures_in_memory: int = 0


@dataclass(frozen=True)
class SpottyBunnyHealth:
    """Persisted tap activity written by the overlay process."""

    last_chord_at: float | None
    last_event_at: float | None
    reinstall_failures: int
    tap: str
    updated_at: float
    awaiting_tap_event: bool = False
    records_events: bool = False
    secure_input_at: float | None = None
    started_at: float | None = None
    pid: int | None = None


def clear_spotty_bunny_health(*, health_dir: Path | None = None) -> None:
    """Remove the health snapshot (overlay exit)."""
    global _health_cache
    _health_cache = None
    reset_reinstall_failures()
    spotty_bunny_health_path(health_dir=health_dir).unlink(missing_ok=True)


def decide_tap_health_check(*, tap_enabled: bool, tap_is_none: bool) -> str:
    """Return the next heal action: ``ok``, ``reinstall``, or ``reenable``."""
    if tap_is_none:
        return "reinstall"
    if tap_enabled:
        return "ok"
    return "reenable"


def format_activity_timestamp(epoch: float | None) -> str:
    """Format *epoch* for ``status`` output, or ``never`` when unset."""
    if epoch is None:
        return "never"
    when = datetime.fromtimestamp(epoch, tz=UTC).astimezone()
    return when.strftime("%Y-%m-%d %H:%M:%S %Z")


def keyboard_idle_seconds(
    seconds_since: Callable[[int], float],
    event_types: tuple[int, ...],
) -> float | None:
    """Return the smallest idle time among keyboard *event_types*, or None.

    Mouse motion must not count as typing: a silent tap is only suspicious
    while the keyboard itself is in use.
    """
    samples: list[float] = []
    for event_type in event_types:
        try:
            samples.append(float(seconds_since(int(event_type))))
        except OSError, TypeError, ValueError:
            continue
    if not samples:
        return None
    return min(samples)


def next_reinstall_failure_count(
    prior: SpottyBunnyHealth | None,
) -> int:
    """Return the failure count after one more reinstall error."""
    return (prior.reinstall_failures if prior else 0) + 1


def process_reinstall_failure(
    prior: SpottyBunnyHealth | None,
    *,
    grants_ok: bool = True,
) -> tuple[int, bool]:
    """Record a reinstall failure and return ``(count, should_exit)``."""
    failures = record_reinstall_failure(prior)
    return failures, should_exit_after_reinstall_failures(failures, grants_ok=grants_ok)


def read_spotty_bunny_health(
    *, health_dir: Path | None = None
) -> SpottyBunnyHealth | None:
    """Return the latest on-disk health snapshot, or None when missing/unreadable."""
    path = spotty_bunny_health_path(health_dir=health_dir)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    return _health_from_lines(lines)


def record_reinstall_failure(prior: SpottyBunnyHealth | None) -> int:
    """Increment and return the reinstall failure count (survives disk write loss)."""
    global _reinstall_failures_in_memory
    disk = prior.reinstall_failures if prior else 0
    failures = max(disk, _reinstall_failures_in_memory) + 1
    _reinstall_failures_in_memory = failures
    return failures


def reset_reinstall_failures() -> None:
    """Clear the in-process reinstall failure counter."""
    global _reinstall_failures_in_memory
    _reinstall_failures_in_memory = 0


def secure_event_input_enabled() -> bool:
    """True when macOS Secure Input is withholding key events from taps.

    Password fields, the lock screen, and Secure Keyboard Entry keep HID idle
    low while a healthy tap sees no keys. A silent-tap check in that window
    would rebuild a working tap and, after three checks, restart the overlay.
    """
    if sys.platform != "darwin":
        return False
    try:
        carbon = ctypes.cdll.LoadLibrary(
            "/System/Library/Frameworks/Carbon.framework/Carbon"
        )
        carbon.IsSecureEventInputEnabled.argtypes = []
        carbon.IsSecureEventInputEnabled.restype = ctypes.c_bool
        return bool(carbon.IsSecureEventInputEnabled())
    except AttributeError, OSError:
        return False


def should_exit_after_reinstall_failures(
    failures: int, *, grants_ok: bool = True
) -> bool:
    """Return whether KeepAlive should restart after repeated reinstall failures.

    When Accessibility / Input Monitoring are missing (``grants_ok`` False), a
    restart cannot enable the tap — KeepAlive thrash only hides the real fix
    (``bunnify doctor`` / re-authorize). See bunnify#686.
    """
    if not grants_ok:
        return False
    return failures >= MAX_TAP_REINSTALL_FAILURES


def spotty_bunny_health_path(*, health_dir: Path | None = None) -> Path:
    """Path to the overlay health snapshot under the data directory."""
    directory = data_dir() if health_dir is None else health_dir
    return directory / HEALTH_FILE_NAME


def tap_problem(health: SpottyBunnyHealth | None) -> str | None:
    """Describe a tap that is not reliably delivering events, or None when fine.

    A tap reported ``ok`` with a non-zero failure count was rebuilt but has not
    yet stayed enabled for a full health-check interval.
    """
    if health is None or (health.tap == TAP_STATE_OK and not health.reinstall_failures):
        return None
    if health.tap == TAP_STATE_SILENT:
        return (
            "event tap is silent while the keyboard is in use "
            f"(reinstall_failures: {health.reinstall_failures}); "
            "the hotkey will not work"
        )
    if health.tap != TAP_STATE_OK:
        return (
            f"event tap is {health.tap} (reinstall_failures: "
            f"{health.reinstall_failures}); the hotkey will not work"
        )
    checks = "check" if health.reinstall_failures == 1 else "checks"
    return (
        "event tap keeps getting disabled by macOS "
        f"({health.reinstall_failures} consecutive failed health {checks}); "
        "the hotkey may not respond"
    )


def tap_silent_problem(
    health: SpottyBunnyHealth | None,
    *,
    hid_idle_s: float | None,
    now: float,
) -> str | None:
    """Flag a live overlay whose tap stopped seeing keys while the user types.

    Only processes that record every tap event (``records_events``) are
    checked, so an older overlay that wrote ``last_event_at`` on chords alone
    is not reported as silent. HID idle above ``HID_ACTIVE_WITHIN_S`` means
    the user is not typing, so a quiet tap is expected.
    """
    if health is None or not health.records_events:
        return None
    if hid_idle_s is None or hid_idle_s > HID_ACTIVE_WITHIN_S:
        return None
    # Secure Input withholds keys from the tap while HID idle still looks like
    # typing. The overlay records it on a short poll, and this grace covers the
    # gap after it ends so a password prompt is not treated as a silent tap.
    if (
        health.secure_input_at is not None
        and now - health.secure_input_at <= TAP_SILENT_AFTER_S
    ):
        return None
    last = health.last_event_at
    started = health.started_at
    # A previous process's last_event_at must not count as this run's activity.
    if last is not None and started is not None and last < started:
        last = None
    if last is not None:
        if now - last <= TAP_SILENT_AFTER_S:
            return None
    elif started is None or now - started <= TAP_SILENT_AFTER_S:
        return None
    return (
        "event tap is silent while the keyboard is in use "
        "(process alive, tap not delivering events); the hotkey will not work"
    )


def try_write_spotty_bunny_health(
    *,
    health_dir: Path | None = None,
    awaiting_tap_event: bool | None = None,
    last_chord_at: float | None = None,
    last_event_at: float | None = None,
    previous: SpottyBunnyHealth | None = None,
    records_events: bool | None = None,
    reinstall_failures: int | None = None,
    secure_input_at: float | None = None,
    started_at: float | None = None,
    tap: str,
    time_fn: Callable[[], float] | None = None,
) -> SpottyBunnyHealth | None:
    """Persist tap health; return None when the data dir is not writable."""
    try:
        return write_spotty_bunny_health(
            awaiting_tap_event=awaiting_tap_event,
            health_dir=health_dir,
            last_chord_at=last_chord_at,
            last_event_at=last_event_at,
            previous=previous,
            records_events=records_events,
            reinstall_failures=reinstall_failures,
            secure_input_at=secure_input_at,
            started_at=started_at,
            tap=tap,
            time_fn=time_fn,
        )
    except OSError as exc:
        logger.warning("could not write spotty-bunny health snapshot: %s", exc)
        return None


def write_spotty_bunny_health(
    *,
    awaiting_tap_event: bool | None = None,
    health_dir: Path | None = None,
    last_chord_at: float | None = None,
    last_event_at: float | None = None,
    previous: SpottyBunnyHealth | None = None,
    records_events: bool | None = None,
    reinstall_failures: int | None = None,
    secure_input_at: float | None = None,
    started_at: float | None = None,
    tap: str,
    time_fn: Callable[[], float] | None = None,
) -> SpottyBunnyHealth:
    """Persist tap health for ``status`` and external diagnostics."""
    global _health_cache
    now = time.time if time_fn is None else time_fn
    updated_at = now()
    use_cache = health_dir is None
    prior = previous
    if prior is None and use_cache:
        prior = _health_cache
    if prior is None:
        prior = read_spotty_bunny_health(health_dir=health_dir)
    chord = last_chord_at
    if chord is None and prior is not None:
        chord = prior.last_chord_at
    event = last_event_at
    if event is None and prior is not None:
        event = prior.last_event_at
    failures = reinstall_failures
    if failures is None:
        failures = prior.reinstall_failures if prior is not None else 0
    records = records_events
    if records is None:
        records = prior.records_events if prior is not None else False
    secure = secure_input_at
    if secure is None and prior is not None:
        secure = prior.secure_input_at
    started = started_at
    if started is None and prior is not None:
        started = prior.started_at
    awaiting = awaiting_tap_event
    if awaiting is None:
        awaiting = prior.awaiting_tap_event if prior is not None else False
    snapshot = SpottyBunnyHealth(
        awaiting_tap_event=awaiting,
        last_chord_at=chord,
        last_event_at=event,
        records_events=records,
        reinstall_failures=failures,
        secure_input_at=secure,
        started_at=started,
        tap=tap,
        updated_at=updated_at,
        pid=os.getpid(),
    )
    path = spotty_bunny_health_path(health_dir=health_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = _format_health(snapshot)
    temp = path.with_name(f"{path.name}.tmp")
    _write_private_text(temp, payload)
    temp.replace(path)
    path.chmod(0o600)
    if use_cache:
        _health_cache = snapshot
    return snapshot


def _format_health(health: SpottyBunnyHealth) -> str:
    lines = (
        f"awaiting_tap_event: {1 if health.awaiting_tap_event else 0}",
        f"last_chord_at: {_format_optional_float(health.last_chord_at)}",
        f"last_event_at: {_format_optional_float(health.last_event_at)}",
        f"pid: {'' if health.pid is None else health.pid}",
        f"records_events: {1 if health.records_events else 0}",
        f"reinstall_failures: {health.reinstall_failures}",
        f"secure_input_at: {_format_optional_float(health.secure_input_at)}",
        f"started_at: {_format_optional_float(health.started_at)}",
        f"tap: {health.tap}",
        f"updated_at: {health.updated_at:.3f}",
    )
    return "\n".join(lines) + "\n"


def _format_optional_float(value: float | None) -> str:
    if value is None:
        return ""
    return f"{value:.3f}"


def _health_from_lines(lines: list[str]) -> SpottyBunnyHealth | None:
    fields: dict[str, str] = {}
    for line in lines:
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        fields[key.strip()] = value.strip()
    tap = fields.get("tap")
    if tap is None:
        return None
    return SpottyBunnyHealth(
        awaiting_tap_event=_parse_bool(fields.get("awaiting_tap_event")),
        last_chord_at=_parse_optional_float(fields.get("last_chord_at")),
        last_event_at=_parse_optional_float(fields.get("last_event_at")),
        pid=_parse_optional_int(fields.get("pid")),
        records_events=_parse_bool(fields.get("records_events")),
        reinstall_failures=_parse_int(fields.get("reinstall_failures"), default=0),
        secure_input_at=_parse_optional_float(fields.get("secure_input_at")),
        started_at=_parse_optional_float(fields.get("started_at")),
        tap=tap,
        updated_at=_parse_float(fields.get("updated_at"), default=0.0),
    )


def _parse_bool(raw: str | None) -> bool:
    if raw is None:
        return False
    return raw.strip().lower() in {"1", "true", "yes"}


def _parse_float(raw: str | None, *, default: float) -> float:
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _parse_int(raw: str | None, *, default: int) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _parse_optional_float(raw: str | None) -> float | None:
    if raw is None or not raw.strip():
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _parse_optional_int(raw: str | None) -> int | None:
    if raw is None or not raw.strip():
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _write_private_text(path: Path, payload: str) -> None:
    """Create *path* as ``0600`` before the payload is written."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(payload)
    finally:
        if fd >= 0:
            os.close(fd)
