"""A profile's snapshots: listing them, picking one, and what a path in one holds.

Snapshots are selected by the profile's tag only, never by host, so a restore on a new machine
finds them. Everything here works on restic 0.16: the sizes come from `restic ls --json`, which
0.16 has, and not from the snapshot `summary` (0.17) or `stats` of a subfolder (refused).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from pathlib import PurePosixPath
from typing import Any

from resticbackups3 import job, profile, restic, ui
from resticbackups3.errors import Rbs3Error
from resticbackups3.report import count, human_bytes, short_id
from resticbackups3.restic import parse_time
from resticbackups3.runner import Run

LATEST = "latest"
SHOWN = 10  # snapshots listed before the "restore latest?" question


@dataclass(frozen=True)
class Snapshot:
    id: str
    time: datetime
    host: str
    paths: list[str]
    size: int | None = None  # what the backup read; restic ≥ 0.17 only

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Snapshot:
        summary = data.get("summary")
        size = summary.get("total_bytes_processed") if isinstance(summary, dict) else None
        return cls(
            id=str(data["id"]),
            time=parse_time(str(data["time"])),
            host=str(data.get("hostname", "")),
            paths=[str(p) for p in data.get("paths", [])],
            size=size if isinstance(size, int) else None,
        )

    @property
    def short(self) -> str:
        return short_id(self.id)

    def describe(self, tz: tzinfo) -> str:
        """`a1b2c3d4, 2026-11-29 04:00, host`."""
        return f"{self.short}, {self.time.astimezone(tz):%Y-%m-%d %H:%M}, {self.host}"


def parse_list(doc: Any) -> list[Snapshot]:
    """`restic snapshots --json` as Snapshots, oldest first."""
    if not isinstance(doc, list):
        raise Rbs3Error("restic gave no snapshot list")
    try:
        snaps = [Snapshot.from_json(d) for d in doc]
    except (KeyError, TypeError, ValueError) as e:
        raise Rbs3Error(f"restic gave a snapshot list rbs3 cannot read ({e})") from None
    return sorted(snaps, key=lambda s: s.time)


def list_args(name: str) -> list[str]:
    return ["snapshots", "--json", "--tag", profile.snapshot_tag(name)]


def from_result(r: restic.Result, repo: str) -> list[Snapshot]:
    """The snapshots a `list_args` run found, oldest first; an Rbs3Error saying why it failed."""
    if r.returncode != 0:
        raise Rbs3Error(
            restic.open_problem(r, repo) or f"could not list the snapshots: {r.tail(2)}"
        )
    return parse_list(restic.json_or_none(r))


def none_yet(name: str) -> str:
    tag = profile.snapshot_tag(name)
    return f"the repository has no snapshot tagged {tag} yet; run `rbs3 backup {name}` first"


def list_for(run: Run) -> list[Snapshot]:
    """The run's profile's snapshots, oldest first; an Rbs3Error when there are none."""
    name = run.report.profile
    snaps = from_result(run.call(list_args(name)), run.values["RESTIC_REPOSITORY"])
    if not snaps:
        raise Rbs3Error(none_yet(name))
    return snaps


def _columns(cells: list[list[str]]) -> list[str]:
    """Rows of cells as lines, each column as wide as its widest cell."""
    widths = [max(len(row[i]) for row in cells) for i in range(len(cells[0]))]
    return [
        "  ".join(c.ljust(w) for c, w in zip(row, widths, strict=True)).rstrip() for row in cells
    ]


def table(snaps: list[Snapshot], tz: tzinfo, *, numbered: bool = False) -> list[str]:
    """`snaps` as aligned lines under a header, newest first. With `numbered`, a `#` column
    counts from 1 (the latest); the size column shows only when restic gave sizes (≥ 0.17)."""
    sized = any(s.size is not None for s in snaps)

    def row(n: str, id_: str, date: str, host: str, size: str) -> list[str]:
        return [*([n] if numbered else []), id_, date, host, *([size] if sized else [])]

    cells = [row("#", "ID", "Date", "Host", "Size")]
    for n, s in enumerate(reversed(snaps), 1):
        size = human_bytes(s.size) if s.size is not None else "?"
        cells.append(row(str(n), s.short, f"{s.time.astimezone(tz):%Y-%m-%d %H:%M}", s.host, size))
    return _columns(cells)


def pick(snaps: list[Snapshot], answer: str, shown: int) -> Snapshot:
    """The snapshot an answer names: a number from a `table` of the newest `shown`, or the
    start of an ID (of any snapshot, shown or not)."""
    if answer.isascii() and answer.isdigit() and 1 <= int(answer) <= min(shown, len(snaps)):
        return snaps[-int(answer)]
    return find(snaps, answer)


def find(snaps: list[Snapshot], ref: str) -> Snapshot:
    """`latest` (in any case), or the one snapshot whose ID starts with `ref`."""
    if ref.lower() == LATEST:
        return snaps[-1]
    matches = [s for s in snaps if s.id.startswith(ref.lower())] if ref else []
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise Rbs3Error(f"no snapshot of this profile has an ID starting with {ref!r}")
    raise Rbs3Error(f"{ref!r} is the start of {len(matches)} snapshot IDs; give more of it")


# --- what a path in a snapshot holds -------------------------------------------------------------


@dataclass
class Scan:
    """What `restic ls` showed under some paths: their own nodes, and the files' total size."""

    roots: dict[str, dict[str, Any]] = field(default_factory=dict)
    sizes: dict[str, int] = field(default_factory=dict)  # bytes of the files under each root

    @property
    def size(self) -> int:
        return sum(self.sizes.values())


