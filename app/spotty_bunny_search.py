"""Headless shell-style interactive search for Spotty Bunny (no GUI)."""

from __future__ import annotations

import os
import shutil
import subprocess  # nosec B404 - fixed argv invocation of optional fzf binary
from collections.abc import Callable, Sequence

from app.spotty_bunny_complete import CompletionRow, completion_row_after_selector

FZF_FILTER_TIMEOUT_S = 1.5
HISTORY_SEARCH_EMPTY_STATUS = "History search — no history yet"
HISTORY_SEARCH_NO_MATCH_STATUS = "History search — no matching entries"
HISTORY_SEARCH_STATUS = "History search — Enter: run, Tab: edit, Esc: cancel"


class HistorySearchSession:
    """State machine for ``Ctrl-R`` incremental history search."""

    def __init__(self) -> None:
        self.active = False
        self.candidates: tuple[str, ...] = ()
        self.draft = ""
        self.matches: list[str] = []
        self.query = ""
        self.selected_index = 0
        self.seq = 0

    def accept(self) -> str | None:
        """Accept the selected entry and exit, or return ``None`` if none."""
        chosen = self.selected()
        if chosen is None:
            return None
        self.reset()
        return chosen

    def apply_results(
        self,
        seq: int,
        query: str,
        matches: Sequence[str],
    ) -> bool:
        """Apply async filter results when still current. Return True if kept."""
        if not self.active or seq != self.seq or query != self.query:
            return False
        self.matches = list(matches)
        self.selected_index = 0
        return True

    def cancel(self) -> str:
        """Exit history search mode and return the original draft text."""
        draft = self.draft
        self.reset()
        return draft

    def cycle_next(self) -> int:
        """Advance to the next match (wrapping around) for repeated ``Ctrl-R``."""
        if not self.matches:
            self.selected_index = 0
            return 0
        self.selected_index = (self.selected_index + 1) % len(self.matches)
        return self.selected_index

    def move(self, selector: str) -> int:
        """Move selection using a completion navigation selector."""
        self.selected_index = completion_row_after_selector(
            self.selected_index,
            row_count=len(self.matches),
            selector=selector,
        )
        return self.selected_index

    def reset(self) -> None:
        """Leave history search mode and invalidate any in-flight search."""
        self.active = False
        self.candidates = ()
        self.draft = ""
        self.matches = []
        self.query = ""
        self.selected_index = 0
        self.seq += 1

    def rows(self) -> list[CompletionRow]:
        """Build candidate rows for the shared Spotty Bunny dropdown table."""
        offset = -len(self.query)
        return [
            CompletionRow(insert=item, meta="", start_position=offset)
            for item in self.matches
        ]

    def selected(self) -> str | None:
        """Return the currently highlighted match, or ``None``."""
        if not self.active or not (0 <= self.selected_index < len(self.matches)):
            return None
        return self.matches[self.selected_index]

    def start(
        self,
        lines: Sequence[str],
        *,
        draft: str,
        seed_query: str | None = None,
    ) -> tuple[int, bool]:
        """Enter history search mode from oldest-first *lines*.

        Returns ``(seq, needs_async)`` where ``needs_async`` is ``True`` when
        the seeded query is non-empty and must be filtered against
        :attr:`candidates`.
        """
        self.active = True
        self.draft = draft
        self.candidates = tuple(deduplicate_recent_first(lines))
        initial_query = draft if seed_query is None else seed_query
        return self.update_query(initial_query)

    def status_text(self) -> str:
        """Return the status-line banner while active, else ``""``."""
        if not self.active:
            return ""
        if not self.candidates:
            return HISTORY_SEARCH_EMPTY_STATUS
        if not self.matches:
            return HISTORY_SEARCH_NO_MATCH_STATUS
        return HISTORY_SEARCH_STATUS

    def update_query(self, query: str) -> tuple[int, bool]:
        """Update the active search query.

        Returns ``(seq, needs_async)``. Blank queries or empty candidate lists
        resolve synchronously in most-recent-first order.
        """
        self.query = query
        self.seq += 1
        if not self.candidates or not query.strip():
            self.matches = list(self.candidates)
            self.selected_index = 0
            return (self.seq, False)
        self.matches = []
        self.selected_index = 0
        return (self.seq, True)


SearchMatcher = Callable[[Sequence[str], str], list[str]]


def deduplicate_recent_first(lines: Sequence[str]) -> list[str]:
    """Return unique non-blank lines from oldest-first *lines*, newest first."""
    seen: set[str] = set()
    result: list[str] = []
    for raw in reversed(lines):
        entry = raw.strip()
        if not entry or entry in seen:
            continue
        seen.add(entry)
        result.append(entry)
    return result


