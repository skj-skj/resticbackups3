from __future__ import annotations

import json
import os
import sys
from collections.abc import Iterator
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pytest

from resticbackups3 import ui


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
    ui.set_quiet(False)  # --silent is process-wide; one test's must not reach the next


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


_FAKE_RESTIC = """\
import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, "calls.jsonl"), "a") as log:
    env = {k: v for k, v in os.environ.items() if k.startswith(("RESTIC_", "AWS_"))}
    log.write(json.dumps({"args": sys.argv[1:], "env": env}) + "\\n")
with open(os.path.join(here, "answers.json")) as f:
    answer = json.load(f).get(sys.argv[1], {"rc": 0})
if "--target" in sys.argv:  # a restore: make the files it was told to, under the target
    target = sys.argv[sys.argv.index("--target") + 1]
    for rel, text in answer.get("create", {}).items():
        path = os.path.join(target, rel.lstrip("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
sys.stdout.write(answer.get("stdout", ""))
sys.stderr.write(answer.get("stderr", ""))
sys.exit(answer.get("rc", 0))
"""


class FakeRestic:
    """A `restic` on PATH that answers each subcommand as told and logs how it was called."""

    def __init__(self, bin_dir: Path) -> None:
        self.dir = bin_dir
        self.answers: dict[str, dict[str, object]] = {
            "version": {"stdout": "restic 0.17.3 compiled with go1.23.3 on linux/amd64\n"}
        }
        script = bin_dir / "restic"
        script.write_text(f"#!{sys.executable}\n{_FAKE_RESTIC}")
        script.chmod(0o755)
        self._save()

    def _save(self) -> None:
        (self.dir / "answers.json").write_text(json.dumps(self.answers))

    def answer(
        self,
        command: str,
        rc: int = 0,
        stdout: str = "",
        stderr: str = "",
        create: dict[str, str] | None = None,
    ) -> None:
        """How `restic <command>` answers. `create` maps paths (under `--target`) to the text
        of the files a restore makes there."""
        self.answers[command] = {"rc": rc, "stdout": stdout, "stderr": stderr}
        if create:
            self.answers[command]["create"] = create
        self._save()

    @property
    def calls(self) -> list[dict[str, Any]]:
        log = self.dir / "calls.jsonl"
        if not log.exists():
            return []
        return [json.loads(line) for line in log.read_text().splitlines()]


@pytest.fixture
def fake_restic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeRestic:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return FakeRestic(bin_dir)


@pytest.fixture
def no_restic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """restic is not installed: rbs3 runs a path where there is no file."""
    monkeypatch.setattr("resticbackups3.restic.BINARY", str(tmp_path / "no-such-restic"))


def mail_parts(msg: EmailMessage) -> tuple[str, str]:
    """The text and the HTML part of a report mail."""
    text, html = (part.get_content() for part in msg.iter_parts())
    return text, html