def _under(path: str, roots: Iterable[str]) -> str | None:
    """The root that `path` is, or is inside of."""
    p = PurePosixPath(path)
    for root in roots:
        if p == PurePosixPath(root) or PurePosixPath(root) in p.parents:
            return root
    return None


def scan(run: Run, snapshot_id: str, roots: list[str]) -> Scan:
    """`restic ls --json --recursive <snapshot> <roots…>`, summed as it streams: a big library lists
    millions of nodes, which must not all be held at once."""
    out = Scan()
    run.step(f"Reading the file list of snapshot {short_id(snapshot_id)}…")

    def on_message(msg: dict[str, Any]) -> None:
        if msg.get("struct_type") != "node" or "path" not in msg:
            return
        root = _under(str(msg["path"]), roots)
        if root is None:
            return
        if msg["path"] == root:
            out.roots[root] = msg
        if msg.get("type") == "file":
            out.sizes[root] = out.sizes.get(root, 0) + int(msg.get("size", 0))

    # Without --recursive, ls lists only a dir and what is directly in it.
    r = run.call_stream(["ls", "--json", "--recursive", snapshot_id, *roots], on_message)
    if r.returncode != 0:
        raise Rbs3Error(f"could not list snapshot {short_id(snapshot_id)}: {r.tail(2)}")
    return out


# --- rbs3 snapshots ------------------------------------------------------------------------------


def show(name: str) -> int:
    """`rbs3 snapshots <profile>`: every snapshot of the profile, newest first.

    Only reads, so it takes no lock and writes no log: it may run beside a backup.
    """
    p = profile.require(name)
    values = profile.load_env(name)
    r = restic.run(list_args(name), values, timeout=restic.REPO_TIMEOUT)
    snaps = from_result(r, values["RESTIC_REPOSITORY"])
    if not snaps:
        ui.info(none_yet(name))
        return 0
    for line in table(snaps, job.profile_zone(p)):
        ui.info(line)
    ui.info(
        f"\n{count(len(snaps))} snapshot(s). Restore one with "
        f"`rbs3 restore {name} --snapshot <ID>`; the start of an ID is enough."
    )
    return 0
