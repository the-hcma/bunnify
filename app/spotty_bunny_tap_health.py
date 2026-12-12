"""Runtime health snapshot for Spotty Bunny's CGEventTap (macOS)."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from app.config import data_dir

HEALTH_FILE_NAME = ".spotty-bunny-health"
MAX_TAP_REINSTALL_FAILURES = 3
TAP_HEALTH_CHECK_INTERVAL_S = 60.0
TAP_STATE_DISABLED = "disabled"
TAP_STATE_MISSING = "missing"
TAP_STATE_OK = "ok"
TAP_STATE_REINSTALLING = "reinstalling"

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


def try_write_spotty_bunny_health(
    *,
    health_dir: Path | None = None,
    last_chord_at: float | None = None,
    last_event_at: float | None = None,
    previous: SpottyBunnyHealth | None = None,
    reinstall_failures: int | None = None,
    tap: str,
    time_fn: Callable[[], float] | None = None,
) -> SpottyBunnyHealth | None:
    """Persist tap health; return None when the data dir is not writable."""
    try:
        return write_spotty_bunny_health(
            health_dir=health_dir,
            last_chord_at=last_chord_at,
            last_event_at=last_event_at,
            previous=previous,
            reinstall_failures=reinstall_failures,
            tap=tap,
            time_fn=time_fn,
        )
    except OSError as exc:
        logger.warning("could not write spotty-bunny health snapshot: %s", exc)
        return None


def write_spotty_bunny_health(
    *,
    health_dir: Path | None = None,
    last_chord_at: float | None = None,
    last_event_at: float | None = None,
    previous: SpottyBunnyHealth | None = None,
    reinstall_failures: int | None = None,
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
    snapshot = SpottyBunnyHealth(
        last_chord_at=chord,
        last_event_at=event,
        reinstall_failures=failures,
        tap=tap,
        updated_at=updated_at,
    )
    path = spotty_bunny_health_path(health_dir=health_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = _format_health(snapshot)
    temp = path.with_name(f"{path.name}.tmp")
    temp.write_text(payload, encoding="utf-8")
    temp.replace(path)
    if use_cache:
        _health_cache = snapshot
    return snapshot


def _format_health(health: SpottyBunnyHealth) -> str:
    lines = (
        f"last_chord_at: {_format_optional_float(health.last_chord_at)}",
        f"last_event_at: {_format_optional_float(health.last_event_at)}",
        f"reinstall_failures: {health.reinstall_failures}",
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
        last_chord_at=_parse_optional_float(fields.get("last_chord_at")),
        last_event_at=_parse_optional_float(fields.get("last_event_at")),
        reinstall_failures=_parse_int(fields.get("reinstall_failures"), default=0),
        tap=tap,
        updated_at=_parse_float(fields.get("updated_at"), default=0.0),
    )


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
