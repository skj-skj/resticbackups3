"""Where a restore writes, so that it never overwrites anything.

A source comes back at its own path when nothing is there or it is an empty directory, and
otherwise next to it, at `<path>-<4 random letters>` (`dump.sql` -> `dump-uiop.sql`). The path is
claimed with an exclusive create, so a race cannot make two restores share one. Nothing here
deletes data, except `remove_tree` on a scratch directory rbs3 made itself.
"""

from __future__ import annotations

import enum
import os
import secrets
import shutil
import stat
import string
import tempfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, NamedTuple

from resticbackups3.report import human_bytes
from resticbackups3.restic import parse_time

SUFFIX_LEN = 4
SPACE_MARGIN = 1.02  # free space needed per byte restored: a little for the filesystem's own use

Letters = Callable[[], str]


class Where(enum.Enum):
    MISSING = "missing"  # nothing there (its parents may be missing too)
    EMPTY = "empty"  # an empty directory, and the source is a directory
    BUSY = "busy"  # anything else: a restore there could overwrite something


def where(path: Path, *, is_file: bool) -> Where:
    """What is at `path` now. A symlink counts as something, whatever it points to."""
    if not os.path.lexists(path):
        return Where.MISSING
    if not is_file and path.is_dir() and not path.is_symlink() and not any(path.iterdir()):
        return Where.EMPTY
    return Where.BUSY


def random_letters() -> str:
    return "".join(secrets.choice(string.ascii_lowercase) for _ in range(SUFFIX_LEN))


def suffixed(path: Path, letters: str, *, is_file: bool) -> Path:
    """`/srv/foo` -> `/srv/foo-uiop`; a file keeps its extensions: `dump.sql.gz` ->
    `dump-uiop.sql.gz`, but `.env` -> `.env-uiop` (a leading dot is not an extension)."""
    name = path.name
    if is_file:
        dot = name.find(".", 1)
        if dot > 0:
            return path.with_name(f"{name[:dot]}-{letters}{name[dot:]}")
    return path.with_name(f"{name}-{letters}")


def free_suffixed(path: Path, *, is_file: bool, letters: Letters = random_letters) -> Path:
    """A suffixed name next to `path` that nothing uses yet."""
    while True:
        candidate = suffixed(path, letters(), is_file=is_file)
        if not os.path.lexists(candidate):
            return candidate


def plan(path: Path, *, is_file: bool, letters: Letters = random_letters) -> tuple[Where, Path]:
    """What is at `path`, and where the restore would go: `path` itself, or a free suffixed
    name when something is in the way."""
    state = where(path, is_file=is_file)
    if state is Where.BUSY:
        return state, free_suffixed(path, is_file=is_file, letters=letters)
    return state, path


def _create(path: Path, *, is_file: bool) -> None:
    """Make `path` (an empty dir, or an empty file to rename over); FileExistsError if taken."""
    if is_file:
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600))
    else:
        path.mkdir(mode=0o700)  # the snapshot's own mode is set once the restore is done


class Claim(NamedTuple):
    path: Path
    made: bool  # created by `claim`, so `release` may remove it again


def claim(base: Path, planned: Path, *, is_file: bool, letters: Letters = random_letters) -> Claim:
    """Take the restore's destination for a source whose own path is `base`: `planned` (from
    `plan`) if it is still free, `base` if it is an empty dir, else a new free suffixed name.

    Missing parents are created. The returned path exists and is empty; `made` says whether
    this call created it (it did not when it is the empty dir `base`).
    """
    if planned == base and where(base, is_file=is_file) is Where.EMPTY:
        return Claim(base, made=False)
    base.parent.mkdir(parents=True, exist_ok=True)
    candidate = planned
    while True:
        try:
            _create(candidate, is_file=is_file)
            return Claim(candidate, made=True)
        except FileExistsError:
            candidate = free_suffixed(base, is_file=is_file, letters=letters)


