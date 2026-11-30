from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from resticbackups3 import state
from resticbackups3.errors import Rbs3Error
from resticbackups3.state import State

AT = datetime(2026, 11, 29, 4, 0, 2, tzinfo=UTC)


def test_round_trip(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    st = State()
    st.record(state.BACKUP, AT, "WARNING")
    st.record(state.PRUNE, AT, "OK")
    state.save(path, st)
    assert oct(path.stat().st_mode & 0o777) == "0o644"
    back = state.load(path)
    assert back == st
    assert back.last_at(state.PRUNE) == AT and back.last(state.CHECK) is None
    assert '"last_backup"' in path.read_text()


def test_missing_file_is_an_empty_state(tmp_path: Path) -> None:
    assert state.load(tmp_path / "state.json") == State()


@pytest.mark.parametrize(
    "text",
    [
        "{",
        "[]",
        '{"last_prune": "yesterday"}',
        '{"last_prune": {"at": "2026-11-29T04:00:00"}}',  # no status
        '{"last_prune": {"at": "2026-11-29T04:00:00", "status": "OK"}}',  # no timezone
        '{"last_prune": {"at": "not a date", "status": "OK"}}',
        '{"last_prune": {"at": 20261129, "status": "OK"}}',  # not a string
        '{"last_prune": {"at": "2026-11-29T04:00:00+00:00", "status": "banana"}}',
        '{"last_prune": {"at": "2026-11-29T04:00:00+00:00", "status": []}}',
    ],
)
def test_damaged_file(tmp_path: Path, text: str) -> None:
    path = tmp_path / "state.json"
    path.write_text(text)
    with pytest.raises(Rbs3Error, match="is damaged"):
        state.load(path)


def test_unknown_keys_are_ignored() -> None:
    assert state.parse('{"future_key": 1}') == State()
