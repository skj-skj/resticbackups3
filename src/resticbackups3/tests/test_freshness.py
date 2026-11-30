from __future__ import annotations

import gzip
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


# --- the restored copy (restore --test) -----------------------------------------------------------


def _restored(root: Path, rel: str, data: bytes) -> None:
    path = root / rel.lstrip("/")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def test_restored_copy_passes(tmp_path: Path) -> None:
    _restored(tmp_path, "/srv/b/db.sql.gz", gzip.compress(b"SELECT 1;"))
    assert freshness.check_restored(Freshness("/srv/b/*.sql.gz"), tmp_path) is None


def test_restored_copy_missing(tmp_path: Path) -> None:
    problem = freshness.check_restored(Freshness("/srv/b/*.sql.gz"), tmp_path) or ""
    assert "no file matching /srv/b/*.sql.gz was restored" in problem


def test_restored_copy_empty(tmp_path: Path) -> None:
    _restored(tmp_path, "/srv/b/db.sql", b"")
    problem = freshness.check_restored(Freshness("/srv/b/*.sql"), tmp_path)
    assert problem == "freshness check: the restored copy of /srv/b/db.sql is empty"


def test_restored_copy_that_does_not_unpack(tmp_path: Path) -> None:
    _restored(tmp_path, "/srv/b/db.sql.gz", gzip.compress(b"SELECT 1;" * 100)[:20])
    problem = freshness.check_restored(Freshness("/srv/b/*.sql.gz"), tmp_path) or ""
    assert problem.startswith(
        "freshness check: the restored copy of /srv/b/db.sql.gz does not unpack"
    )


def test_the_root_is_not_read_as_a_pattern(tmp_path: Path) -> None:
    root = tmp_path / "scratch[1]"
    _restored(root, "/srv/db.sql", b"x")
    assert freshness.check_restored(Freshness("/srv/*.sql"), root) is None


def test_gzip_problem(tmp_path: Path) -> None:
    good, bad = tmp_path / "good.gz", tmp_path / "bad.gz"
    good.write_bytes(gzip.compress(b"x" * 10))
    bad.write_bytes(b"not gzip at all")
    assert freshness.gzip_problem(str(good)) is None
    assert freshness.gzip_problem(str(bad))
