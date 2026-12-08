"""Atomic file operations for pyhaul persistence."""

from __future__ import annotations

import errno
import os
from pathlib import Path

_DIR_SYNC_UNSUPPORTED = frozenset({errno.EACCES, errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP})


def ctrl_path_for(part_path: Path) -> Path:
    """Return the ``.part.ctrl`` path for a ``.part`` file."""
    return part_path.with_suffix(part_path.suffix + ".ctrl")


def write_atomic(path: Path, raw: bytes) -> None:
    """Write bytes atomically (tmp + fsync + rename).

    The directory is not synced.  A power cut can bring back the previous
    content of *path*, and for a checkpoint that is still valid.
    """
    tmp = path.with_suffix(".tmp")  # no longer than path, which is all that path_fits() checked
    with tmp.open("wb") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


def fsync_dir(directory: Path) -> None:
    """Make renames and deletions in *directory* survive a power cut.

    Does nothing where directories can't be synced: on Windows, on some
    network filesystems, and in directories without read permission.
    """
    if os.name == "nt":
        return
    try:
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as exc:
        if exc.errno not in _DIR_SYNC_UNSUPPORTED:
            raise


def remove_durably(path: Path) -> None:
    """Delete *path* if it exists, so that a power cut can't bring it back."""
    if path.exists():
        path.unlink()
        fsync_dir(path.parent)
