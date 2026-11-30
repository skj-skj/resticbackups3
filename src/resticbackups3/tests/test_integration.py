"""init, backup and restore against a real restic and a real S3 endpoint.

Skipped unless RBS3_IT_ENDPOINT is set. CI runs them against Versity Gateway (versitygw); point
them at an R2 test bucket to check R2 by hand (never at a bucket that holds real backups):

    RBS3_IT_ENDPOINT=https://<account>.r2.cloudflarestorage.com RBS3_IT_BUCKET=<bucket> \\
    RBS3_IT_KEY=<key id> RBS3_IT_SECRET=<secret> RBS3_IT_REGION=auto pytest -k integration

Each test works under its own random prefix.
"""

from __future__ import annotations

import gzip
import json
import os
import secrets
import shutil
import stat
import sys
from email.message import EmailMessage
from pathlib import Path

import pytest

from resticbackups3 import cli, mailer, paths, profile, restic, s3probe, state, validate
from resticbackups3.tests.conftest import FakePrompter, mail_parts

IT = {k: os.environ.get(f"RBS3_IT_{k}", "") for k in ("ENDPOINT", "BUCKET", "KEY", "SECRET")}
REGION = os.environ.get("RBS3_IT_REGION", "us-east-1")

pytestmark = [
    pytest.mark.skipif(not IT["ENDPOINT"], reason="RBS3_IT_ENDPOINT is not set"),
    pytest.mark.skipif(shutil.which("restic") is None, reason="restic is not installed"),
]
NO_IP = lambda: None  # noqa: E731
# Android (Termux) denies the xattrs of /data/data, a parent of every path there, so restic
# reports every backup as incomplete (exit 3). Linux proper gives 0.
CLEAN_BACKUP = (0, 3) if hasattr(sys, "getandroidapilevel") else (0,)


@pytest.fixture
def values() -> dict[str, str]:
    return {
        "RESTIC_REPOSITORY": f"s3:{IT['ENDPOINT']}/{IT['BUCKET']}/it-{secrets.token_hex(4)}",
        "AWS_ACCESS_KEY_ID": IT["KEY"],
        "AWS_SECRET_ACCESS_KEY": IT["SECRET"],
        "RESTIC_PASSWORD": secrets.token_hex(8),
        "AWS_DEFAULT_REGION": REGION,
    }


def _s3_detail(values: dict[str, str]) -> str:
    o = validate.check_s3_read(s3probe.Client.from_values(values), NO_IP)
    assert not o.ok
    return o.detail


def test_real_restic_is_new_enough() -> None:
    assert validate.check_restic().ok


def test_s3_read_and_write(values: dict[str, str]) -> None:
    client = s3probe.Client.from_values(values)
    assert validate.check_s3_read(client, NO_IP).ok
    assert validate.check_s3_write(client, NO_IP).ok


def test_bad_key_id(values: dict[str, str]) -> None:
    assert "invalid or expired" in _s3_detail(values | {"AWS_ACCESS_KEY_ID": "rbs3-no-such-key"})


def test_bad_secret(values: dict[str, str]) -> None:
    assert "invalid or expired" in _s3_detail(values | {"AWS_SECRET_ACCESS_KEY": "wrong"})


def test_missing_bucket(values: dict[str, str]) -> None:
    repo = f"s3:{IT['ENDPOINT']}/rbs3-missing-{secrets.token_hex(4)}"
    assert "does not exist" in _s3_detail(values | {"RESTIC_REPOSITORY": repo})


def test_create_repo_then_wrong_password(values: dict[str, str]) -> None:
    no_tty = FakePrompter([], interactive=False)
    assert not validate.check_repo(values, no_tty, yes=False).ok  # missing, and nobody to ask
    assert validate.check_repo(values, no_tty, yes=True).title.startswith("created")
    assert validate.check_repo(values, no_tty, yes=False).ok
    wrong = values | {"RESTIC_PASSWORD": "not-it"}
    assert restic.open_repo(wrong)[0] is restic.RepoState.WRONG_PASSWORD


def test_init_end_to_end(values: dict[str, str], tmp_path: Path) -> None:
    env = tmp_path / "in.env"
    env.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
    toml = tmp_path / "in.toml"
    toml.write_text('[backup]\nsources = ["/srv/data"]\n')
    args = ["init", "it", "--yes", "--env-file", str(env), "--config", str(toml)]
    assert cli.main(args, prompter=FakePrompter([], interactive=False)) == 0
    assert profile.exists("it")


