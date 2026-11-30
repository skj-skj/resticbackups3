"""The log file every run writes, whatever the console shows.

/var/log/resticbackups3/<profile>/<kind>/<YYYY-MM-DDTHH-MM-SS>.txt: timestamped steps, the restic
commands (never their environment), exit codes and stderr tails. Every line goes through
`redact`, so a secret that turns up in restic's output is still kept out of the file.
"""

from __future__ import annotations

import os
import time
from collections import deque
from collections.abc import Iterable
from datetime import datetime, tzinfo
from pathlib import Path
from types import TracebackType
from typing import TextIO

from resticbackups3 import paths

LOG_MODE = 0o640
SUFFIX = ".txt"
# A shorter value (a weak RESTIC_PASSWORD like `rbs3`) would also match ordinary words such as
# the `rbs3` tag, and turn the log into stars. The log is root's (0640) either way.
MIN_SECRET_LEN = 6
TAIL_LINES = 40  # kept in memory for the report mail of a run that went wrong


def redact(text: str, secrets: Iterable[str]) -> str:
    """`text` with every secret value replaced by `***` (longest first, so none is left half)."""
    for s in sorted({s for s in secrets if len(s) >= MIN_SECRET_LEN}, key=len, reverse=True):
        text = text.replace(s, "***")
    return text


class RunLog:
    def __init__(self, f: TextIO, path: Path, secrets: Iterable[str], tz: tzinfo) -> None:
        self._f = f
        self.path = path
        self._secrets = [s for s in secrets if s]
        self._tz = tz
        self._tail: deque[str] = deque(maxlen=TAIL_LINES)

    def redact(self, text: str) -> str:
        return redact(text, self._secrets)

    def line(self, msg: str) -> None:
        stamp = datetime.now(self._tz).strftime("%H:%M:%S")
        text = self.redact(msg)
        lines = text.splitlines() or [""]
        written = [f"{stamp} {lines[0]}", *(f"         {x}" for x in lines[1:])]
        self._f.write("".join(f"{x}\n" for x in written))
        self._f.flush()  # a run killed halfway still leaves what it got to
        self._tail.extend(written)

    def tail(self) -> list[str]:
        """The last TAIL_LINES lines written so far, as they are in the file."""
        return list(self._tail)

    def close(self) -> None:
        self._f.close()

    def __enter__(self) -> RunLog:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()


def open_log(log_dir: Path, secrets: Iterable[str], tz: tzinfo, now: datetime) -> RunLog:
    """Create a new log file in `log_dir`, named after `now`; never reuses an existing name."""
    paths.ensure_dir(log_dir, paths.LOG_DIR_MODE)
    base = now.astimezone(tz).strftime("%Y-%m-%dT%H-%M-%S")
    for n in range(1000):
        path = log_dir / f"{base}{'' if n == 0 else f'-{n}'}{SUFFIX}"
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, LOG_MODE)
        except FileExistsError:
            continue
        os.fchmod(fd, LOG_MODE)  # whatever the umask
        if os.geteuid() == 0:
            os.fchown(fd, 0, 0)
        return RunLog(os.fdopen(fd, "w", encoding="utf-8"), path, secrets, tz)
    raise FileExistsError(f"no free log file name for {base} in {log_dir}")


def remove_old(log_dir: Path, keep_days: int, now: float | None = None) -> list[Path]:
    """Delete this directory's log files last changed more than `keep_days` days ago."""
    cutoff = (time.time() if now is None else now) - keep_days * 86400
    removed = []
    for path in log_dir.glob(f"*{SUFFIX}"):
        try:
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()
                removed.append(path)
        except FileNotFoundError:
            pass
    return sorted(removed)
