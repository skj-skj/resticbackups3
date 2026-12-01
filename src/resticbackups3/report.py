"""The result of one run, and the text it is shown as on the console and in the log.

One model, several renderings: the console summary, the log and the email's text part share
`render_text`; the email's HTML part (htmlreport.py) renders the same Report.
"""

from __future__ import annotations

import enum
import socket
import zoneinfo
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any


class Status(enum.Enum):
    """Worst first is the higher `rank`. The exit codes follow restic's (0 / 3 / 1)."""

    OK = (0, 0)
    WARNING = (1, 3)
    FAILED = (2, 1)

    @property
    def rank(self) -> int:
        return self.value[0]

    @property
    def exit_code(self) -> int:
        return self.value[1]


# --- formatting ----------------------------------------------------------------------------------


def zone(name: str) -> tzinfo:
    """The configured timezone, or this system's when `name` is empty."""
    if name:
        return zoneinfo.ZoneInfo(name)
    local = datetime.now().astimezone().tzinfo
    assert local is not None
    return local


def human_bytes(n: float) -> str:
    """1536 -> `1.5 KiB`; binary units, as restic prints them."""
    if abs(n) < 1024:
        return f"{n:.0f} B"
    for unit in ("KiB", "MiB", "GiB"):
        n /= 1024
        if abs(n) < 1024:
            return f"{n:.1f} {unit}"
    return f"{n / 1024:.1f} TiB"


def human_duration(seconds: float) -> str:
    """252 -> `4m 12s`; 3725 -> `1h 2m`; 360 -> `6m`; 9 -> `9s`. A zero second part is left out."""
    s = max(0, round(seconds))
    h, rest = divmod(s, 3600)
    m, s = divmod(rest, 60)
    if h:
        return f"{h}h {m}m" if m else f"{h}h"
    if m:
        return f"{m}m {s}s" if s else f"{m}m"
    return f"{s}s"


def count(n: int) -> str:
    return f"{n:,}"


def short_id(snapshot_id: str) -> str:
    return snapshot_id[:8]


def progress_text(verb: str, msg: Mapping[str, Any], files_key: str, bytes_key: str) -> str:
    """`<verb>… 42% · 12,034/28,410 files · 31.2 GiB/74.0 GiB · ETA 6m` from a restic `status`
    message, whose `files_key` and `bytes_key` count what is done so far.

    The totals are missing while restic is still scanning, and restic 0.16 sends no restore
    status at all, so each part shows only when known.
    """
    head = f"{verb}…"
    if "percent_done" in msg:
        head += f" {float(msg['percent_done']) * 100:.0f}%"
    parts = [head]
    if "total_files" in msg:
        parts.append(f"{count(msg.get(files_key, 0))}/{count(msg['total_files'])} files")
    if "total_bytes" in msg:
        parts.append(f"{human_bytes(msg.get(bytes_key, 0))}/{human_bytes(msg['total_bytes'])}")
    if msg.get("seconds_remaining"):
        parts.append(f"ETA {human_duration(msg['seconds_remaining'])}")
    return " · ".join(parts)


# --- the model -----------------------------------------------------------------------------------


Rows = list[tuple[str, str]]


@dataclass
class Report:
    profile: str
    kind: str  # "backup", "restore" or "restore-test": also the log directory
    started: datetime
    finished: datetime | None = None
    status: Status = Status.OK
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    this_run: Rows = field(default_factory=list)
    maintenance: Rows = field(default_factory=list)
    repository: Rows = field(default_factory=list)
    log_path: Path | None = None
    log_tail: list[str] = field(default_factory=list)  # the log's last lines, for the email
    dry_run: bool = False
    host: str = field(default_factory=socket.gethostname)

    def _worsen(self, status: Status) -> None:
        if status.rank > self.status.rank:
            self.status = status

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)
        self._worsen(Status.WARNING)

    def fail(self, msg: str) -> None:
        self.errors.append(msg)
        self._worsen(Status.FAILED)

    @property
    def tz(self) -> tzinfo:
        """The timezone the run's times are shown in: the one it started in."""
        return self.started.tzinfo or zone("")

    @property
    def duration(self) -> float:
        end = self.finished or self.started
        return (end - self.started).total_seconds()

    @property
    def title(self) -> str:
        """`rbs3 mycoolimmich backup`, or `rbs3 mycoolimmich backup (dry run)`: a dry run's report
        must not pass for a real one."""
        return f"rbs3 {self.profile} {self.kind}" + (" (dry run)" if self.dry_run else "")

    def subject(self) -> str:
        """`[OK] rbs3 mycoolimmich backup · 2026-11-29 · 4m 12s · host`."""
        return (
            f"[{self.status.name}] {self.title} · "
            f"{self.started:%Y-%m-%d} · {human_duration(self.duration)} · {self.host}"
        )


def section(title: str, rows: Rows) -> list[str]:
    """`title:` and one `  key  value` line per row, the keys padded to one width."""
    if not rows:
        return []
    width = max(len(k) for k, _ in rows)
    return [f"{title}:", *(f"  {k.ljust(width)}  {v}" for k, v in rows)]


def _bullets(title: str, items: list[str]) -> list[str]:
    # An item may hold its own list (bullet_list); its lines stay indented under it.
    return [f"{title}:", *("  - " + x.replace("\n", "\n    ") for x in items)] if items else []


def render_text(r: Report) -> str:
    """The plain-text summary: the console prints it at the end, and the log ends with it."""
    lines = [r.subject(), f"Started {r.started:%Y-%m-%d %H:%M:%S %Z}"]
    for block in (
        section("This run", r.this_run),
        section("Maintenance", r.maintenance),
        section("Repository", r.repository),
        _bullets("Errors", r.errors),
        _bullets("Warnings", r.warnings),
    ):
        if block:
            lines += ["", *block]
    if r.log_path is not None:
        lines += ["", f"Log: {r.log_path}"]
    return "\n".join(lines) + "\n"
