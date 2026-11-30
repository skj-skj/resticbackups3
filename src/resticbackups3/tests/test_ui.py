from __future__ import annotations

import pytest

from resticbackups3 import ui


def test_live_text_counts_the_time(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = iter([100.0, 172.0])
    monkeypatch.setattr(ui.time, "monotonic", lambda: next(clock))
    line = ui._LiveText(elapsed=True)
    line.text = "Restoring…"
    assert line.__rich__().plain == "Restoring… · 1m 12s"
    plain = ui._LiveText(elapsed=False)
    plain.text = "Backing up… 5%"
    assert plain.__rich__().plain == "Backing up… 5%"
