from __future__ import annotations

import json
import os
import re
import shutil
import time
import tomllib
from datetime import datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pytest

from resticbackups3 import backup, cli, config, creds, lock, mailer, paths, profile, restic, state
from resticbackups3.config import Backup
from resticbackups3.errors import Rbs3Error
from resticbackups3.tests.conftest import FakeRestic, mail_parts
from resticbackups3.tests.test_mailer import VALUES as SMTP

SECRET = "s3cr3t-value"
PASSWORD = "the-restic-password"
VALUES = {
    "RESTIC_REPOSITORY": "s3:https://acct.r2.cloudflarestorage.com/bucket",
    "AWS_ACCESS_KEY_ID": "AKIAEXAMPLE7Q",
    "AWS_SECRET_ACCESS_KEY": SECRET,
    "RESTIC_PASSWORD": PASSWORD,
}
SUMMARY: dict[str, Any] = {
    "message_type": "summary",
    "files_new": 2,
    "files_changed": 1,
    "files_unmodified": 1000,
    "total_files_processed": 1003,
    "total_bytes_processed": 5 * 1024**3,
    "data_added": 2048,
    "data_added_packed": 1536,
    "total_duration": 12.4,
    "snapshot_id": "28577a3fa34b3547986101f1f5e302c8c36e574786c3c52caa3fcce59873812b",
}


def _lines(*msgs: dict[str, Any]) -> str:
    return "".join(json.dumps(m) + "\n" for m in msgs)


def _error(item: str) -> dict[str, Any]:
    return {
        "message_type": "error",
        "error": {"message": f"open {item}: permission denied\n"},
        "during": "archival",
        "item": item,
    }


def _fatal(message: str, code: int = 1) -> str:
    """How restic ≥ 0.17 reports a fatal error under --json: one exit_error line on stderr."""
    return _lines({"message_type": "exit_error", "code": code, "message": message})


def make_profile(
    tmp_path: Path, extra_toml: str = "", name: str = "demo", env: dict[str, str] = VALUES
) -> paths.ProfilePaths:
    """A profile whose sources exist. Prune is due on any day, so runs never depend on today.

    `extra_toml` is merged key by key into each section, so a `[maintenance]` in it keeps
    `prune_weekday = ""` unless it sets that key itself.
    """
    src = tmp_path / "src"
    src.mkdir(exist_ok=True)
    data: dict[str, dict[str, Any]] = {
        "backup": {"sources": [str(src)]},
        "maintenance": {"prune_weekday": ""},
        "report": {"log_keep_days": 30},
    }
    for section, values in tomllib.loads(extra_toml).items():
        data[section] = data.get(section, {}) | values
    cfg = config.parse(data)
    return profile.save(name, profile.render_env(env, creds.KEY_NAMES), config.render(cfg, name))


@pytest.fixture
def restic_ok(fake_restic: FakeRestic) -> FakeRestic:
    status = {"message_type": "status", "percent_done": 0.5, "total_files": 10, "files_done": 5}
    fake_restic.answer("backup", stdout=_lines(status, SUMMARY))
    fake_restic.answer("stats", stdout=json.dumps({"total_size": 4096, "total_file_count": 7}))
    fake_restic.answer("snapshots", stdout=json.dumps([{}, {}, {}]))
    return fake_restic


def _commands(fake: FakeRestic) -> list[str]:
    return [c["args"][0] for c in fake.calls]


def _only_log(p: paths.ProfilePaths) -> str:
    (log,) = (p.log / "backup").glob("*.txt")
    return log.read_text()


# --- arguments and formatting --------------------------------------------------------------------


def test_relative_excludes_are_rooted_at_each_source() -> None:
    b = Backup(sources=["/srv/a", "/srv/b"], exclude=["thumbs", "/abs/x", "**/*.tmp"])
    assert backup.exclude_patterns(b) == [
        "/srv/a/thumbs",
        "/srv/b/thumbs",
        "/abs/x",
        "/srv/a/**/*.tmp",
        "/srv/b/**/*.tmp",
    ]


