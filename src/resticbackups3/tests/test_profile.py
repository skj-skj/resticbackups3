from __future__ import annotations

import stat
from pathlib import Path

import pytest

from resticbackups3 import paths, profile
from resticbackups3.errors import Rbs3Error


@pytest.mark.parametrize("name", ["mycoolimmich", "a", "x1", "my-app_2", "a" * 32])
def test_valid_names(name: str) -> None:
    assert profile.check_name(name) is None


@pytest.mark.parametrize("name", ["", "-a", "_a", "A", "a b", "a/b", "a.b", "a" * 33, "é"])
def test_invalid_names(name: str) -> None:
    assert "not a valid profile name" in (profile.check_name(name) or "")


@pytest.mark.parametrize("name", ["rm", "list", "all"])
def test_reserved_names(name: str) -> None:
    assert "reserved" in (profile.check_name(name) or "")


def test_parse_env_forms() -> None:
    text = """
# comment
export A=plain
B = spaced value   # trailing comment
C='single # not a comment'
D="double \\"quoted\\" $HOME"
E=pass#word
F=
G='it'\\''s'
H= # only a comment
I=#hash-first
export	J=tab
"""
    assert profile.parse_env(text) == {
        "A": "plain",
        "B": "spaced value",
        "C": "single # not a comment",
        "D": 'double "quoted" $HOME',
        "E": "pass#word",
        "F": "",
        "G": "it's",
        "H": "",  # a shell reads `H= # x` as empty, too
        "I": "#hash-first",
        "J": "tab",
    }


@pytest.mark.parametrize("line", ["NOEQUALS", "1A=x", "A='unclosed", "A='x' extra"])
def test_parse_env_errors(line: str) -> None:
    with pytest.raises(Rbs3Error, match="line 1"):
        profile.parse_env(line)


@pytest.mark.parametrize(
    "value",
    ["simple", "", "with space", "it's", 'q"uote', "$HOME", "a#b", " lead", "trail ", "\\back"],
)
def test_env_round_trip(value: str) -> None:
    text = profile.render_env({"K": value}, ["K"])
    assert profile.parse_env(text) == {"K": value}


def test_render_env_rejects_newline() -> None:
    with pytest.raises(Rbs3Error, match="line break"):
        profile.render_env({"K": "a\nb"}, ["K"])


def _mode(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


def test_save_layout_and_modes(rbs3_root: Path) -> None:
    p = profile.save("demo", "K=v\n", "[backup]\n")
    assert p.env == rbs3_root / "etc/resticbackups3/demo/.env"
    assert p.config == rbs3_root / "etc/resticbackups3/demo/config.toml"
    assert _mode(p.env) == 0o600
    assert _mode(p.config) == 0o644
    assert _mode(p.etc) == 0o755
    assert _mode(p.state) == 0o755
    assert _mode(p.log) == 0o750
    assert p.state == rbs3_root / "var/lib/resticbackups3/demo"
    assert p.log == rbs3_root / "var/log/resticbackups3/demo"
    assert profile.exists("demo")
    assert not profile.exists("other")
    assert sorted(x.name for x in p.etc.iterdir()) == [".env", "config.toml"]  # no temp files


def test_atomic_write_replaces_and_sets_mode(tmp_path: Path) -> None:
    d = tmp_path / "d"
    d.mkdir()
    f = d / "f"
    f.write_text("old")
    f.chmod(0o644)
    paths.atomic_write(f, "new", 0o600)
    assert f.read_text() == "new"
    assert _mode(f) == 0o600
    assert [x.name for x in d.iterdir()] == ["f"]  # the temp file is gone


def test_read_env_file_accepts_a_bom(tmp_path: Path) -> None:
    f = tmp_path / "win.env"
    f.write_bytes(b"\xef\xbb\xbfRESTIC_PASSWORD=pw\r\n")
    assert profile.read_env_file(f) == {"RESTIC_PASSWORD": "pw"}


def test_read_env_file_that_is_a_directory(tmp_path: Path) -> None:
    with pytest.raises(Rbs3Error, match="is a directory"):
        profile.read_env_file(tmp_path)
