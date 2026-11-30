from __future__ import annotations

from pathlib import Path

import pytest

from resticbackups3 import restic
from resticbackups3.errors import Rbs3Error
from resticbackups3.tests.conftest import FakeRestic

VALUES = {
    "RESTIC_REPOSITORY": "s3:https://h/b",
    "AWS_ACCESS_KEY_ID": "ak",
    "AWS_SECRET_ACCESS_KEY": "sk",
    "RESTIC_PASSWORD": "pw",
    "AWS_DEFAULT_REGION": "auto",
    "SMTP_PASSWORD": "never-for-restic",
}


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("restic 0.16.4 compiled with go1.21.6 on linux/amd64\n", (0, 16, 4)),
        ("restic 0.18.0 (v0.18.0-0-g1234) compiled with go1.24 on linux/arm64", (0, 18, 0)),
        ("something else", None),
    ],
)
def test_parse_version(text: str, expected: restic.Version | None) -> None:
    assert restic.parse_version(text) == expected


def test_version_without_a_number_is_an_error(fake_restic: FakeRestic) -> None:
    fake_restic.answer("version", stdout="garbage\n")
    with pytest.raises(Rbs3Error, match="gave no version"):
        restic.version()


@pytest.mark.usefixtures("no_restic")
def test_missing_binary() -> None:
    with pytest.raises(restic.NotInstalled):
        restic.run(["version"])


def test_binary_that_cannot_run_is_an_error_not_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary = tmp_path / "restic"
    binary.write_text("not a program")
    binary.chmod(0o644)
    monkeypatch.setattr(restic, "BINARY", str(binary))
    with pytest.raises(Rbs3Error, match="cannot be run") as exc:
        restic.run(["version"])
    assert not isinstance(exc.value, restic.NotInstalled)


def test_environment_has_only_the_profile_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RESTIC_PASSWORD_FILE", "/elsewhere")
    monkeypatch.setenv("AWS_PROFILE", "other")
    monkeypatch.setenv("HOME", "/home/x")
    env = restic.environment(VALUES)
    assert env["HOME"] == "/home/x"
    assert {k for k in env if k.startswith(("RESTIC_", "AWS_"))} == set(restic.ENV_KEYS)
    assert "SMTP_PASSWORD" not in env


def test_open_repo_passes_the_keys(fake_restic: FakeRestic) -> None:
    state, _ = restic.open_repo(VALUES)
    assert state is restic.RepoState.OK
    call = fake_restic.calls[-1]
    assert call["args"] == ["cat", "config"]
    assert call["env"]["RESTIC_PASSWORD"] == "pw"


@pytest.mark.parametrize(
    ("rc", "stderr", "state"),
    [
        (0, "", restic.RepoState.OK),
        (12, "Fatal: wrong password or no key found\n", restic.RepoState.WRONG_PASSWORD),
        (1, "Fatal: wrong password or no key found\n", restic.RepoState.WRONG_PASSWORD),  # 0.16
        (
            10,
            "Fatal: repository does not exist: unable to open config file\n",
            restic.RepoState.MISSING,
        ),
        (
            1,
            "Fatal: unable to open config file: Stat: The specified key does not exist.\n"
            "Is there a repository at the following location?\ns3:https://h/b\n",
            restic.RepoState.MISSING,
        ),
        (1, "Fatal: unable to open repository: connection refused\n", restic.RepoState.ERROR),
    ],
)
def test_classify_open(rc: int, stderr: str, state: restic.RepoState) -> None:
    assert restic.classify_open(restic.Result(rc, "", stderr)) is state


def test_init_repo_failure_shows_the_stderr_tail(fake_restic: FakeRestic) -> None:
    fake_restic.answer("init", rc=1, stderr="line1\nFatal: create repository failed\n")
    with pytest.raises(Rbs3Error, match="create repository failed"):
        restic.init_repo(VALUES)


def test_tail_keeps_the_last_lines() -> None:
    r = restic.Result(1, "out", "\n".join(f"l{i}" for i in range(10)) + "\n")
    assert r.tail(2) == "l8\nl9"
    assert restic.Result(1, "only stdout\n", "").tail() == "only stdout"
