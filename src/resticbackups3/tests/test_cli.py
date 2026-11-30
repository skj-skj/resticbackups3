from __future__ import annotations

import os
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from resticbackups3 import __version__, cli, profile, validate
from resticbackups3.tests.conftest import FakePrompter

REPO = "s3:https://acct.r2.cloudflarestorage.com/bucket"


class Checks:
    """Stands in for validate.run_all: the checks have their own tests; here they pass unless a
    test says otherwise, and `ran` tells whether init got that far."""

    def __init__(self) -> None:
        self.result = True
        self.ran = False

    def __call__(self, *a: object, **k: object) -> bool:
        self.ran = True
        return self.result


@pytest.fixture(autouse=True)
def checks(monkeypatch: pytest.MonkeyPatch) -> Checks:
    fake = Checks()
    monkeypatch.setattr(validate, "run_all", fake)
    return fake


def _env_file(tmp_path: Path, extra: str = "") -> Path:
    f = tmp_path / "in.env"
    f.write_text(
        f"RESTIC_REPOSITORY={REPO}\nAWS_ACCESS_KEY_ID=AKIAEXAMPLE7Q\n"
        "AWS_SECRET_ACCESS_KEY='s3cr3t/with+chars'\nRESTIC_PASSWORD='pa ss'\n" + extra
    )
    return f


def _config_file(tmp_path: Path) -> Path:
    f = tmp_path / "in.toml"
    f.write_text('[backup]\nsources = ["/srv/data"]\n[retention]\nkeep_daily = 3\n')
    return f


def _init_args(tmp_path: Path, *extra: str) -> list[str]:
    return [
        "init",
        "demo",
        "--env-file",
        str(_env_file(tmp_path)),
        "--config",
        str(_config_file(tmp_path)),
        *extra,
    ]


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out.strip() == f"rbs3 {__version__}"


def test_no_args_prints_help(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main([]) == 0
    assert "usage: rbs3" in capsys.readouterr().out


def test_unknown_option_is_usage_error() -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["--nope"])
    assert exc.value.code == 2


