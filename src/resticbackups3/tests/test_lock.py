from __future__ import annotations

import os
from pathlib import Path

import pytest

from resticbackups3 import lock
from resticbackups3.errors import Rbs3Error


def test_second_holder_is_refused_until_the_first_lets_go(tmp_path: Path) -> None:
    path = tmp_path / "run" / "lock" / "rbs3-demo.lock"
    with (
        lock.hold(path, "demo"),
        pytest.raises(lock.Locked, match="'demo' is still going"),
        lock.hold(path, "demo"),
    ):
        pass
    with lock.hold(path, "demo"):  # free again
        assert path.read_text().strip().isdigit()


def test_a_symlink_at_the_lock_path_is_refused(tmp_path: Path) -> None:
    victim = tmp_path / "victim"
    victim.write_text("precious\n")
    lock_path = tmp_path / "rbs3-demo.lock"
    lock_path.symlink_to(victim)
    with pytest.raises(Rbs3Error, match="cannot open the lock file"), lock.hold(lock_path, "demo"):
        pass
    assert victim.read_text() == "precious\n"


@pytest.mark.skipif(os.geteuid() == 0, reason="root opens any file")
def test_an_unopenable_lock_is_an_rbs3_error(tmp_path: Path) -> None:
    path = tmp_path / "rbs3-demo.lock"
    path.write_text("")
    path.chmod(0)
    with pytest.raises(Rbs3Error, match="cannot open the lock file"), lock.hold(path, "demo"):
        pass
