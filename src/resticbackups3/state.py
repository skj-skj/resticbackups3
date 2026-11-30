"""`state.json`: what a profile's earlier runs did, so the next run (and `rbs3 status`) knows.

/var/lib/resticbackups3/<profile>/state.json, root's, 0644 (no secrets in it):

    {"last_backup": {"at": "2026-11-29T04:00:02+05:30", "status": "WARNING"},
     "last_prune":  {"at": "2026-11-29T04:00:02+05:30", "status": "OK"},
     "last_check":  {"at": "2026-11-29T04:00:02+05:30", "status": "OK"},
     "last_restore_test": {"at": "2026-11-29T05:00:01+05:30", "status": "OK"}}

Each `at` is the start of the run that did it (see maintenance.maintain for why), so in one run
all three are the same. `last_prune` is the last prune that succeeded: the prune rule counts days
from it, so a failed prune is tried again on the next run. `last_backup` and `last_check` keep
their failures, which is what `rbs3 status` should show.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from resticbackups3 import paths
from resticbackups3.errors import Rbs3Error
from resticbackups3.report import Status

BACKUP = "backup"
PRUNE = "prune"
CHECK = "check"
RESTORE_TEST = "restore_test"
KINDS = (BACKUP, PRUNE, CHECK, RESTORE_TEST)


def _key(kind: str) -> str:
    return f"last_{kind}"


@dataclass(frozen=True)
class Record:
    at: datetime
    status: str  # a report.Status name: OK, WARNING or FAILED

    def to_json(self) -> dict[str, str]:
        return {"at": self.at.isoformat(), "status": self.status}

    @classmethod
    def from_json(cls, data: Any) -> Record:
        if not isinstance(data, dict):
            raise ValueError("not an object")
        raw_at, status = data["at"], data["status"]
        if not isinstance(raw_at, str):
            raise ValueError(f"{raw_at!r} is not a time")
        at = datetime.fromisoformat(raw_at)
        if at.tzinfo is None:
            raise ValueError(f"{raw_at!r} has no timezone")
        if not isinstance(status, str) or status not in Status.__members__:
            raise ValueError(f"{status!r} is not one of {', '.join(Status.__members__)}")
        return cls(at, status)


@dataclass
class State:
    records: dict[str, Record] = field(default_factory=dict)

    def last(self, kind: str) -> Record | None:
        return self.records.get(kind)

    def last_at(self, kind: str) -> datetime | None:
        record = self.last(kind)
        return record.at if record else None

    def record(self, kind: str, at: datetime, status: str) -> None:
        self.records[kind] = Record(at, status)


def parse(text: str) -> State:
    """A State from state.json's text; ValueError when it is not one."""
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    try:
        records = {k: Record.from_json(data[_key(k)]) for k in KINDS if _key(k) in data}
    except KeyError as e:
        raise ValueError(f"a record has no {e}") from None
    return State(records)


def render(state: State) -> str:
    data = {_key(k): state.records[k].to_json() for k in KINDS if k in state.records}
    return json.dumps(data, indent=2) + "\n"


def load(path: Path) -> State:
    """The saved state, or an empty one when there is none yet. Rbs3Error when it is unusable."""
    if not path.exists():
        return State()
    text = paths.read_text(path, "state file")
    try:
        return parse(text)
    except ValueError as e:
        raise Rbs3Error(f"state file {path} is damaged ({e})") from None


def save(path: Path, state: State) -> None:
    try:
        paths.ensure_dir(path.parent, paths.DIR_MODE)  # gone if someone removed it by hand
        paths.atomic_write(path, render(state), paths.PUBLIC_MODE)
    except OSError as e:
        raise Rbs3Error(f"could not save {path}: {e.strerror or e}") from None