def release(c: Claim) -> None:
    """Undo a `claim` whose restore failed: remove what it made, but only while still empty,
    so a partial restore stays for the user to look at."""
    if not c.made:
        return
    try:
        if c.path.is_dir() and not c.path.is_symlink():
            c.path.rmdir()  # refuses a dir that is not empty
        elif c.path.is_file() and c.path.stat().st_size == 0:
            c.path.unlink()
    except OSError:
        pass


# --- free space ----------------------------------------------------------------------------------


def existing_ancestor(path: Path) -> Path:
    """`path`, or the nearest of its parents that exists (`/` always does)."""
    while not path.exists() and path != path.parent:
        path = path.parent
    return path


def space_problems(needs: Sequence[tuple[Path, int]]) -> list[str]:
    """One line per filesystem that lacks room for what is restored onto it (with
    SPACE_MARGIN). `needs` pairs each destination with the bytes going there."""
    per_fs: dict[int, tuple[Path, int]] = {}
    for dest, size in needs:
        anchor = existing_ancestor(dest)
        dev = anchor.stat().st_dev
        seen, total = per_fs.get(dev, (anchor, 0))
        per_fs[dev] = (seen, total + size)
    problems = []
    for anchor, total in per_fs.values():
        need = int(total * SPACE_MARGIN)
        free = shutil.disk_usage(anchor).free
        if free < need:
            problems.append(
                f"not enough free space at {anchor}: the restore needs {human_bytes(need)}, "
                f"{human_bytes(free)} is free"
            )
    return problems


# --- the restored directory itself ---------------------------------------------------------------

# Go's os.FileMode keeps these bits apart from the permission bits.
_GO_SETUID, _GO_SETGID, _GO_STICKY = 1 << 23, 1 << 22, 1 << 20


def posix_mode(go_mode: int) -> int:
    """The chmod bits of a restic node's Go `mode`."""
    mode = go_mode & 0o777
    for go_bit, bit in ((_GO_SETUID, stat.S_ISUID), (_GO_SETGID, stat.S_ISGID)):
        if go_mode & go_bit:
            mode |= bit
    if go_mode & _GO_STICKY:
        mode |= stat.S_ISVTX
    return mode


def copy_metadata(path: Path, node: dict[str, Any]) -> None:
    """Give the directory `path` the mode, owner and mtime its snapshot node had.

    `restic restore <snapshot>:<dir>` restores what is inside the dir, not the dir itself, so
    it would keep the mode it was made with. The owner is set only as root, like restic does.
    """
    if os.geteuid() == 0 and "uid" in node and "gid" in node:
        os.chown(path, int(node["uid"]), int(node["gid"]), follow_symlinks=False)
    if "mode" in node:
        os.chmod(path, posix_mode(int(node["mode"])))
    if "mtime" in node:
        mtime = parse_time(str(node["mtime"])).timestamp()
        os.utime(path, (mtime, mtime), follow_symlinks=False)


# --- scratch space -------------------------------------------------------------------------------


def remove_tree(path: Path) -> None:
    """Delete a scratch tree rbs3 made, even where a restored mode (a 0555 dir) forbids it."""

    def make_writable(_fn: Any, failed: str, _exc: BaseException) -> None:
        parent = os.path.dirname(failed)
        os.chmod(parent, stat.S_IRWXU)
        if os.path.isdir(failed) and not os.path.islink(failed):
            os.chmod(failed, stat.S_IRWXU)
            shutil.rmtree(failed, onexc=make_writable)
        else:
            os.unlink(failed)

    if os.path.lexists(path):
        shutil.rmtree(path, onexc=make_writable)


@contextmanager
def scratch_dir(parent: Path, prefix: str) -> Iterator[Path]:
    """A new private (0700) directory in `parent`, removed with all it holds afterwards."""
    parent.mkdir(parents=True, exist_ok=True)
    path = Path(tempfile.mkdtemp(prefix=prefix, dir=parent))
    try:
        yield path
    finally:
        remove_tree(path)
