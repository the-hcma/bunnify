"""Replace a file in one step, so a crash never leaves half a file behind."""

from __future__ import annotations

import os
import stat
import uuid
from pathlib import Path


def write_bytes_atomic(path: Path, payload: bytes) -> None:
    """Write *payload* to *path* through a temp file in the same directory.

    The temp file is flushed to disk and then renamed over the target
    (``os.replace``), so a concurrent reader never sees a partial file and a
    crash mid-write leaves the previous contents in place. Parent directories are
    created. (The directory entry itself is not fsynced, so a power loss right
    after the rename can still lose the update.)

    A symlinked *path* (for example a file managed from a dotfiles repository) is
    written through to its target instead of being replaced by a regular file. A
    file that already exists keeps its own mode; a new file gets the default mode
    (``0o666`` less the umask, as ``write_bytes`` would give it), without touching
    the process-wide umask. On any error the temp file is removed and the error is
    raised.
    """
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        existing_mode: int | None = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        existing_mode = None
    # An existing file's mode is applied before any content is written, from an
    # owner-only start, so the copy is never readable more widely than the file it
    # replaces.
    handle = os.open(
        temp,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
        0o600 if existing_mode is not None else 0o666,
    )
    try:
        if existing_mode is not None and hasattr(os, "fchmod"):
            os.fchmod(handle, existing_mode)
        stream = os.fdopen(handle, "wb")
    except BaseException:
        os.close(handle)  # nothing owns the descriptor yet
        temp.unlink(missing_ok=True)
        raise
    try:
        with stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def write_text_atomic(path: Path, text: str, *, encoding: str = "utf-8") -> None:
    """Text form of :func:`write_bytes_atomic`."""
    write_bytes_atomic(path, text.encode(encoding))