def _init_profile(
    values: dict[str, str], tmp_path: Path, sources: list[Path], extra_toml: str = ""
) -> None:
    env = tmp_path / "in.env"
    env.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
    toml = tmp_path / "in.toml"
    backup = f"[backup]\nsources = {[str(s) for s in sources]!r}\n".replace("'", '"')
    toml.write_text(backup + extra_toml)
    args = ["init", "it", "--yes", "--env-file", str(env), "--config", str(toml)]
    assert cli.main(args, prompter=FakePrompter([], interactive=False)) == 0


def test_backup_end_to_end(values: dict[str, str], tmp_path: Path) -> None:
    src = tmp_path / "src"
    (src / "skip").mkdir(parents=True)
    (src / "a.txt").write_text("hello")
    _init_profile(values, tmp_path, [src])
    assert cli.main(["backup", "it", "--silent"]) in CLEAN_BACKUP
    r = restic.run(["snapshots", "--json", "--tag", "rbs3,profile:it"], values, timeout=120)
    assert r.returncode == 0 and len(json.loads(r.stdout)) == 1
    assert cli.main(["backup", "it", "--dry-run", "--silent"]) in CLEAN_BACKUP
    r = restic.run(["snapshots", "--json"], values, timeout=120)
    assert len(json.loads(r.stdout)) == 1  # a dry run makes no snapshot


