"""`[freshness_check]`: warn when the newest file matching a pattern is too old.

Made for a database dump that another job writes before the backup (Immich's own DB backup, for
one): a stale dump means the backup holds an old copy of the database. Only ever a warning.

`restore --test` runs the same check against the restored copy, where it asks more: the newest
match must be there, must not be empty and, for a `.gz`, must unpack.
"""

from __future__ import annotations

import glob
import gzip
import os
import time
import zlib
from pathlib import Path

from resticbackups3.config import Freshness

_CHUNK = 1 << 20


def age_text(hours: float) -> str:
    return f"{hours:.0f} h" if hours < 48 else f"{hours / 24:.1f} days"


def newest(pattern: str) -> tuple[float, str] | None:
    """(mtime, path) of the newest regular file matching `pattern`, or None if none does."""
    found: tuple[float, str] | None = None
    for path in glob.glob(pattern, recursive=True):  # `**` spans directories
        try:
            if not os.path.isfile(path):
                continue
            mtime = os.stat(path).st_mtime
        except OSError:  # removed or unreadable between glob and stat
            continue
        if found is None or mtime > found[0]:
            found = (mtime, path)
    return found


def check(fc: Freshness, now: float | None = None) -> str | None:
    """A warning when nothing matches, or the newest match is older than `max_age_h`."""
    now = time.time() if now is None else now
    match = newest(fc.glob)
    if match is None:
        return f"freshness check: no file matches {fc.glob}"
    age_h = (now - match[0]) / 3600
    if age_h > fc.max_age_h:
        return (
            f"freshness check: the newest match, {match[1]}, is {age_text(age_h)} old "
            f"(more than {fc.max_age_h:g} h); did the job that writes it run?"
        )
    return None


def gzip_problem(path: str) -> str | None:
    """Why the gzip file at `path` does not unpack to its end, or None when it does."""
    try:
        with gzip.open(path, "rb") as f:
            while f.read(_CHUNK):
                pass
    except (OSError, EOFError, zlib.error) as e:
        return str(e) or type(e).__name__
    return None


def check_restored(fc: Freshness, root: Path) -> str | None:
    """A problem with the restored copy, under `root`, of the newest file matching `fc.glob`."""
    match = newest(glob.escape(str(root)) + fc.glob)
    if match is None:
        return f"freshness check: no file matching {fc.glob} was restored; the snapshot holds none"
    path = match[1]
    original = "/" + os.path.relpath(path, root)
    if os.path.getsize(path) == 0:
        return f"freshness check: the restored copy of {original} is empty"
    if path.endswith(".gz") and (why := gzip_problem(path)):
        return f"freshness check: the restored copy of {original} does not unpack: {why}"
    return None
