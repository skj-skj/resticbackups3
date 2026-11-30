from __future__ import annotations

import stat
import sys
from datetime import datetime
from pathlib import Path

import pytest

from resticbackups3 import cli, cron
from resticbackups3.cron import Entry
from resticbackups3.errors import Rbs3Error
from resticbackups3.tests.test_backup import VALUES, make_profile
from resticbackups3.tests.test_mailer import VALUES as SMTP

MON = datetime(2026, 11, 30, 12, 0)  # a Monday


@pytest.mark.parametrize(
    ("given", "saved"),
    [
        ("0 4 * * *", "0 4 * * *"),
        ("  0   4 * *  SUN ", "0 4 * * sun"),
        ("*/15 1-5,22 1,15 jan 1-5", "*/15 1-5,22 1,15 jan 1-5"),
        ("0 4 * * 7", "0 4 * * 7"),
        ("0-30/10 4 * * *", "0-30/10 4 * * *"),
        ("0 0 29 2 *", "0 0 29 2 *"),  # leap days come
        ("@Daily", "@daily"),
    ],
)
def test_check_schedule_accepts(given: str, saved: str) -> None:
    assert cron.check_schedule(given) == saved


@pytest.mark.parametrize(
    ("given", "why"),
    [
        ("0 4 * *", "not 5"),
        ("0 0 4 * * *", "no seconds field"),
        ("60 4 * * *", "minute '60': numbers must be 0-59"),
        ("0 24 * * *", "hour"),
        ("0 4 0 * *", "day of month '0'"),
        ("0 4 * * 8", "day of week"),
        ("0 4 * * mon-fri", "one name alone"),
        ("0 4 L * *", "day of month 'l'"),
        ("0 4 * * 1#2", "day of week"),
        ("5-1 4 * * *", "low to high"),
        ("*/0 4 * * *", "step must be 1"),
        ("5/15 * * * *", "a step goes after"),  # vixie cron refuses it
        ("0 0 30 2 *", "never runs"),  # croniter's is_valid passes it
        ("0 0 31 4,6 *", "never runs"),
        ("@reboot", "@reboot backup would"),
    ],
)
def test_check_schedule_refuses(given: str, why: str) -> None:
    with pytest.raises(Rbs3Error, match=why.replace("(", r"\(")):
        cron.check_schedule(given)


def test_next_runs_follow_crons_day_rule() -> None:
    # Day of month and day of week both set: cron runs on either (the 1st, and every Monday).
    runs = cron.next_runs("0 4 1 * mon", MON, 3)
    assert [f"{t:%a %d}" for t in runs] == ["Tue 01", "Mon 07", "Mon 14"]


@pytest.mark.parametrize(
    ("schedule", "weekday", "runs"),
    [
        ("0 4 * * *", "sun", True),
        ("0 4 * * 1-5", "sun", False),
        ("0 4 * * 1-5", "fri", True),
        ("0 4 * * 0", "sun", True),
        ("0 4 * * 7", "sun", True),
        ("@weekly", "sun", True),
        ("@weekly", "mon", False),
        ("0 4 1 * *", "wed", True),  # some month's 1st is a Wednesday
        ("30 23 * * sat", "sat", True),
    ],
)
def test_runs_on(schedule: str, weekday: str, runs: bool) -> None:
    assert cron.runs_on(schedule, weekday, MON) is runs


def test_line_round_trip() -> None:
    e = Entry(cron.BACKUP, "0 4 * * *", "/opt/my py/bin/python", ("--mail", "--silent"))
    line = e.line("demo")
    assert line == (
        "0 4 * * * root '/opt/my py/bin/python' -m resticbackups3 backup demo --mail --silent "
        ">/dev/null 2>&1"
    )
    assert cron.parse_line(line) == ("demo", e)
    t = Entry(cron.RESTORE_TEST, "@weekly", "/usr/bin/python3")
    assert cron.parse_line(t.line("demo")) == ("demo", t)


@pytest.mark.parametrize(
    "line",
    [
        "SHELL=/bin/sh",
        "# 0 4 * * * root x",
        "0 4 * * * root /bin/echo hi",
        "'",
        # edited by hand: no profile after the verb
        "0 4 * * * root /usr/bin/python3 -m resticbackups3 backup >/dev/null 2>&1",
    ],
)
def test_parse_line_ignores_other_lines(line: str) -> None:
    assert cron.parse_line(line) is None


def _cron_text(rbs3_root: Path, name: str = "demo") -> str:
    return (rbs3_root / "etc/cron.d" / f"resticbackups3-{name}").read_text()


