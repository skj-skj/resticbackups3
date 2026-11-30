from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple

import pytest

from resticbackups3 import targets
from resticbackups3.targets import Where


def _letters(*words: str) -> targets.Letters:
    it: Iterator[str] = iter(words)
    return lambda: next(it)


# --- what is there -------------------------------------------------------------------------------


def test_where(tmp_path: Path) -> None:
    assert targets.where(tmp_path / "no" / "such", is_file=False) is Where.MISSING
    empty = tmp_path / "empty"
    empty.mkdir()
    assert targets.where(empty, is_file=False) is Where.EMPTY
    assert targets.where(empty, is_file=True) is Where.BUSY  # a file cannot go where a dir is
    (empty / "x").write_text("x")
    assert targets.where(empty, is_file=False) is Where.BUSY


def test_a_dangling_symlink_is_in_the_way(tmp_path: Path) -> None:
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "nowhere")
    assert targets.where(link, is_file=False) is Where.BUSY


@pytest.mark.parametrize(
    ("path", "is_file", "expected"),
    [
        ("/srv/foo", False, "/srv/foo-uiop"),
        ("/srv/foo.d", False, "/srv/foo.d-uiop"),  # a dir has no extension
        ("/srv/dump.sql", True, "/srv/dump-uiop.sql"),
        ("/srv/dump.sql.gz", True, "/srv/dump-uiop.sql.gz"),
        ("/srv/.env", True, "/srv/.env-uiop"),
        ("/srv/README", True, "/srv/README-uiop"),
    ],
)
def test_suffixed(path: str, is_file: bool, expected: str) -> None:
    assert targets.suffixed(Path(path), "uiop", is_file=is_file) == Path(expected)


def test_random_letters() -> None:
    word = targets.random_letters()
    assert len(word) == 4 and word.isascii() and word.islower() and word.isalpha()


def test_free_suffixed_skips_names_in_use(tmp_path: Path) -> None:
    (tmp_path / "foo-aaaa").mkdir()
    (tmp_path / "foo-bbbb").write_text("")
    got = targets.free_suffixed(
        tmp_path / "foo", is_file=False, letters=_letters("aaaa", "bbbb", "cccc")
    )
    assert got == tmp_path / "foo-cccc"


def test_plan(tmp_path: Path) -> None:
    assert targets.plan(tmp_path / "new", is_file=False) == (Where.MISSING, tmp_path / "new")
    (tmp_path / "busy").mkdir()
    (tmp_path / "busy" / "x").write_text("")
    where, dest = targets.plan(tmp_path / "busy", is_file=False, letters=_letters("wxyz"))
    assert (where, dest) == (Where.BUSY, tmp_path / "busy-wxyz")


# --- claiming ------------------------------------------------------------------------------------


def test_claim_a_missing_path_creates_its_parents(tmp_path: Path) -> None:
    base = tmp_path / "srv" / "immich" / "library"
    assert targets.claim(base, base, is_file=False) == (base, True)
    assert base.is_dir() and not any(base.iterdir())


def test_claim_an_empty_dir_keeps_it(tmp_path: Path) -> None:
    (tmp_path / "e").mkdir()
    c = targets.claim(tmp_path / "e", tmp_path / "e", is_file=False)
    assert c == (tmp_path / "e", False)
    targets.release(c)  # not made by claim: kept
    assert (tmp_path / "e").is_dir()


def test_claim_a_file_makes_an_empty_placeholder(tmp_path: Path) -> None:
    base = tmp_path / "d" / "dump.sql"
    assert targets.claim(base, base, is_file=True) == (base, True)
    assert base.is_file() and base.read_text() == ""


def test_claim_takes_another_name_when_the_planned_one_was_taken(tmp_path: Path) -> None:
    """Between the plan and the restore something appeared at both names."""
    base = tmp_path / "foo"
    base.mkdir()
    (tmp_path / "foo-aaaa").mkdir()
    got, _ = targets.claim(base, tmp_path / "foo-aaaa", is_file=False, letters=_letters("bbbb"))
    assert got == tmp_path / "foo-bbbb" and got.is_dir()