def test_maintenance_end_to_end(values: dict[str, str], tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.txt").write_text("hello")
    keep_one = "[retention]\nkeep_daily = 1\nkeep_weekly = 0\nkeep_monthly = 0\n"
    _init_profile(values, tmp_path, [src], keep_one + '[maintenance]\nprune_weekday = ""\n')
    for text in ("one", "two"):
        (src / "a.txt").write_text(text)
        assert cli.main(["backup", "it", "--silent"]) in CLEAN_BACKUP
    r = restic.run(["snapshots", "--json", "--tag", "profile:it"], values, timeout=120)
    assert len(json.loads(r.stdout)) == 1  # keep_daily = 1: the first run's snapshot is gone
    st = state.load(paths.profile_paths("it").state_file)
    assert {k: v.status for k, v in st.records.items() if k != state.BACKUP} == {
        "prune": "OK",
        "check": "OK",
    }


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every file")
def test_backup_with_an_unreadable_file_is_a_warning(
    values: dict[str, str], tmp_path: Path
) -> None:
    src = tmp_path / "src"
    src.mkdir()
    (src / "ok.txt").write_text("fine")
    locked = src / "locked.txt"
    locked.write_text("no")
    locked.chmod(0)
    _init_profile(values, tmp_path, [src])
    assert cli.main(["backup", "it", "--silent"]) == 3


def test_backup_mails_the_report(
    values: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The report mail built from a real restic's output (the SMTP side is faked)."""
    sent: list[EmailMessage] = []
    monkeypatch.setattr(mailer, "send", lambda _values, msg: sent.append(msg))
    monkeypatch.setattr(validate, "check_smtp", lambda _values: validate.Outcome(True, "SMTP"))
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.txt").write_text("hello")
    smtp = {
        "SMTP_SERVER": "smtp.example.com",
        "SMTP_USER": "me@example.com",
        "SMTP_PASSWORD": "smtp-password",
        "MAIL_TO": "you@example.com",
    }
    _init_profile(values | smtp, tmp_path, [src])
    assert cli.main(["backup", "it", "--mail", "--silent"]) in CLEAN_BACKUP
    (msg,) = sent
    text, html = mail_parts(msg)
    assert "Snapshot " in text and "Uploaded" in text and "Snapshots (profile:it)  1" in text
    assert "Forget" in html and "kept 1, removed 0" in html
    assert values["RESTIC_PASSWORD"] not in text + html


def _tree(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()
    }


def test_restore_end_to_end(values: dict[str, str], tmp_path: Path) -> None:
    """A restore on a "fresh machine" (the sources and their parent are gone), then again over
    the restored copy, which must not be touched; then the restore test."""
    data = tmp_path / "srv"
    lib = data / "lib"
    (lib / "backups").mkdir(parents=True)
    (lib / "a.txt").write_text("one")
    (lib / "backups" / "db.sql.gz").write_bytes(gzip.compress(b"SELECT 1;"))
    lib.chmod(0o750)
    note = data / "note.txt"
    note.write_text("two")
    extra = (
        '[restore]\ntest_include = ["backups"]\n'
        f'[freshness_check]\nglob = "{lib}/backups/*.sql.gz"\n'
    )
    _init_profile(values, tmp_path, [lib, note], extra)
    assert cli.main(["backup", "it", "--silent"]) in CLEAN_BACKUP
    want = _tree(data)
    shutil.move(data, tmp_path / "srv.orig")

    assert cli.main(["restore", "it", "--yes", "--silent"]) == 0
    assert _tree(data) == want
    assert stat.S_IMODE(lib.stat().st_mode) == 0o750

    assert cli.main(["restore", "it", "--yes", "--silent"]) == 0
    assert _tree(lib) == _tree(tmp_path / "srv.orig" / "lib")  # the first restore, untouched
    (lib_copy,) = data.glob("lib-????")
    (note_copy,) = data.glob("note-????.txt")
    assert _tree(lib_copy) == _tree(lib) and note_copy.read_text() == "two"

    assert cli.main(["restore", "it", "--test", "--silent"]) == 0
    st = state.load(paths.profile_paths("it").state_file)
    record = st.last(state.RESTORE_TEST)
    assert record is not None and record.status == "OK"
    assert not list(paths.profile_paths("it").state.glob("restore-test-*"))


def _last_log(kind: str) -> str:
    return sorted((paths.profile_paths("it").log / kind).iterdir())[-1].read_text()


def test_restore_sizes_count_files_at_every_depth(values: dict[str, str], tmp_path: Path) -> None:
    """`restic ls` lists only a dir's own entries unless --recursive: the plan's total and the
    space check must count the deep file too."""
    lib = tmp_path / "srv" / "lib"
    (lib / "sub" / "deep").mkdir(parents=True)
    (lib / "top.txt").write_bytes(b"x" * 10)
    (lib / "sub" / "deep" / "big.bin").write_bytes(b"y" * 5000)
    _init_profile(values, tmp_path, [lib])
    assert cli.main(["backup", "it", "--silent"]) in CLEAN_BACKUP
    target = tmp_path / "t"
    assert cli.main(["restore", "it", "--yes", "--silent", "--target", str(target)]) == 0
    assert "Total: 4.9 KiB" in _last_log("restore")


def test_restore_test_finds_a_dump_that_is_a_source_of_its_own(
    values: dict[str, str], tmp_path: Path
) -> None:
    """The M6 hand check's layout: test_include names a dir inside one source, and the dump the
    freshness check looks at is another source."""
    root = tmp_path / "srv" / "m6test"
    lib = root / "lib"
    (lib / "sub").mkdir(parents=True)
    (lib / "sub" / "f").write_text("f")
    dump = root / "dump.sql.gz"
    dump.write_bytes(gzip.compress(b"SELECT 1;"))
    extra = f'[restore]\ntest_include = ["sub"]\n[freshness_check]\nglob = "{root}/*.sql.gz"\n'
    _init_profile(values, tmp_path, [lib, dump], extra)
    assert cli.main(["backup", "it", "--silent"]) in CLEAN_BACKUP
    assert cli.main(["restore", "it", "--test", "--silent"]) == 0
    assert "Freshness check passed on the restored copy" in _last_log("restore-test")


def test_adopt_status_and_doctor_end_to_end(
    values: dict[str, str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Snapshots made by plain restic (the pre-rbs3 script's way) become the profile's."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.txt").write_text("old")
    _init_profile(values, tmp_path, [src])
    old = ["backup", "--tag", "immich", "--host", "oldvps", str(src)]
    assert restic.run(old, values, timeout=120).returncode in CLEAN_BACKUP
    no_tty = FakePrompter([], interactive=False)
    assert cli.main(["adopt", "it", "--tag", "immich", "--host", "oldvps", "--yes"], no_tty) == 0
    r = restic.run(["snapshots", "--json", "--tag", "rbs3,profile:it"], values, timeout=120)
    (snap,) = json.loads(r.stdout)
    assert set(snap["tags"]) == {"immich", "rbs3", "profile:it"}
    assert cli.main(["adopt", "it", "--tag", "immich", "--yes"], no_tty) == 0  # nothing left

    assert cli.main(["backup", "it", "--silent"]) in CLEAN_BACKUP
    capsys.readouterr()
    assert cli.main(["status", "it"]) == 0
    out = capsys.readouterr().out
    assert "Snapshots (profile:it)" in out and "Size" in out and "could not" not in out

    capsys.readouterr()
    assert cli.main(["doctor", "it"], no_tty) == 0
    assert "repository exists, password OK" in capsys.readouterr().out


def test_update_profile_checks_the_new_password(values: dict[str, str], tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    _init_profile(values, tmp_path, [src])
    no_tty = FakePrompter([], interactive=False)
    rc = cli.main(["update-profile", "it", "--restic-password", "not-the-password"], no_tty)
    assert rc == 1  # the repository refuses it, and nothing is saved
    assert profile.load_env("it")["RESTIC_PASSWORD"] == values["RESTIC_PASSWORD"]