def test_cronjob_writes_and_replaces(
    tmp_path: Path, rbs3_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    make_profile(tmp_path, '[maintenance]\nprune_weekday = "sun"\n')
    assert cli.main(["cronjob", "demo", "0 4 * * *", "--silent"]) == 0
    path = rbs3_root / "etc/cron.d/resticbackups3-demo"
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    text = path.read_text()
    assert text.startswith(cron.HEADER + "\nSHELL=/bin/sh\nPATH=")
    assert f"0 4 * * * root {sys.executable} -m resticbackups3 backup demo --silent" in text
    assert "CRON_TZ" not in text
    err = capsys.readouterr().err
    assert "without --mail" in err and "never runs on sun" not in err

    assert cli.main(["cronjob", "demo", "0 5 * * sun", "--restore-test"]) == 0
    assert cli.main(["cronjob", "demo", "0 4 * * 1-5"]) == 0
    assert set(cron.read("demo")) == {cron.BACKUP, cron.RESTORE_TEST}
    assert cron.read("demo")[cron.BACKUP].schedule == "0 4 * * 1-5"
    assert "never runs on sun, the prune day" in capsys.readouterr().err


def test_cronjob_shows_the_next_runs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    make_profile(tmp_path)
    assert cli.main(["cronjob", "demo", "@daily"]) == 0
    out = capsys.readouterr().out
    assert "added the backup job" in out and "Next runs (system time):" in out
    assert out.count("00:00") >= 3


def test_cronjob_mail_needs_smtp(tmp_path: Path, rbs3_root: Path) -> None:
    make_profile(tmp_path)
    assert cli.main(["cronjob", "demo", "0 4 * * *", "--mail"]) == 1
    assert not (rbs3_root / "etc/cron.d").exists()
    make_profile(tmp_path, name="mailer", env=VALUES | SMTP)
    assert cli.main(["cronjob", "mailer", "0 4 * * *", "--mail"]) == 0
    assert cron.read("mailer")[cron.BACKUP].flags == ("--mail",)


def test_cronjob_refuses_an_unknown_profile(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["cronjob", "nope", "0 4 * * *"]) == 1
    assert "no profile 'nope'" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("schedule", "toml"),
    [
        ("0 0 30 2 *", ""),  # never runs
        ("0 4 * * *", "[backup\n"),  # config.toml broken
    ],
)
def test_a_refused_job_is_not_written(tmp_path: Path, schedule: str, toml: str) -> None:
    p = make_profile(tmp_path)
    if toml:
        p.config.write_text(toml)
    assert cli.main(["cronjob", "demo", schedule]) == 1
    assert not cron.cron_file("demo").exists()


@pytest.mark.parametrize(
    ("argv", "why"),
    [
        (["cronjob", "demo"], "needs a schedule"),
        (["cronjob", "rm"], "needs a profile"),
        (["cronjob", "rm", "demo", "--mail"], "no --mail"),
        (["cronjob", "list", "x"], "no other arguments"),
        (["cronjob", "Bad", "@daily"], "not a valid profile name"),
    ],
)
def test_cronjob_usage_errors(
    argv: list[str], why: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == 2
    assert why in capsys.readouterr().err


def test_cronjob_rm(tmp_path: Path, rbs3_root: Path) -> None:
    make_profile(tmp_path)
    cli.main(["cronjob", "demo", "@daily"])
    cli.main(["cronjob", "demo", "@weekly", "--restore-test"])
    assert cli.main(["cronjob", "rm", "demo", "--restore-test"]) == 0
    assert set(cron.read("demo")) == {cron.BACKUP}
    assert cli.main(["cronjob", "rm", "demo"]) == 0
    assert not (rbs3_root / "etc/cron.d/resticbackups3-demo").exists()
    assert cli.main(["cronjob", "rm", "demo"]) == 0  # nothing left: says so, no error


def test_cronjob_list(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["cronjob", "list"]) == 0
    assert "No cron jobs" in capsys.readouterr().out
    make_profile(tmp_path)
    make_profile(tmp_path, name="other")
    cli.main(["cronjob", "demo", "0 4 * * *"])
    cli.main(["cronjob", "other", "0 5 * * *", "--restore-test"])
    capsys.readouterr()
    assert cli.main(["cronjob", "list"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split() == ["Profile", "Job", "Schedule", "and", "next", "run"]
    assert lines[1].startswith("demo") and "backup" in lines[1] and "next " in lines[1]
    assert lines[2].startswith("other") and "restore-test" in lines[2]


def test_a_job_whose_python_is_gone_is_broken(tmp_path: Path) -> None:
    make_profile(tmp_path)
    cron.write("demo", {cron.BACKUP: Entry(cron.BACKUP, "@daily", str(tmp_path / "gone"))})
    assert cron.broken(cron.read("demo")) == [
        f"the backup cron job runs {tmp_path / 'gone'}, which no longer exists; run "
        "`rbs3 cronjob` again to fix it"
    ]
    assert "BROKEN" in cron.rows("demo", MON)[0][1]
    cli.main(["cronjob", "demo", "@daily"])  # running it again fixes it
    assert cron.broken(cron.read("demo")) == []


def test_a_saved_job_that_never_runs_is_broken_not_a_crash(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A file written by hand (or by an rbs3 that did not check) with a day no month has."""
    make_profile(tmp_path)
    cron.write("demo", {cron.BACKUP: Entry(cron.BACKUP, "0 0 30 2 *", sys.executable)})
    assert "BROKEN" in cron.rows("demo", MON)[0][1]
    assert "never runs" in cron.broken(cron.read("demo"))[0]
    assert cli.main(["cronjob", "list"]) == 0
    assert "never runs" in capsys.readouterr().out


def test_a_python_path_with_percent_is_refused() -> None:
    with pytest.raises(Rbs3Error, match="%"):
        cron.write("demo", {cron.BACKUP: Entry(cron.BACKUP, "@daily", "/opt/100%/python")})