def test_excludes_escape_glob_characters_in_the_source() -> None:
    b = Backup(sources=["/srv/photos[2024]*?"], exclude=["thumbs"])
    assert backup.exclude_patterns(b) == [r"/srv/photos\[2024\]\*\?/thumbs"]


def test_backup_args() -> None:
    b = Backup(sources=["/srv/a"], exclude=["x"], one_file_system=True, extra_args=["--quiet"])
    assert backup.backup_args(b, "demo", dry_run=True) == [
        *("backup", "--json", "--retry-lock", "2m", "--tag", "rbs3", "--tag", "profile:demo"),
        *("--exclude-caches", "--one-file-system", "--dry-run", "--exclude", "/srv/a/x"),
        *("--quiet", "--", "/srv/a"),
    ]
    plain = backup.backup_args(Backup(sources=["/a"], exclude_caches=False), "p", dry_run=False)
    assert "--exclude-caches" not in plain and "--dry-run" not in plain


def test_progress_text() -> None:
    assert backup.progress_text({"percent_done": 0}) == "Backing up… 0%"
    full = {
        "percent_done": 0.42,
        "files_done": 12034,
        "total_files": 28410,
        "bytes_done": 31.2 * 1024**3,
        "total_bytes": 74 * 1024**3,
        "seconds_remaining": 360,
    }
    assert (
        backup.progress_text(full)
        == "Backing up… 42% · 12,034/28,410 files · 31.2 GiB/74.0 GiB · ETA 6m"
    )


def test_summary_rows() -> None:
    rows = dict(backup.summary_rows(SUMMARY, dry_run=False))
    assert rows["Snapshot"] == "28577a3f"
    assert rows["Uploaded"] == "1.5 KiB"  # the packed size, where restic gives it
    assert rows["Files"] == "2 new, 1 changed, 1,000 unmodified"
    dry = dict(backup.summary_rows(SUMMARY, dry_run=True))
    assert "Snapshot" not in dry and "Would upload" in dry


def test_unreadable_warning_lists_the_first_few() -> None:
    lines = [f"/srv/f{i}" for i in range(12)]
    text = backup.unreadable_warning(lines, "")
    assert text.startswith("12 item(s) could not be read")
    assert "/srv/f9" in text and "/srv/f10" not in text
    assert "… and 2 more, listed in the log" in text


def test_unreadable_warning_without_items_uses_restics_words() -> None:
    assert backup.unreadable_warning([], "Warning: x") == "the snapshot is incomplete: Warning: x"


# --- whole runs ----------------------------------------------------------------------------------


def test_ok_run(tmp_path: Path, restic_ok: FakeRestic, capsys: pytest.CaptureFixture[str]) -> None:
    p = make_profile(tmp_path)
    assert cli.main(["backup", "demo"]) == 0
    assert _commands(restic_ok) == [
        *("unlock", "cat", "backup", "forget", "prune", "check", "stats", "stats", "snapshots")
    ]
    assert all(c["env"]["RESTIC_PASSWORD"] == PASSWORD for c in restic_ok.calls)
    out = capsys.readouterr().out
    assert "[OK] rbs3 demo backup" in out
    assert "Snapshots (profile:demo)  3" in out
    log = _only_log(p)
    assert "$ restic backup --json --retry-lock 2m --tag rbs3 --tag profile:demo" in log
    assert "[OK] rbs3 demo backup" in log
    assert oct((p.log / "backup").stat().st_mode & 0o777) == "0o750"


def test_unreadable_files_are_a_warning(tmp_path: Path, restic_ok: FakeRestic) -> None:
    p = make_profile(tmp_path)
    restic_ok.answer("backup", rc=3, stdout=_lines(SUMMARY), stderr=_lines(_error("/srv/locked")))
    assert cli.main(["backup", "demo"]) == 3
    log = _only_log(p)
    assert "1 item(s) could not be read" in log
    assert "open /srv/locked: permission denied" in log


