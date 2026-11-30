from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from resticbackups3 import restic, snapshots
from resticbackups3.errors import Rbs3Error
from resticbackups3.snapshots import Snapshot

IST = timezone(timedelta(hours=5, minutes=30))


def snap_json(
    id_: str, when: str, host: str = "vps", paths: list[str] | None = None, **extra: Any
) -> dict[str, Any]:
    return {"id": id_, "time": when, "hostname": host, "paths": paths or ["/srv/a"], **extra}


def test_parse_time_takes_nanoseconds_and_z() -> None:
    assert restic.parse_time("2026-11-30T08:07:04.076015613Z") == datetime(
        2026, 11, 30, 8, 7, 4, 76015, UTC
    )
    assert restic.parse_time("2026-11-29T04:00:02+05:30") == datetime(2026, 11, 29, 4, 0, 2, 0, IST)


def test_parse_list_sorts_oldest_first_and_reads_the_size() -> None:
    doc = [
        snap_json("bb" * 32, "2026-11-29T04:00:00Z", summary={"total_bytes_processed": 2048}),
        snap_json("aa" * 32, "2026-11-28T04:00:00Z"),  # restic 0.16: no summary
    ]
    older, newer = snapshots.parse_list(doc)
    assert (older.short, older.size) == ("aaaaaaaa", None)
    assert (newer.short, newer.size) == ("bbbbbbbb", 2048)


@pytest.mark.parametrize(
    "doc", [None, {"id": 1}, [{"time": "2026-11-29T04:00:00Z"}], [{"id": "x", "time": "never"}]]
)
def test_parse_list_rejects_what_it_cannot_read(doc: Any) -> None:
    with pytest.raises(Rbs3Error):
        snapshots.parse_list(doc)


def _snaps() -> list[Snapshot]:
    return snapshots.parse_list(
        [
            snap_json("a1b2" + "0" * 60, "2026-11-27T04:00:00Z"),
            snap_json("a1c3" + "0" * 60, "2026-11-28T04:00:00Z"),
            snap_json("ffee" + "0" * 60, "2026-11-29T04:00:00Z"),
        ]
    )


def test_find() -> None:
    snaps = _snaps()
    assert snapshots.find(snaps, "latest").short == "ffee0000"
    assert snapshots.find(snaps, "LATEST").short == "ffee0000"
    assert snapshots.find(snaps, "A1B2").short == "a1b20000"  # IDs are hex: case does not matter
    with pytest.raises(Rbs3Error, match="start of 2 snapshot IDs"):
        snapshots.find(snaps, "a1")
    with pytest.raises(Rbs3Error, match="no snapshot of this profile"):
        snapshots.find(snaps, "beef")
    with pytest.raises(Rbs3Error, match="no snapshot"):
        snapshots.find(snaps, "")


def test_describe_uses_the_timezone() -> None:
    s = Snapshot("a1b2c3d4e5", datetime(2026, 11, 28, 22, 30, tzinfo=UTC), "vps", ["/srv"])
    assert s.describe(IST) == "a1b2c3d4, 2026-11-29 04:00, vps"


def _two(size: int | None = None) -> list[Snapshot]:
    when = datetime(2026, 11, 28, 22, 30, tzinfo=UTC)
    return [
        Snapshot("0ld" + "0" * 61, when - timedelta(days=1), "old-host", ["/srv"]),
        Snapshot("ae1" + "0" * 61, when, "vps", ["/srv"], size),
    ]


def test_table_newest_first_without_sizes() -> None:
    """restic 0.16 gives no sizes: no Size column."""
    assert snapshots.table(_two(), IST) == [
        "ID        Date              Host",
        "ae100000  2026-11-29 04:00  vps",
        "0ld00000  2026-11-28 04:00  old-host",
    ]


def test_table_numbered_with_sizes() -> None:
    assert snapshots.table(_two(1536), IST, numbered=True) == [
        "#  ID        Date              Host      Size",
        "1  ae100000  2026-11-29 04:00  vps       1.5 KiB",
        "2  0ld00000  2026-11-28 04:00  old-host  ?",
    ]


def test_pick_takes_a_number_or_an_id() -> None:
    snaps = _snaps()  # oldest first: a1b2…, a1c3…, ffee…
    assert snapshots.pick(snaps, "1", shown=10).short == "ffee0000"  # 1 = the latest
    assert snapshots.pick(snaps, "3", shown=10).short == "a1b20000"
    assert snapshots.pick(snaps, "a1c", shown=10).short == "a1c30000"
    with pytest.raises(Rbs3Error, match="no snapshot"):
        snapshots.pick(snaps, "4", shown=10)  # not on the list, and no ID starts with 4
    with pytest.raises(Rbs3Error, match="no snapshot"):
        snapshots.pick(snaps, "3", shown=2)  # only 2 were shown


def test_under() -> None:
    roots = ["/srv/a", "/srv/ab"]
    assert snapshots._under("/srv/a", roots) == "/srv/a"
    assert snapshots._under("/srv/a/x/y", roots) == "/srv/a"
    assert snapshots._under("/srv/ab/x", roots) == "/srv/ab"  # not inside /srv/a
    assert snapshots._under("/srv/b", roots) is None


def ls_lines(*nodes: dict[str, Any]) -> str:
    """`restic ls --json` output: the snapshot first, then one line per node."""
    head = {"struct_type": "snapshot", "id": "ab" * 32, "paths": ["/srv/a"]}
    return "".join(json.dumps(x) + "\n" for x in (head, *nodes))


def node(path: str, kind: str = "file", size: int = 0, **extra: Any) -> dict[str, Any]:
    return {
        "struct_type": "node",
        "path": path,
        "name": path.rsplit("/", 1)[-1],
        "type": kind,
        "size": size,
        **extra,
    }
