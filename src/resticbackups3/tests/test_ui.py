from __future__ import annotations

import pytest
from rich.prompt import Prompt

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


@pytest.mark.parametrize(("typed", "asked"), [([""], 1), (["new", "new"], 2)])
def test_secret_confirms_only_what_was_typed(
    monkeypatch: pytest.MonkeyPatch, typed: list[str], asked: int
) -> None:
    """Enter at a confirmed secret (keep the saved one) is not asked for again."""
    answers = iter(typed)
    questions: list[str] = []

    def ask(question: str, **_: object) -> str:
        questions.append(question)
        return next(answers)

    monkeypatch.setattr(Prompt, "ask", staticmethod(ask))
    assert ui.TerminalPrompter().secret("Password", confirm=True) == typed[0]
    assert len(questions) == asked
