from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def rbs3_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Every test gets its own /etc, /var/lib and /var/log, and never calls sudo."""
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setenv("RBS3_ROOT", str(root))
    monkeypatch.setenv("RBS3_NO_SUDO", "1")
    for key in (
        "RESTIC_REPOSITORY",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "RESTIC_PASSWORD",
        "AWS_DEFAULT_REGION",
        "SMTP_SERVER",
        "SMTP_PORT",
        "SMTP_SECURITY",
        "SMTP_USER",
        "SMTP_PASSWORD",
        "MAIL_TO",
        "MAIL_FROM",
    ):
        monkeypatch.delenv(key, raising=False)
    yield root


class FakePrompter:
    """Answers questions from a script: each answer is matched to a question by a substring."""

    def __init__(self, answers: list[tuple[str, str | bool]], interactive: bool = True) -> None:
        self.answers = list(answers)
        self._interactive = interactive
        self.asked: list[str] = []
        self.confirmed_secrets: list[str] = []  # secrets asked with confirm=True

    @property
    def interactive(self) -> bool:
        return self._interactive

    def _next(self, question: str) -> str | bool:
        self.asked.append(question)
        if not self.answers:
            raise AssertionError(f"unexpected question: {question!r}")
        expect, answer = self.answers.pop(0)
        assert expect in question, f"expected a question about {expect!r}, got {question!r}"
        return answer

    def ask(self, question: str, default: str | None = None) -> str:
        answer = self._next(question)
        assert isinstance(answer, str)
        return default if answer == "" and default is not None else answer

    def secret(self, question: str, confirm: bool = False) -> str:
        if confirm:
            self.confirmed_secrets.append(question)
        answer = self._next(question)
        assert isinstance(answer, str)
        return answer

    def confirm(self, question: str, default: bool) -> bool:
        answer = self._next(question)
        assert isinstance(answer, bool)
        return answer

    def done(self) -> None:
        assert not self.answers, f"questions never asked: {self.answers}"
