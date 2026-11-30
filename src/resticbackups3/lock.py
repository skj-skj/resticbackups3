"""One run at a time per profile: an flock on /run/resticbackups3/rbs3-<profile>.lock.

The kernel drops an flock when its process ends, however it ends, so a crashed run never leaves
a stale lock behind. The directory is root's (0755), so no other user can take the lock first.
"""

from __future__ import annotations

import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from resticbackups3 import paths
from resticbackups3.errors import Rbs3Error


class Locked(Rbs3Error):
    """Another run of the same profile holds the lock."""


@contextmanager
def hold(path: Path, name: str) -> Iterator[None]:
    """Hold the lock at `path` for the block, or raise Locked at once if another run has it."""
    try:
        paths.ensure_dir(path.parent, paths.DIR_MODE)
        # O_NOFOLLOW: a symlink planted at `path` must not make root truncate its target.
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o644)
    except OSError as e:
        raise Rbs3Error(f"cannot open the lock file {path}: {e.strerror or e}") from None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Locked(
                f"another rbs3 run of profile {name!r} is still going (lock {path}); "
                "this run did nothing"
            ) from None
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())  # for a person looking at the file
        yield
    finally:
        os.close(fd)  # releases the lock
