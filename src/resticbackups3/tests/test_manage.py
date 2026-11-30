from __future__ import annotations

import shutil
import stat
from pathlib import Path
from typing import Any

import pytest

from resticbackups3 import cli, config, cron, paths, profile, validate
from resticbackups3.tests.conftest import FakePrompter
from resticbackups3.tests.test_backup import VALUES, make_profile
from resticbackups3.tests.test_mailer import VALUES as SMTP

NO_TTY = FakePrompter([], interactive=False)


class Checks:
    """Stands in for validate.run_all; remembers how it was called."""

    def __init__(self) -> None:
        self.result = True
        self.calls: list[dict[str, Any]] = []

    def __call__(self, values: dict[str, str], *a: object, **k: Any) -> bool:
        self.calls.append({"values": values, **k})
        return self.result


@pytest.fixture(autouse=True)
def checks(monkeypatch: pytest.MonkeyPatch) -> Checks:
    fake = Checks()
    monkeypatch.setattr(validate, "run_all", fake)
    return fake


def _saved_env(name: str = "demo") -> dict[str, str]:
    return profile.load_env(name)


# --- update-profile ------------------------------------------------------------------------------


def test_update_profile_changes_only_what_is_given(
    tmp_path: Path, checks: Checks, capsys: pytest.CaptureFixture[str]
) -> None:
    make_profile(tmp_path)
    f = tmp_path / "new.env"
    f.write_text("AWS_ACCESS_KEY_ID=AKIANEWKEY99\nAWS_SECRET_ACCESS_KEY=new-secret-value\n")
    rc = cli.main(["update-profile", "demo", "--env-file", str(f)], prompter=NO_TTY)
    assert rc == 0
    saved = _saved_env()
    assert saved["AWS_ACCESS_KEY_ID"] == "AKIANEWKEY99"
    assert saved["AWS_SECRET_ACCESS_KEY"] == "new-secret-value"
    assert saved["RESTIC_PASSWORD"] == VALUES["RESTIC_PASSWORD"]
    assert checks.calls[0]["values"] == saved  # the merged result is what was checked
    out = capsys.readouterr().out
    assert "AKIA…99 (changed)" in out and "new-secret-value" not in out
    assert "AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY changed" in out
    mode = stat.S_IMODE(paths.profile_paths("demo").env.stat().st_mode)
    assert mode == 0o600


def test_update_profile_with_nothing_new_saves_nothing(
    tmp_path: Path, checks: Checks, capsys: pytest.CaptureFixture[str]
) -> None:
    make_profile(tmp_path)
    flag = ["--restic-repository", VALUES["RESTIC_REPOSITORY"]]
    assert cli.main(["update-profile", "demo", *flag], prompter=NO_TTY) == 0
    assert "Nothing changed." in capsys.readouterr().out
    assert checks.calls == []


def test_update_profile_without_a_source_or_terminal_is_an_error(tmp_path: Path) -> None:
    make_profile(tmp_path)
    assert cli.main(["update-profile", "demo"], prompter=NO_TTY) == 1


def test_update_profile_can_turn_mail_off(tmp_path: Path) -> None:
    make_profile(tmp_path, env=VALUES | SMTP)
    assert cli.main(["update-profile", "demo", "--smtp-server", ""], prompter=NO_TTY) == 0
    assert _saved_env() == VALUES | {"AWS_DEFAULT_REGION": "auto"}


def test_update_profile_failed_checks_save_nothing(tmp_path: Path, checks: Checks) -> None:
    make_profile(tmp_path)
    checks.result = False
    flag = ["--restic-password", "typo-password"]
    assert cli.main(["update-profile", "demo", *flag], prompter=NO_TTY) == 1
    assert _saved_env()["RESTIC_PASSWORD"] == VALUES["RESTIC_PASSWORD"]