def test_python_m() -> None:
    out = subprocess.run(
        [sys.executable, "-m", "resticbackups3", "--version"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert out.startswith("rbs3 ")


@pytest.mark.parametrize("name", ["Bad", "list"])
def test_init_rejects_bad_profile_name(name: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["init", name])
    assert exc.value.code == 2
    assert name in capsys.readouterr().err


def test_init_from_files_without_tty(tmp_path: Path, rbs3_root: Path) -> None:
    rc = cli.main(
        [
            "init",
            "demo",
            "--envFile",
            str(_env_file(tmp_path)),
            "--config",
            str(_config_file(tmp_path)),
        ],
        prompter=FakePrompter([], interactive=False),
    )
    assert rc == 0
    etc = rbs3_root / "etc/resticbackups3/demo"
    assert stat.S_IMODE((etc / ".env").stat().st_mode) == 0o600
    assert stat.S_IMODE((etc / "config.toml").stat().st_mode) == 0o644
    saved = profile.read_env_file(etc / ".env")
    assert saved == {
        "RESTIC_REPOSITORY": REPO,
        "AWS_ACCESS_KEY_ID": "AKIAEXAMPLE7Q",
        "AWS_SECRET_ACCESS_KEY": "s3cr3t/with+chars",
        "RESTIC_PASSWORD": "pa ss",
        "AWS_DEFAULT_REGION": "auto",
    }
    cfg = tomllib.loads((etc / "config.toml").read_text())
    assert cfg["backup"]["sources"] == ["/srv/data"]
    assert cfg["retention"]["keep_daily"] == 3


def test_init_refuses_existing_profile(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    args = _init_args(tmp_path)
    assert cli.main(args, prompter=FakePrompter([], interactive=False)) == 0
    assert cli.main(args, prompter=FakePrompter([], interactive=False)) == 1
    assert "already exists" in capsys.readouterr().err


def test_init_env_var_and_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rbs3_root: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("RESTIC_REPOSITORY", REPO)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAEXAMPLE7Q")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "env-secret")
    rc = cli.main(
        [
            "init",
            "demo",
            "--env-var",
            "--restic-password=flagpw",
            "--config",
            str(_config_file(tmp_path)),
        ],
        prompter=FakePrompter([], interactive=False),
    )
    assert rc == 0
    err = capsys.readouterr().err
    assert "--restic-password" in err  # the shell-history warning
    assert "/var/log/auth.log" in err  # the sudo re-run logs the whole command line
    saved = profile.read_env_file(rbs3_root / "etc/resticbackups3/demo/.env")
    assert saved["RESTIC_PASSWORD"] == "flagpw"
    assert saved["AWS_SECRET_ACCESS_KEY"] == "env-secret"


def test_init_missing_key_without_tty_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    f = tmp_path / "in.env"
    f.write_text(f"RESTIC_REPOSITORY={REPO}\n")
    rc = cli.main(
        ["init", "demo", "--env-file", str(f), "--config", str(_config_file(tmp_path))],
        prompter=FakePrompter([], interactive=False),
    )
    assert rc == 1
    assert "missing AWS_ACCESS_KEY_ID" in capsys.readouterr().err
    assert not profile.exists("demo")


def test_init_without_config_and_tty_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = cli.main(
        ["init", "demo", "--env-file", str(_env_file(tmp_path))],
        prompter=FakePrompter([], interactive=False),
    )
    assert rc == 1
    assert "--config FILE" in capsys.readouterr().err


def test_init_bad_config_saves_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text('[backup]\nsources = ["relative"]\n')
    rc = cli.main(
        ["init", "demo", "--env-file", str(_env_file(tmp_path)), "--config", str(bad)],
        prompter=FakePrompter([], interactive=False),
    )
    assert rc == 1
    assert "must be an absolute path" in capsys.readouterr().err
    assert not profile.exists("demo")


def test_init_asks_before_checking_and_saving_on_tty(tmp_path: Path, checks: Checks) -> None:
    p = FakePrompter([("save this profile", False)])
    rc = cli.main(
        _init_args(tmp_path),
        prompter=p,
    )
    p.done()
    assert rc == cli.EXIT_CANCELLED  # the user said no: not a failure
    assert not profile.exists("demo")
    assert not checks.ran  # so no repository was created either


def test_init_yes_skips_the_question(tmp_path: Path) -> None:
    p = FakePrompter([])
    rc = cli.main(
        _init_args(tmp_path, "--yes"),
        prompter=p,
    )
    assert rc == 0


def test_init_fully_interactive(rbs3_root: Path) -> None:
    p = FakePrompter(
        [
            ("repository", REPO),
            ("access key id", "AKIAEXAMPLE7Q"),
            ("secret access key", "sk"),
            ("password", "pw"),
            ("region", ""),
            ("Configure email", False),
            ("Path to back up", "/srv/a"),
            ("Path to back up", ""),
            ("Exclude pattern", ""),
            ("CACHEDIR.TAG", True),
            ("one filesystem", False),
            ("daily", ""),
            ("weekly", ""),
            ("monthly", ""),
            ("yearly", ""),
            ("every N days", ""),
            ("weekday", ""),
            ("read back", ""),
            ("Timezone", ""),
            ("log files", ""),
            ("mail on", ""),
            ("restore --test", ""),
            ("latest snapshot", ""),
            ("too old", False),
            ("save this profile", True),
        ]
    )
    assert cli.main(["init", "demo"], prompter=p) == 0
    p.done()
    assert profile.exists("demo")


def test_sudo_argv_uses_this_python() -> None:
    cmd = cli.sudo_argv(["init", "demo", "--env-var"], ["RESTIC_PASSWORD", "AWS_ACCESS_KEY_ID"])
    assert cmd == [
        "sudo",
        "--preserve-env=RESTIC_PASSWORD,AWS_ACCESS_KEY_ID",
        sys.executable,
        "-m",
        "resticbackups3",
        "init",
        "demo",
        "--env-var",
    ]
    assert cli.sudo_argv(["init", "x"], [])[:2] == ["sudo", sys.executable]


def test_elevate_reexecs_through_sudo(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.delenv("RBS3_NO_SUDO")
    monkeypatch.delenv("RBS3_ROOT")
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(cli.shutil, "which", lambda _: "/usr/bin/sudo")

    def fake_exec(_file: str, argv: list[str]) -> None:
        calls.append(argv)
        raise SystemExit(0)

    monkeypatch.setattr(os, "execvp", fake_exec)
    with pytest.raises(SystemExit):
        cli.main(["init", "demo"])
    assert calls == [cli.sudo_argv(["init", "demo"], [])]


def test_elevate_reports_refused_preserve_env(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("RBS3_NO_SUDO")
    monkeypatch.setenv("RESTIC_PASSWORD", "x")
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(cli.shutil, "which", lambda _: "/usr/bin/sudo")
    refused = subprocess.CompletedProcess(
        [], 1, stderr="sudo: sorry, you are not allowed to preserve the environment\n"
    )
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: refused)
    assert cli.main(["init", "demo", "--env-var"]) == 1
    assert "use --env-file FILE or the prompts" in capsys.readouterr().err


def test_elevate_keeps_rbs3_root(monkeypatch: pytest.MonkeyPatch, rbs3_root: Path) -> None:
    """sudo drops the environment: without RBS3_ROOT the root run would write the real /etc."""
    runs: list[list[str]] = []
    execs: list[list[str]] = []
    monkeypatch.delenv("RBS3_NO_SUDO")
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(cli.shutil, "which", lambda _: "/usr/bin/sudo")

    def fake_run(argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        runs.append(argv)
        return subprocess.CompletedProcess(argv, 0, stderr="")

    def fake_exec(_file: str, argv: list[str]) -> None:
        execs.append(argv)
        raise SystemExit(0)

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    monkeypatch.setattr(os, "execvp", fake_exec)
    with pytest.raises(SystemExit):
        cli.main(["init", "demo"])
    assert runs == [["sudo", "--preserve-env=RBS3_ROOT", "true"]]
    assert execs == [cli.sudo_argv(["init", "demo"], ["RBS3_ROOT"])]


def test_elevate_refused_preserve_env_names_rbs3_root(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("RBS3_NO_SUDO")
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setattr(cli.shutil, "which", lambda _: "/usr/bin/sudo")
    refused = subprocess.CompletedProcess(
        [], 1, stderr="sudo: sorry, you are not allowed to preserve the environment\n"
    )
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: refused)
    assert cli.main(["init", "demo"]) == 1
    err = capsys.readouterr().err
    assert "RBS3_ROOT cannot be passed on" in err
    assert "--env-var" not in err


class _EofPrompter(FakePrompter):
    def ask(self, question: str, default: str | None = None) -> str:
        raise EOFError  # what rich's Prompt raises on Ctrl+D


def test_ctrl_d_at_a_prompt_cancels(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["init", "demo"], prompter=_EofPrompter([])) == cli.EXIT_CANCELLED
    assert "cancelled" in capsys.readouterr().err
    assert not profile.exists("demo")


def test_bad_port_is_an_error_not_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    extra = "SMTP_SERVER=s\nSMTP_PORT=²\nSMTP_USER=u\nSMTP_PASSWORD=p\nMAIL_TO=a@b.c\n"
    rc = cli.main(
        [
            "init",
            "demo",
            "--env-file",
            str(_env_file(tmp_path, extra)),
            "--config",
            str(_config_file(tmp_path)),
        ],
        prompter=FakePrompter([], interactive=False),
    )
    assert rc == 1
    assert "SMTP_PORT must be a port number" in capsys.readouterr().err


@pytest.mark.parametrize("yes", [False, True])
def test_failed_checks_save_nothing_without_a_tty(
    tmp_path: Path, checks: Checks, capsys: pytest.CaptureFixture[str], yes: bool
) -> None:
    checks.result = False
    args = _init_args(tmp_path, *(["--yes"] if yes else []))
    assert cli.main(args, prompter=FakePrompter([], interactive=False)) == 1
    assert "checks failed, nothing saved" in capsys.readouterr().err
    assert not profile.exists("demo")


def test_failed_checks_can_be_saved_anyway_on_a_tty(tmp_path: Path, checks: Checks) -> None:
    checks.result = False
    p = FakePrompter([("save this profile", True), ("Save the profile anyway", True)])
    assert cli.main(_init_args(tmp_path), prompter=p) == 0
    p.done()
    assert profile.exists("demo")
