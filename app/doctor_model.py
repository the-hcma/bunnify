"""The shape of one doctor result, shared by the check modules."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

CheckState = Literal["ok", "warn", "FAIL", "skip", "n/a"]


@dataclass(frozen=True)
class Check:
    """One diagnosed fact: what was checked, how it came out, and the fix."""

    id: str
    label: str
    state: CheckState
    detail: str = ""
    fix: str | None = None
