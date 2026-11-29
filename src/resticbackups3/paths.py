"""Where a profile's files live, and how they are written.

Settings go in /etc, state in /var/lib and logs in /var/log. `RBS3_ROOT` puts all three trees
under one prefix, for tests and for development without root.
"""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

APP = "resticbackups3"

DIR_MODE = 0o755
LOG_DIR_MODE = 0o750
SECRET_MODE = 0o600
PUBLIC_MODE = 0o644


def root() -> Path:
    return Path(os.environ.get("RBS3_ROOT") or "/")


def etc_base() -> Path:
    return root() / "etc" / APP


def state_base() -> Path:
    return root() / "var" / "lib" / APP


def log_base() -> Path:
    return root() / "var" / "log" / APP


@dataclass(frozen=True)
class ProfilePaths:
    name: str
    etc: Path
    state: Path
    log: Path

    @property
    def env(self) -> Path:
        return self.etc / ".env"

    @property
    def config(self) -> Path:
        return self.etc / "config.toml"


def profile_paths(name: str) -> ProfilePaths:
    return ProfilePaths(name, etc_base() / name, state_base() / name, log_base() / name)


def _own_by_root(path: Path) -> None:
    if os.geteuid() == 0:
        os.chown(path, 0, 0)


def ensure_dir(path: Path, mode: int) -> None:
    """Create `path` and its parents; set `mode` on `path` itself (and root ownership as root)."""
    path.mkdir(parents=True, exist_ok=True)
    _own_by_root(path)
    os.chmod(path, mode)


def atomic_write(path: Path, data: str, mode: int) -> None:
    """Write `data` so a crash leaves either the old file or the new one, never half of it.

    The temp file gets `mode` before any byte is written, so a secret is never readable by
    others, even briefly.
    """
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        _own_by_root(Path(tmp))
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