def test_exit_3_without_items_is_still_a_warning(tmp_path: Path, restic_ok: FakeRestic) -> None:
    p = make_profile(tmp_path)
    warning = _fatal("Warning: at least one source file could not be read", code=3)
    restic_ok.answer("backup", rc=3, stdout=_lines(SUMMARY), stderr=warning)
    assert cli.main(["backup", "demo"]) == 3
    assert "incomplete: Warning: at least one source file could not be read" in _only_log(p)


def test_no_snapshot_made_skips_the_stats(tmp_path: Path, restic_ok: FakeRestic) -> None:
    p = make_profile(tmp_path)  # `--skip-if-unchanged` with nothing new: a summary with no id
    unchanged = {k: v for k, v in SUMMARY.items() if k != "snapshot_id"}
    restic_ok.answer("backup", stdout=_lines(unchanged))
    assert cli.main(["backup", "demo"]) == 0
    assert "stats" not in _commands(restic_ok)
    assert "none made (nothing changed)" in _only_log(p)


def test_stats_failures_are_warnings(
    tmp_path: Path, restic_ok: FakeRestic, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = make_profile(tmp_path)
    restic_ok.answer("snapshots", stdout='{"not": "a list"}')
    real_run = restic.run

    def stats_times_out(args: list[str], *a: Any, **kw: Any) -> restic.Result:
        if args[0] == "stats":
            raise Rbs3Error("`restic stats` did not finish within 300 seconds")
        return real_run(args, *a, **kw)

    monkeypatch.setattr(restic, "run", stats_times_out)
    assert cli.main(["backup", "demo"]) == 3  # the snapshot was made: not a failure
    log = _only_log(p)
    assert "could not read the repository size: `restic stats` did not finish" in log
    assert "could not read the snapshot list" in log


def test_ctrl_c_is_logged_as_cancelled(
    tmp_path: Path, restic_ok: FakeRestic, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = make_profile(tmp_path)

    def interrupted(*_a: Any, **_kw: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(backup, "run_restic_backup", interrupted)
    assert cli.main(["backup", "demo"]) == 130
    log = _only_log(p)
    assert "FAILED: cancelled" in log and "[FAILED]" in log


def test_backup_failure(
    tmp_path: Path, restic_ok: FakeRestic, capsys: pytest.CaptureFixture[str]
) -> None:
    p = make_profile(tmp_path)
    restic_ok.answer("backup", rc=11, stderr=_fatal("Fatal: repository is already locked", 11))
    assert cli.main(["backup", "demo"]) == 1
    err = capsys.readouterr().err
    held = "another restic run still held the lock after 2m: repository is already locked"
    assert f"restic backup failed (exit 11): {held}" in err
    assert "repository is already locked" in _only_log(p)
    assert "[FAILED] rbs3 demo backup" in err  # the summary of a failure goes to stderr
    assert "stats" not in _commands(restic_ok)


def test_no_summary_is_a_failure(tmp_path: Path, restic_ok: FakeRestic) -> None:
    make_profile(tmp_path)
    restic_ok.answer("backup", rc=0, stdout="")
    assert cli.main(["backup", "demo"]) == 1


@pytest.mark.parametrize(
    ("rc", "stderr", "message"),
    [
        (12, "Fatal: wrong password or no key found\n", "does not accept RESTIC_PASSWORD"),
        (10, "Fatal: repository does not exist\n", "no restic repository at"),
        (1, "Fatal: connection refused\n", "connection refused"),
    ],
)
def test_preflight_failure_stops_before_the_backup(
    tmp_path: Path,
    restic_ok: FakeRestic,
    capsys: pytest.CaptureFixture[str],
    rc: int,
    stderr: str,
    message: str,
) -> None:
    make_profile(tmp_path)
    restic_ok.answer("cat", rc=rc, stderr=stderr)
    assert cli.main(["backup", "demo"]) == 1
    assert message in capsys.readouterr().err
    assert "backup" not in _commands(restic_ok)


def test_secrets_never_reach_the_log_or_console(
    tmp_path: Path, restic_ok: FakeRestic, capsys: pytest.CaptureFixture[str]
) -> None:
    p = make_profile(tmp_path)
    restic_ok.answer("backup", rc=1, stderr=_fatal(f"Fatal: bad key {SECRET} for {PASSWORD}"))
    cli.main(["backup", "demo"])
    for text in (_only_log(p), capsys.readouterr().err):
        assert SECRET not in text and PASSWORD not in text
        assert "bad key *** for ***" in text


def test_silent_prints_nothing(
    tmp_path: Path, restic_ok: FakeRestic, capsys: pytest.CaptureFixture[str]
) -> None:
    p = make_profile(tmp_path)
    restic_ok.answer("backup", rc=3, stdout=_lines(SUMMARY), stderr=_lines(_error("/x")))
    assert cli.main(["backup", "demo", "--silent"]) == 3
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""  # a warning is not an error
    assert "[WARNING]" in _only_log(p)


def test_silent_still_shows_errors(
    tmp_path: Path, restic_ok: FakeRestic, capsys: pytest.CaptureFixture[str]
) -> None:
    make_profile(tmp_path)
    restic_ok.answer("backup", rc=1, stderr=_fatal("Fatal: boom"))
    assert cli.main(["backup", "demo", "--silent"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "boom" in captured.err


def test_dry_run_skips_the_stats(tmp_path: Path, restic_ok: FakeRestic) -> None:
    make_profile(tmp_path)
    assert cli.main(["backup", "demo", "--dry-run"]) == 0
    assert "--dry-run" in restic_ok.calls[-1]["args"]
    assert _commands(restic_ok)[-1] == "backup"


@pytest.mark.parametrize(("dump_age_h", "message"), [(40, "40 h old"), (None, "no file matches")])
def test_freshness_warning(
    tmp_path: Path, restic_ok: FakeRestic, dump_age_h: float | None, message: str
) -> None:
    if dump_age_h is not None:
        dump = tmp_path / "dump.sql.gz"
        dump.write_text("x")
        old = time.time() - dump_age_h * 3600
        os.utime(dump, (old, old))
    toml = f'[freshness_check]\nglob = "{tmp_path}/*.sql.gz"\nmax_age_h = 30\n'
    p = make_profile(tmp_path, toml)
    assert cli.main(["backup", "demo"]) == 3
    assert message in _only_log(p)
    assert "backup" in _commands(restic_ok)  # only a warning: the backup still runs


def test_old_logs_are_removed(tmp_path: Path, restic_ok: FakeRestic) -> None:
    p = make_profile(tmp_path)
    old = p.log / "backup" / "2020-01-01T00-00-00.txt"
    old.parent.mkdir()
    old.write_text("old")
    os.utime(old, (0, 0))
    backup.backup("demo")
    assert not old.exists()
    assert len(list((p.log / "backup").glob("*.txt"))) == 1


def test_unknown_profile(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["backup", "nope"]) == 1
    assert "create it with `rbs3 init nope`" in capsys.readouterr().err


def test_broken_config_is_logged(tmp_path: Path, fake_restic: FakeRestic) -> None:
    p = make_profile(tmp_path)
    p.config.write_text("[backup\n")
    assert cli.main(["backup", "demo"]) == 1
    assert "FAILED before the backup started" in _only_log(p)
    assert fake_restic.calls == []


def test_second_run_is_refused_with_75(
    tmp_path: Path, restic_ok: FakeRestic, capsys: pytest.CaptureFixture[str]
) -> None:
    p = make_profile(tmp_path)
    with lock.hold(p.lock, "demo"):
        assert cli.main(["backup", "demo"]) == 75
    assert "still going" in capsys.readouterr().err
    assert restic_ok.calls == []
    assert "still going" in _only_log(p)


@pytest.mark.usefixtures("no_restic")
def test_missing_restic_is_a_failure(tmp_path: Path) -> None:
    p = make_profile(tmp_path)
    assert cli.main(["backup", "demo"]) == 1
    assert "restic is not installed" in _only_log(p)


# --- maintenance and state.json ------------------------------------------------------------------


def _state(p: paths.ProfilePaths) -> state.State:
    return state.load(p.state_file)


def _statuses(p: paths.ProfilePaths) -> dict[str, str]:
    return {kind: record.status for kind, record in _state(p).records.items()}


def test_maintenance_runs_and_is_recorded(
    tmp_path: Path, restic_ok: FakeRestic, capsys: pytest.CaptureFixture[str]
) -> None:
    p = make_profile(tmp_path)
    groups = [{"keep": [{}, {}], "remove": [{}]}]
    restic_ok.answer("forget", stdout=json.dumps(groups))
    assert cli.main(["backup", "demo"]) == 0
    assert _statuses(p) == {"backup": "OK", "prune": "OK", "check": "OK"}
    st = _state(p)  # all dated by the run's start (see maintenance.maintain)
    assert st.last_at(state.PRUNE) == st.last_at(state.CHECK) == st.last_at(state.BACKUP)
    out = capsys.readouterr().out
    # The fake restic is a Python process: on a busy machine it may take a second or two.
    assert re.search(r"Maintenance:\n  Forget  kept 2, removed 1\n  Prune   done in \d+s\n", out)
    assert re.search(r"  Check   passed, 5% of the data read, in \d+s\n", out)
    assert "$ restic check --retry-lock 2m --read-data-subset 5%" in _only_log(p)


def test_second_run_skips_the_prune(tmp_path: Path, restic_ok: FakeRestic) -> None:
    p = make_profile(tmp_path)  # prune_interval_days = 7
    assert cli.main(["backup", "demo"]) == 0
    pruned_at = _state(p).last_at(state.PRUNE)
    assert cli.main(["backup", "demo"]) == 0
    assert _commands(restic_ok).count("prune") == 1
    assert _commands(restic_ok).count("forget") == 2  # forget runs every time
    assert _state(p).last_at(state.PRUNE) == pruned_at
    logs = [f.read_text() for f in (p.log / "backup").glob("*.txt")]
    assert sum("Prune   not due: last prune" in text for text in logs) == 1


def test_forget_failure_stops_the_maintenance(tmp_path: Path, restic_ok: FakeRestic) -> None:
    p = make_profile(tmp_path)
    restic_ok.answer("forget", rc=11, stderr="Fatal: unable to create lock\n")
    assert cli.main(["backup", "demo"]) == 1
    assert "prune" not in _commands(restic_ok)
    assert "stats" in _commands(restic_ok)  # the snapshot is still described
    assert "restic forget failed (exit 11: Fatal: unable to create lock)" in _only_log(p)
    assert _statuses(p) == {"backup": "FAILED"}


def test_failed_prune_is_not_recorded(tmp_path: Path, restic_ok: FakeRestic) -> None:
    p = make_profile(tmp_path)
    restic_ok.answer("prune", rc=1, stderr="Fatal: boom\n")
    assert cli.main(["backup", "demo"]) == 1
    assert "check" not in _commands(restic_ok)
    assert _statuses(p) == {"backup": "FAILED"}  # so the next run tries the prune again
    assert "Prune   FAILED" in _only_log(p)


def test_failed_check_is_recorded(tmp_path: Path, restic_ok: FakeRestic) -> None:
    p = make_profile(tmp_path)
    restic_ok.answer("check", rc=1, stderr="Fatal: repository contains errors\n")
    assert cli.main(["backup", "demo"]) == 1
    assert _statuses(p) == {"backup": "FAILED", "prune": "OK", "check": "FAILED"}
    assert "restic check failed (exit 1: Fatal: repository contains errors)" in _only_log(p)


def test_prune_and_check_have_a_long_time_limit(
    tmp_path: Path, restic_ok: FakeRestic, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_profile(tmp_path)
    timeouts: dict[str, float] = {}
    real_run = restic.run

    def record(args: list[str], values: Any = None, timeout: float = 30) -> restic.Result:
        timeouts[args[0]] = timeout
        return real_run(args, values, timeout)

    monkeypatch.setattr(restic, "run", record)
    assert cli.main(["backup", "demo"]) == 0
    assert timeouts["prune"] == timeouts["check"] == restic.LONG_TIMEOUT == 12 * 3600
    assert timeouts["forget"] == restic.REPO_TIMEOUT


def test_dry_run_leaves_the_state_alone(tmp_path: Path, restic_ok: FakeRestic) -> None:
    p = make_profile(tmp_path)
    assert cli.main(["backup", "demo", "--dry-run"]) == 0
    assert not p.state_file.exists()
    assert "forget" not in _commands(restic_ok)


def test_dry_run_does_not_read_the_state(tmp_path: Path, restic_ok: FakeRestic) -> None:
    p = make_profile(tmp_path)
    p.state_file.write_text("{")
    assert cli.main(["backup", "demo", "--dry-run"]) == 0  # no "damaged" warning: never read
    assert p.state_file.read_text() == "{"


def test_damaged_state_is_a_warning(tmp_path: Path, restic_ok: FakeRestic) -> None:
    p = make_profile(tmp_path)
    p.state_file.write_text("{")
    assert cli.main(["backup", "demo"]) == 3
    assert "is damaged" in _only_log(p)
    assert _statuses(p) == {"backup": "WARNING", "prune": "OK", "check": "OK"}  # rewritten


def test_failed_backup_is_recorded(tmp_path: Path, restic_ok: FakeRestic) -> None:
    p = make_profile(tmp_path)
    restic_ok.answer("backup", rc=1, stderr=_fatal("Fatal: boom"))
    assert cli.main(["backup", "demo"]) == 1
    assert "forget" not in _commands(restic_ok)
    assert _statuses(p) == {"backup": "FAILED"}


def test_a_prune_dated_in_the_future_is_not_counted(tmp_path: Path, restic_ok: FakeRestic) -> None:
    p = make_profile(tmp_path)
    st = state.State()
    st.record(state.PRUNE, datetime.now().astimezone() + timedelta(days=400), "OK")
    state.save(p.state_file, st)
    assert cli.main(["backup", "demo"]) == 3
    assert "prune" in _commands(restic_ok)
    assert "after today: the clock was wrong" in _only_log(p)
    pruned_at = _state(p).last_at(state.PRUNE)
    assert pruned_at is not None and pruned_at <= datetime.now().astimezone()  # fixed for good


def test_prune_timeout_is_a_failure(
    tmp_path: Path, restic_ok: FakeRestic, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = make_profile(tmp_path)
    real_run = restic.run

    def run(args: list[str], values: Any = None, timeout: float = 30) -> restic.Result:
        if args[0] == "prune":
            raise Rbs3Error("`restic prune` did not finish within 5 seconds")
        return real_run(args, values, timeout)

    monkeypatch.setattr(restic, "run", run)
    assert cli.main(["backup", "demo"]) == 1
    log = _only_log(p)
    assert "restic prune failed (`restic prune` did not finish within 5 seconds)" in log
    assert "Prune   FAILED" in log
    assert _statuses(p) == {"backup": "FAILED"}


def test_ctrl_c_during_check_keeps_the_prune(
    tmp_path: Path, restic_ok: FakeRestic, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = make_profile(tmp_path)
    real_run = restic.run

    def run(args: list[str], values: Any = None, timeout: float = 30) -> restic.Result:
        if args[0] == "check":
            raise KeyboardInterrupt
        return real_run(args, values, timeout)

    monkeypatch.setattr(restic, "run", run)
    assert cli.main(["backup", "demo"]) == cli.EXIT_CANCELLED
    assert _statuses(p) == {"backup": "FAILED", "prune": "OK"}  # the prune finished: counted


def test_removed_state_dir_is_made_again(tmp_path: Path, restic_ok: FakeRestic) -> None:
    p = make_profile(tmp_path)
    shutil.rmtree(p.state)
    assert cli.main(["backup", "demo"]) == 0
    assert _statuses(p) == {"backup": "OK", "prune": "OK", "check": "OK"}
    assert oct(p.state.stat().st_mode & 0o777) == "0o755"


def test_unsaveable_state_is_a_warning(tmp_path: Path, restic_ok: FakeRestic) -> None:
    p = make_profile(tmp_path)
    p.state_file.mkdir()  # a directory where the file should be
    assert cli.main(["backup", "demo"]) == 3
    assert f"could not save {p.state_file}" in _only_log(p)


# --- --mail --------------------------------------------------------------------------------------


@pytest.fixture
def outbox(monkeypatch: pytest.MonkeyPatch) -> list[EmailMessage]:
    """The messages `mailer.send` was given; no retry waits."""
    sent: list[EmailMessage] = []
    monkeypatch.setattr(mailer, "send", lambda values, msg: sent.append(msg))
    monkeypatch.setattr(mailer.time, "sleep", lambda _s: None)
    return sent


def _mail_profile(tmp_path: Path, extra_toml: str = "") -> paths.ProfilePaths:
    return make_profile(tmp_path, extra_toml, env=VALUES | SMTP)


def test_mail_sends_the_report(
    tmp_path: Path, restic_ok: FakeRestic, outbox: list[EmailMessage]
) -> None:
    p = _mail_profile(tmp_path)
    assert cli.main(["backup", "demo", "--mail"]) == 0
    (msg,) = outbox
    assert msg["Subject"].startswith("[OK] rbs3 demo backup · ")
    assert msg["To"] == "a@example.com, b@example.com"
    text, html = mail_parts(msg)
    assert "Snapshots (profile:demo)  3" in text
    assert "28577a3f" in html and "Last " not in html  # no log lines in an OK mail
    assert "mail sent to a@example.com,b@example.com" in _only_log(p)
    assert SECRET not in html and PASSWORD not in html


def test_a_failed_run_mails_the_log_tail(
    tmp_path: Path, restic_ok: FakeRestic, outbox: list[EmailMessage]
) -> None:
    _mail_profile(tmp_path)
    restic_ok.answer("backup", rc=1, stderr="Fatal: unable to open repo\n")
    assert cli.main(["backup", "demo", "--mail", "--silent"]) == 1
    _text, html = mail_parts(outbox[0])
    assert outbox[0]["Subject"].startswith("[FAILED]")
    assert "Fatal: unable to open repo" in html and "$ restic backup --json" in html
    assert "summary:" not in html  # the tail ends before the summary, which the mail shows


def test_mail_without_smtp_settings_stops_before_the_backup(
    tmp_path: Path, fake_restic: FakeRestic, capsys: pytest.CaptureFixture[str]
) -> None:
    p = make_profile(tmp_path)
    assert cli.main(["backup", "demo", "--mail"]) == 1
    assert "--mail needs email settings" in capsys.readouterr().err
    assert "FAILED before the backup started: --mail needs" in _only_log(p)
    assert fake_restic.calls == []


def test_a_mail_failure_keeps_the_exit_code(
    tmp_path: Path,
    restic_ok: FakeRestic,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    p = _mail_profile(tmp_path)

    def refuse(values: object, msg: EmailMessage) -> None:
        raise ConnectionRefusedError(111, "refused")

    monkeypatch.setattr(mailer, "send", refuse)
    monkeypatch.setattr(mailer.time, "sleep", lambda _s: None)
    assert cli.main(["backup", "demo", "--mail", "--silent"]) == 0
    assert "the report mail to a@example.com,b@example.com could not be sent" in (
        capsys.readouterr().err
    )
    assert "MAIL FAILED: " in _only_log(p)


def test_mail_on_failure_skips_an_ok_run(
    tmp_path: Path, restic_ok: FakeRestic, outbox: list[EmailMessage]
) -> None:
    p = _mail_profile(tmp_path, '[report]\nmail_on = "failure"\n')
    assert cli.main(["backup", "demo", "--mail"]) == 0
    assert outbox == []
    assert "mail not sent: the run is OK and report.mail_on is 'failure'" in _only_log(p)


def test_a_broken_config_is_mailed(
    tmp_path: Path, fake_restic: FakeRestic, outbox: list[EmailMessage]
) -> None:
    p = _mail_profile(tmp_path)
    p.config.write_text("[backup\n")
    assert cli.main(["backup", "demo", "--mail"]) == 1
    (msg,) = outbox
    assert msg["Subject"].startswith("[FAILED] rbs3 demo backup")
    text, html = mail_parts(msg)
    assert "Errors:" in text and str(p.log / "backup") in html
    assert fake_restic.calls == []


def test_a_refused_lock_is_not_mailed(
    tmp_path: Path, restic_ok: FakeRestic, outbox: list[EmailMessage]
) -> None:
    p = _mail_profile(tmp_path)
    with lock.hold(p.lock, "demo"):
        assert cli.main(["backup", "demo", "--mail"]) == 75
    assert outbox == []


def test_mail_on_warning_mails_a_warning(
    tmp_path: Path, restic_ok: FakeRestic, outbox: list[EmailMessage]
) -> None:
    _mail_profile(tmp_path, '[report]\nmail_on = "warning"\n')
    restic_ok.answer("backup", rc=3, stdout=_lines(SUMMARY), stderr=_lines(_error("/x")))
    assert cli.main(["backup", "demo", "--mail", "--silent"]) == 3
    (msg,) = outbox
    assert msg["Subject"].startswith("[WARNING]")


def test_a_dry_run_mail_says_so(
    tmp_path: Path, restic_ok: FakeRestic, outbox: list[EmailMessage]
) -> None:
    _mail_profile(tmp_path)
    assert cli.main(["backup", "demo", "--mail", "--dry-run"]) == 0
    (msg,) = outbox
    assert msg["Subject"].startswith("[OK] rbs3 demo backup (dry run) · ")
    assert "rbs3 demo backup (dry run) on " in mail_parts(msg)[1]


def test_a_crash_is_logged_and_mailed(
    tmp_path: Path,
    restic_ok: FakeRestic,
    outbox: list[EmailMessage],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    p = _mail_profile(tmp_path)

    def crash(*_a: object, **_k: object) -> None:
        raise RuntimeError("a bug")

    monkeypatch.setattr(backup, "check_freshness", crash)
    with pytest.raises(RuntimeError):
        cli.main(["backup", "demo", "--mail", "--silent"])
    (msg,) = outbox
    assert msg["Subject"].startswith("[FAILED]")
    assert "rbs3 crashed: RuntimeError: a bug" in mail_parts(msg)[0]
    assert "rbs3 crashed: RuntimeError: a bug" in _only_log(p)


def test_an_unreadable_env_is_not_mailed(
    tmp_path: Path, fake_restic: FakeRestic, outbox: list[EmailMessage]
) -> None:
    """No mail when the email settings themselves cannot be read."""
    p = _mail_profile(tmp_path)
    p.env.write_text("not a KEY=VALUE line\nSMTP_SERVER\n")
    assert cli.main(["backup", "demo", "--mail"]) == 1
    assert outbox == []
    assert "FAILED before the backup started" in _only_log(p)
