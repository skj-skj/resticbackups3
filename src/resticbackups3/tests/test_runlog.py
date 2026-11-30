from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

from resticbackups3 import runlog

NOW = datetime(2026, 11, 29, 4, 0, 2, tzinfo=UTC)


def test_redact_longest_first() -> None:
    secrets = ["abcdef", "abcdefghi", ""]
    assert runlog.redact("key abcdef and abcdefghi", secrets) == "key *** and ***"


def test_short_values_are_not_redacted() -> None:
    # A weak 4-letter password must not turn every `--tag rbs3` into `--tag ***`.
    assert runlog.redact("--tag rbs3", ["rbs3"]) == "--tag rbs3"


def test_log_file_name_mode_and_redaction(tmp_path: Path) -> None:
    with runlog.open_log(tmp_path / "backup", ["hunter2"], UTC, NOW) as log:
        log.line("password hunter2\nsecond line")
    assert log.path.name == "2026-11-29T04-00-02.txt"
    assert oct(log.path.stat().st_mode & 0o777) == "0o640"
    lines = log.path.read_text().splitlines()
    assert lines[0].endswith(" password ***")
    assert lines[1] == "         second line"  # continuation lines line up under the text


def test_names_never_collide(tmp_path: Path) -> None:
    first = runlog.open_log(tmp_path, [], UTC, NOW)
    second = runlog.open_log(tmp_path, [], UTC, NOW)
    first.close()
    second.close()
    assert second.path.name == "2026-11-29T04-00-02-1.txt"


def test_remove_old(tmp_path: Path) -> None:
    old, new, other = tmp_path / "old.txt", tmp_path / "new.txt", tmp_path / "keep.json"
    for f in (old, new, other):
        f.write_text("x")
    now = 100 * 86400
    os.utime(old, (now - 31 * 86400,) * 2)
    os.utime(new, (now - 29 * 86400,) * 2)
    os.utime(other, (0, 0))
    assert runlog.remove_old(tmp_path, 30, now=now) == [old]
    assert new.exists() and other.exists()


def test_tail_keeps_the_last_lines_as_written(tmp_path: Path) -> None:
    with runlog.open_log(tmp_path, ["hunter2"], UTC, NOW) as log:
        for n in range(runlog.TAIL_LINES):
            log.line(f"step {n}")
        log.line("last hunter2\nmore")
    tail = log.tail()
    assert len(tail) == runlog.TAIL_LINES
    assert tail[-2].endswith(" last ***") and tail[-1] == "         more"
    assert tail == log.path.read_text().splitlines()[-runlog.TAIL_LINES :]