def test_update_profile_warns_that_the_repository_password_stays(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    make_profile(tmp_path)
    flag = ["--restic-password", "another-password"]
    assert cli.main(["update-profile", "demo", *flag], prompter=NO_TTY) == 0
    err = capsys.readouterr().err
    assert "restic key passwd" in err and "end up in shell" in err


def test_update_profile_interactive_enter_keeps_each_value(tmp_path: Path) -> None:
    make_profile(tmp_path)
    p = FakePrompter(
        [
            ("repository", ""),
            ("access key id [AKIA…7Q, Enter keeps it]", ""),
            ("secret access key [s3cr…ue, Enter keeps it]", "rotated-secret"),
            ("password [********, Enter keeps it]", ""),
            ("region", ""),
            ("email reports", False),
            ("Check and save", True),
        ]
    )
    assert cli.main(["update-profile", "demo"], prompter=p) == 0
    p.done()
    assert _saved_env() == VALUES | {
        "AWS_SECRET_ACCESS_KEY": "rotated-secret",
        "AWS_DEFAULT_REGION": "auto",
    }


def test_update_profile_no_at_the_question_saves_nothing(tmp_path: Path) -> None:
    make_profile(tmp_path)
    p = FakePrompter([("Check and save", False)])
    flag = ["--aws-access-key-id", "AKIAOTHER1234"]
    assert cli.main(["update-profile", "demo", *flag], prompter=p) == 130
    assert _saved_env()["AWS_ACCESS_KEY_ID"] == VALUES["AWS_ACCESS_KEY_ID"]


def test_update_profile_of_a_missing_profile(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["update-profile", "nope", "--env-var"], prompter=NO_TTY) == 1
    assert "no profile 'nope'" in capsys.readouterr().err


# --- update-config -------------------------------------------------------------------------------


def test_update_config_from_a_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    make_profile(tmp_path)
    f = tmp_path / "new.toml"
    f.write_text(f'[backup]\nsources = ["{tmp_path}"]\n[retention]\nkeep_daily = 9\n')
    assert cli.main(["update-config", "demo", "--config", str(f)], prompter=NO_TTY) == 0
    cfg = config.load_file(paths.profile_paths("demo").config)
    assert cfg.retention.keep_daily == 9 and cfg.backup.sources == [str(tmp_path)]
    assert "9 daily" in capsys.readouterr().out
    assert cli.main(["update-config", "demo", "--config", str(f)], prompter=NO_TTY) == 0
    assert "Nothing changed." in capsys.readouterr().out


def test_update_config_asks_with_the_current_values(tmp_path: Path) -> None:
    make_profile(tmp_path, "[retention]\nkeep_daily = 3\n[restore]\nmax_age_h = 1.5\n")
    before = config.load_file(paths.profile_paths("demo").config)
    answers: list[tuple[str, str | bool]] = [
        ("Keep the paths to back up", True),
        ("Exclude pattern", ""),
        ("CACHEDIR", True),
        ("one filesystem", False),
        ("keep: daily", ""),
        ("keep: weekly", "8"),
        ("keep: monthly", ""),
        ("keep: yearly", ""),
        ("Prune at most", ""),
        ("weekday", ""),
        ("Share", ""),
        ("Timezone", ""),
        ("log files", ""),
        ("Send mail on", ""),
        ("restore --test", ""),
        ("restore test", ""),
        ("too old", False),
        ("Save these settings?", True),
    ]
    p = FakePrompter(answers)
    assert cli.main(["update-config", "demo"], prompter=p) == 0
    p.done()
    after = config.load_file(paths.profile_paths("demo").config)
    assert after.retention.keep_weekly == 8
    after.retention.keep_weekly = before.retention.keep_weekly
    assert after == before  # every Enter kept the value, 1.5 h included


def test_update_config_replaces_a_broken_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    p = make_profile(tmp_path)
    p.config.write_text("[backup\n")
    f = tmp_path / "new.toml"
    f.write_text(f'[backup]\nsources = ["{tmp_path}"]\n')
    assert cli.main(["update-config", "demo", "--config", str(f)], prompter=NO_TTY) == 0
    assert "not valid TOML" in capsys.readouterr().err
    assert config.load_file(p.config).backup.sources == [str(tmp_path)]


def test_update_config_without_a_file_or_terminal(tmp_path: Path) -> None:
    make_profile(tmp_path)
    assert cli.main(["update-config", "demo"], prompter=NO_TTY) == 1


# --- doctor --------------------------------------------------------------------------------------


def test_doctor_all_good(
    tmp_path: Path, checks: Checks, capsys: pytest.CaptureFixture[str]
) -> None:
    make_profile(tmp_path)
    cli.main(["cronjob", "demo", "@daily"])
    capsys.readouterr()
    assert cli.main(["doctor", "demo"], prompter=NO_TTY) == 0
    assert checks.calls[0]["read_only"] is True  # creates no repository, sends no mail
    out = capsys.readouterr().out
    assert "config.toml is valid" in out and "cron job(s): backup" in out


def test_doctor_finds_local_problems(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    p = make_profile(tmp_path)
    (tmp_path / "src").rmdir()
    p.state.mkdir(parents=True, exist_ok=True)
    p.state_file.write_text("{")
    cron.write("demo", {cron.BACKUP: cron.Entry(cron.BACKUP, "@daily", "/gone/python")})
    assert cli.main(["doctor", "demo"], prompter=NO_TTY) == 1
    out = capsys.readouterr().out
    assert "does not exist on this machine" in out
    assert "state.json cannot be read" in out
    assert "/gone/python, which no longer exists" in out


def test_doctor_fails_when_a_remote_check_does(tmp_path: Path, checks: Checks) -> None:
    make_profile(tmp_path)
    checks.result = False
    assert cli.main(["doctor", "demo"], prompter=NO_TTY) == 1


# --- delete-profile ------------------------------------------------------------------------------


def test_delete_profile(
    tmp_path: Path, rbs3_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    p = make_profile(tmp_path)
    p.log.mkdir(parents=True, exist_ok=True)
    cli.main(["cronjob", "demo", "@daily"])
    make_profile(tmp_path, name="other")
    capsys.readouterr()
    prompter = FakePrompter([("Delete profile demo?", True)])
    assert cli.main(["delete-profile", "demo"], prompter=prompter) == 0
    prompter.done()
    assert not p.etc.exists() and not p.state.exists() and not p.log.exists()
    assert not cron.cron_file("demo").exists()
    assert profile.exists("other")
    captured = capsys.readouterr()
    assert VALUES["RESTIC_REPOSITORY"] in captured.err  # the alert names what is kept
    assert "RESTIC_PASSWORD" in captured.err


def test_delete_profile_no_keeps_everything(tmp_path: Path) -> None:
    p = make_profile(tmp_path)
    assert cli.main(["delete-profile", "demo"], prompter=FakePrompter([("Delete", False)])) == 130
    assert p.env.exists()


def test_delete_profile_without_a_terminal_needs_yes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    p = make_profile(tmp_path)
    with pytest.raises(SystemExit) as exc:
        cli.main(["delete-profile", "demo"], prompter=NO_TTY)
    assert exc.value.code == 2
    assert "give --yes" in capsys.readouterr().err
    assert cli.main(["delete-profile", "demo", "--yes"], prompter=NO_TTY) == 0
    assert not p.etc.exists()


def test_delete_profile_waits_for_no_run(tmp_path: Path) -> None:
    from resticbackups3 import lock

    p = make_profile(tmp_path)
    with lock.hold(p.lock, "demo"):
        assert cli.main(["delete-profile", "demo", "--yes"], prompter=NO_TTY) == 75
    assert p.env.exists()


def test_delete_profile_with_a_damaged_env(tmp_path: Path) -> None:
    p = make_profile(tmp_path)
    p.env.write_text("this is not KEY=VALUE\n")
    assert cli.main(["delete-profile", "demo", "--yes"], prompter=NO_TTY) == 0
    assert not p.etc.exists()


def test_delete_profile_removes_a_cron_file_left_behind(tmp_path: Path) -> None:
    p = make_profile(tmp_path)
    cli.main(["cronjob", "demo", "@daily"])
    shutil.rmtree(p.etc)
    assert cli.main(["delete-profile", "demo", "--yes"], prompter=NO_TTY) == 0
    assert not cron.cron_file("demo").exists()


def test_delete_a_missing_profile(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["delete-profile", "nope", "--yes"], prompter=NO_TTY) == 1
    assert "no profile 'nope'" in capsys.readouterr().err
