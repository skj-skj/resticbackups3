from __future__ import annotations

import subprocess
import sys

import pytest

from resticbackups3 import __version__
from resticbackups3.cli import main


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"rbs3 {__version__}"


def test_no_args_prints_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 0
    assert "usage: rbs3" in capsys.readouterr().out


def test_unknown_option_is_usage_error() -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--nope"])
    assert exc.value.code == 2


def test_python_m() -> None:
    out = subprocess.run(
        [sys.executable, "-m", "resticbackups3", "--version"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert out.startswith("rbs3 ")
