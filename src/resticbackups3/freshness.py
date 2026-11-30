"""`[freshness_check]`: warn when the newest file matching a pattern is too old.

Made for a database dump that another job writes before the backup (Immich's own DB backup, for
one): a stale dump means the backup holds an old copy of the database. Only ever a warning.
"""

from __future__ import annotations

import glob
import os
import time

from resticbackups3.config import Freshness


def _age(hours: float) -> str:
    return f"{hours:.0f} h" if hours < 48 else f"{hours / 24:.1f} days"


def check(fc: Freshness, now: float | None = None) -> str | None:
    """A warning when nothing matches, or the newest match is older than `max_age_h`."""
    now = time.time() if now is None else now
    newest: tuple[float, str] | None = None
    for path in glob.glob(fc.glob, recursive=True):  # `**` spans directories
        try:
            if not os.path.isfile(path):
                continue
            mtime = os.stat(path).st_mtime
        except OSError:  # removed or unreadable between glob and stat
            continue
        if newest is None or mtime > newest[0]:
            newest = (mtime, path)
    if newest is None:
        return f"freshness check: no file matches {fc.glob}"
    age_h = (now - newest[0]) / 3600
    if age_h > fc.max_age_h:
        return (
            f"freshness check: the newest match, {newest[1]}, is {_age(age_h)} old "
            f"(more than {fc.max_age_h:g} h); did the job that writes it run?"
        )
    return None