def filter_candidates(
    candidates: Sequence[str],
    query: str,
    *,
    fzf_bin: str | None = None,
    timeout_s: float = FZF_FILTER_TIMEOUT_S,
) -> list[str]:
    """Filter *candidates* by *query* using ``fzf --filter`` with a fallback."""
    if not candidates:
        return []
    if not query.strip():
        return list(candidates)
    matched = filter_with_fzf(
        candidates,
        query,
        fzf_bin=fzf_bin,
        timeout_s=timeout_s,
    )
    if matched is not None:
        return matched
    return filter_with_builtin(candidates, query)


def filter_with_builtin(candidates: Sequence[str], query: str) -> list[str]:
    """Rank *candidates* with a pure-Python multi-token fuzzy matcher.

    Space-separated tokens are AND-ed (case-insensitive). Substring matches
    outrank subsequence matches, word-boundary hits and tighter spans rank
    higher, and ties preserve the caller's input order (newest first).
    """
    if not candidates:
        return []
    tokens = [token.lower() for token in query.split() if token]
    if not tokens:
        return list(candidates)
    scored: list[tuple[tuple[int, int, int, int, int], str]] = []
    for index, candidate in enumerate(candidates):
        lower = candidate.lower()
        tier_total = 0
        boundary_total = 0
        span_total = 0
        pos_total = 0
        for token in tokens:
            score = _score_token(lower, token)
            if score is None:
                break
            tier, boundary, span, pos = score
            tier_total += tier
            boundary_total += boundary
            span_total += span
            pos_total += pos
        else:
            scored.append(
                ((tier_total, boundary_total, span_total, pos_total, index), candidate)
            )
    scored.sort(key=lambda item: item[0])
    return [candidate for _score, candidate in scored]


def filter_with_fzf(
    candidates: Sequence[str],
    query: str,
    *,
    fzf_bin: str | None = None,
    timeout_s: float = FZF_FILTER_TIMEOUT_S,
) -> list[str] | None:
    """Filter *candidates* via ``fzf --read0 --print0 --filter <query>``.

    Returns ``None`` when ``fzf`` is unavailable, times out, or exits with an
    error (``returncode >= 2``) so callers can fall back to the built-in
    matcher. Exit code ``1`` (no match) returns ``[]``.
    """
    if not candidates:
        return []
    if not query.strip():
        return list(candidates)
    binary = fzf_bin if fzf_bin is not None else shutil.which("fzf")
    if not binary:
        return None
    sanitized_to_original: dict[str, str] = {}
    sanitized: list[str] = []
    for item in candidates:
        cleaned = item.replace("\0", "")
        if cleaned and cleaned not in sanitized_to_original:
            sanitized_to_original[cleaned] = item
            sanitized.append(cleaned)
    if not sanitized:
        return []
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"FZF_DEFAULT_OPTS", "FZF_DEFAULT_OPTS_FILE"}
    }
    try:
        completed = subprocess.run(  # noqa: S603  # nosec B603 - fixed args, no shell
            [binary, "--read0", "--print0", "--tiebreak=index", "--filter", query],
            input="\0".join(sanitized) + "\0",
            capture_output=True,
            encoding="utf-8",
            env=env,
            text=True,
            check=False,
            timeout=timeout_s,
        )
    except OSError, subprocess.TimeoutExpired, UnicodeError:
        return None
    if completed.returncode == 0:
        seen: set[str] = set()
        matched: list[str] = []
        for item in completed.stdout.split("\0"):
            original = sanitized_to_original.get(item)
            if original is not None and original not in seen:
                seen.add(original)
                matched.append(original)
        return matched
    if completed.returncode == 1:
        return []
    return None


_WORD_BOUNDARY_CHARS = frozenset({" ", "-", "/", "\\", "_"})


def _is_word_boundary(text: str, index: int) -> bool:
    return index == 0 or text[index - 1] in _WORD_BOUNDARY_CHARS


def _score_token(lower_text: str, token: str) -> tuple[int, int, int, int] | None:
    """Return ``(tier, boundary_penalty, span, start_pos)`` or ``None``."""
    best_sub: tuple[int, int] | None = None
    start = 0
    while True:
        pos = lower_text.find(token, start)
        if pos < 0:
            break
        boundary = 0 if _is_word_boundary(lower_text, pos) else 1
        candidate = (boundary, pos)
        if best_sub is None or candidate < best_sub:
            best_sub = candidate
        if boundary == 0:
            break
        start = pos + 1
    if best_sub is not None:
        return (0, best_sub[0], len(token), best_sub[1])
    best_seq: tuple[int, int, int] | None = None
    first_char = token[0]
    rest = token[1:]
    search_from = 0
    while True:
        first = lower_text.find(first_char, search_from)
        if first < 0:
            break
        cursor = first + 1
        for ch in rest:
            found = lower_text.find(ch, cursor)
            if found < 0:
                cursor = -1
                break
            cursor = found + 1
        if cursor < 0:
            break
        boundary = 0 if _is_word_boundary(lower_text, first) else 1
        candidate = (boundary, cursor - first, first)
        if best_seq is None or candidate < best_seq:
            best_seq = candidate
        search_from = first + 1
    if best_seq is None:
        return None
    return (1, best_seq[0], best_seq[1], best_seq[2])
