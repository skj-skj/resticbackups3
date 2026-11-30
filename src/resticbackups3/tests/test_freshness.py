from __future__ import annotations

import os
from pathlib import Path

from resticbackups3 import freshness
from resticbackups3.config import Freshness

NOW = 1_000_000.0


def _file(path: Path, age_h: float) -> None:
    path.write_text("x")
    os.utime(path, (NOW - age_h * 3600,) * 2)


def test_no_match(tmp_path: Path) -> None:
    assert "no file matches" in (freshness.check(Freshness(f"{tmp_path}/*.gz"), NOW) or "")


def test_newest_match_decides(tmp_path: Path) -> None:
    _file(tmp_path / "old.gz", 100)
    _file(tmp_path / "new.gz", 2)
    assert freshness.check(Freshness(f"{tmp_path}/*.gz", 30), NOW) is None


def test_too_old(tmp_path: Path) -> None:
    _file(tmp_path / "a.gz", 31)
    msg = freshness.check(Freshness(f"{tmp_path}/*.gz", 30), NOW) or ""
    assert "a.gz, is 31 h old (more than 30 h)" in msg
    _file(tmp_path / "a.gz", 72)
    assert "3.0 days old" in (freshness.check(Freshness(f"{tmp_path}/*.gz", 30), NOW) or "")


def test_double_star_spans_directories(tmp_path: Path) -> None:
    (tmp_path / "a" / "b").mkdir(parents=True)
    _file(tmp_path / "a" / "b" / "x.gz", 2)
    assert freshness.check(Freshness(f"{tmp_path}/**/*.gz", 30), NOW) is None


def test_directories_do_not_count(tmp_path: Path) -> None:
    (tmp_path / "dir.gz").mkdir()
    assert "no file matches" in (freshness.check(Freshness(f"{tmp_path}/*.gz"), NOW) or "")