def test_claim_of_a_base_that_filled_up_since_the_plan(tmp_path: Path) -> None:
    base = tmp_path / "foo"
    base.mkdir()
    (base / "new").write_text("")
    got, _ = targets.claim(base, base, is_file=False, letters=_letters("cccc"))
    assert got == tmp_path / "foo-cccc"


def test_release_removes_only_what_claim_made_and_left_empty(tmp_path: Path) -> None:
    w = tmp_path / "w"
    d = targets.claim(w / "d", w / "d", is_file=False)
    f = targets.claim(w / "f.sql", w / "f.sql", is_file=True)
    partial = targets.claim(w / "p", w / "p", is_file=False)
    (partial.path / "half").write_text("x")
    for c in (d, f, partial):
        targets.release(c)
    assert [x.name for x in w.iterdir()] == ["p"]  # a partial restore stays


# --- free space ----------------------------------------------------------------------------------


class _Usage(NamedTuple):
    total: int
    used: int
    free: int


def test_space_is_summed_per_filesystem(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(targets.shutil, "disk_usage", lambda _p: _Usage(0, 0, 2000))
    a, b = tmp_path / "a" / "deep", tmp_path / "b"  # neither exists: tmp_path is measured
    assert targets.space_problems([(a, 900), (b, 900)]) == []
    (problem,) = targets.space_problems([(a, 1000), (b, 1000)])
    assert (
        problem
        == f"not enough free space at {tmp_path}: the restore needs 2.0 KiB, 2.0 KiB is free"
    )


def test_existing_ancestor(tmp_path: Path) -> None:
    assert targets.existing_ancestor(tmp_path / "x" / "y") == tmp_path
    assert targets.existing_ancestor(Path("/no-such-rbs3-dir/x")) == Path("/")


# --- metadata ------------------------------------------------------------------------------------


def test_posix_mode() -> None:
    assert targets.posix_mode(2147484096) == 0o700  # restic's `drwx------`
    assert targets.posix_mode((1 << 31) | (1 << 20) | 0o777) == 0o1777  # /tmp: sticky
    assert targets.posix_mode((1 << 23) | (1 << 22) | 0o755) == 0o6755


def test_copy_metadata(tmp_path: Path) -> None:
    d = tmp_path / "d"
    d.mkdir(mode=0o755)
    node = {"mode": 2147484136, "mtime": "2026-11-29T04:00:02.761567859+05:30"}  # drwxr-x---
    targets.copy_metadata(d, node)
    st = d.stat()
    assert stat.S_IMODE(st.st_mode) == 0o750
    expected = datetime(2026, 11, 29, 4, 0, 2, 761567, timezone(timedelta(hours=5, minutes=30)))
    assert st.st_mtime == pytest.approx(expected.timestamp(), abs=1e-3)


# --- scratch space -------------------------------------------------------------------------------


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores modes")
def test_remove_tree_copes_with_read_only_dirs(tmp_path: Path) -> None:
    top = tmp_path / "t"
    (top / "ro" / "deeper").mkdir(parents=True)
    (top / "ro" / "deeper" / "f").write_text("x")
    (top / "ro" / "deeper").chmod(0o555)
    (top / "ro").chmod(0o500)
    targets.remove_tree(top)
    assert not top.exists()


def test_scratch_dir_is_private_and_removed(tmp_path: Path) -> None:
    with targets.scratch_dir(tmp_path / "state", "restore-test-") as d:
        assert stat.S_IMODE(d.stat().st_mode) == 0o700
        (d / "f").write_text("x")
    assert not d.exists()
    assert (tmp_path / "state").is_dir()


def test_remove_tree_of_nothing_is_fine(tmp_path: Path) -> None:
    targets.remove_tree(tmp_path / "none")  # no error
