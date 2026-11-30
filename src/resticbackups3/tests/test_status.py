from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from resticbackups3 import cli, state
from resticbackups3.tests.conftest import FakePrompter, FakeRestic
from resticbackups3.tests.test_backup import make_profile

NO_TTY = FakePrompter([], interactive=False)


def _snap(id_: str, hours_ago: float, tags: list[str], host: str = "oldvps") -> dict[str, object]:
    at = datetime.now(UTC) - timedelta(hours=hours_ago)
    return {
        "id": id_ * 8,
        "time": at.isoformat(),
        "hostname": host,
        "paths": ["/srv"],
        "tags": tags,
    }


# --- status and list -----------------------------------------------------------------------------


def test_status(
    tmp_path: Path, fake_restic: FakeRestic, capsys: pytest.CaptureFixture[str]
) -> None:
    p = make_profile(tmp_path, '[report]\ntimezone = "UTC"\n')
    at = datetime(2026, 11, 29, 4, 0, tzinfo=UTC)
    st = state.State()
    st.record(state.BACKUP, at, "WARNING")
    st.record(state.PRUNE, at, "OK")
    state.save(p.state_file, st)
    cli.main(["cronjob", "demo", "0 4 * * *"])
    fake_restic.answer("stats", stdout=json.dumps({"total_size": 3 * 1024**3}))
    fake_restic.answer("snapshots", stdout=json.dumps([_snap("a1b2c3d4", 2, ["profile:demo"])]))
    capsys.readouterr()

    assert cli.main(["status", "demo"]) == 0
    out = capsys.readouterr().out
    assert "s3:https://acct.r2.cloudflarestorage.com/bucket" in out
    assert "the-restic-password" not in out and "********" in out
    assert "Backup        2026-11-29 04:00 WARNING" in out
    assert "Restore test  never" in out
    assert "Next prune" in out
    assert "backup  0 4 * * *; next " in out
    assert re.search(r"Size +3\.0 GiB", out)
    assert re.search(r"Snapshots \(profile:demo\) +1\n +Latest +a1b2c3d4, .*, oldvps", out)
    stats = next(c for c in fake_restic.calls if c["args"][0] == "stats")
    assert "--no-lock" in stats["args"]  # never waits for (or blocks) a running prune


def test_status_shows_what_it_cannot_read(
    tmp_path: Path, fake_restic: FakeRestic, capsys: pytest.CaptureFixture[str]
) -> None:
    p = make_profile(tmp_path)
    p.config.write_text("[backup\n")
    fake_restic.answer("stats", rc=1, stderr="Fatal: wrong password or no key found\n")
    fake_restic.answer("snapshots", rc=1, stderr="Fatal: wrong password or no key found\n")
    assert cli.main(["status", "demo"]) == 0
    out = capsys.readouterr().out
    assert "not valid TOML" in out
    assert "does not accept RESTIC_PASSWORD" in out
    assert "Jobs" in out and "rbs3 cronjob demo" in out


def test_status_without_restic_still_shows_the_rest(
    tmp_path: Path, no_restic: None, capsys: pytest.CaptureFixture[str]
) -> None:
    make_profile(tmp_path)
    assert cli.main(["status", "demo"]) == 0
    out = capsys.readouterr().out
    assert "Last runs" in out and "Cron (system time)" in out
    assert re.search(r"Size +could not ask the repository: restic is not installed", out)


def test_list(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["list"]) == 0
    assert "No profiles yet" in capsys.readouterr().out
    p = make_profile(tmp_path)
    make_profile(tmp_path, name="broken").config.write_text("[x")
    st = state.State()
    st.record(state.BACKUP, datetime(2026, 11, 29, 4, 0).astimezone(), "OK")
    state.save(p.state_file, st)
    cli.main(["cronjob", "demo", "@daily"])
    capsys.readouterr()
    assert cli.main(["list"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split() == ["Profile", "Sources", "Last", "backup", "Cron"]
    assert lines[1].startswith("broken") and "(config.toml unreadable)" in lines[1]
    assert lines[2].startswith("demo") and "2026-11-29 04:00 OK" in lines[2]
    assert lines[2].endswith("backup @daily")


def test_list_needs_no_root(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[object] = []
    monkeypatch.setattr(cli, "_elevate", lambda *a, **k: called.append(a))
    cli.main(["list"])
    cli.main(["cronjob", "list"])
    assert called == []


# --- adopt ---------------------------------------------------------------------------------------


def _tags(fake: FakeRestic) -> list[list[str]]:
    return [c["args"] for c in fake.calls if c["args"][0] == "tag"]


def test_adopt(tmp_path: Path, fake_restic: FakeRestic, capsys: pytest.CaptureFixture[str]) -> None:
    make_profile(tmp_path)
    snaps = [
        _snap("aaaa1111", 48, ["immich"]),
        _snap("bbbb2222", 24, ["immich"]),
        _snap("cccc3333", 1, ["immich", "rbs3", "profile:demo"]),
    ]
    fake_restic.answer("snapshots", stdout=json.dumps(snaps))
    p = FakePrompter([("Tag these 2 snapshot(s) profile:demo?", True)])
    rc = cli.main(["adopt", "demo", "--tag", "immich", "--host", "oldvps"], prompter=p)
    assert rc == 0
    p.done()
    listing = next(c["args"] for c in fake_restic.calls if c["args"][0] == "snapshots")
    assert listing == ["snapshots", "--json", "--tag", "immich", "--host", "oldvps"]
    (tag,) = _tags(fake_restic)
    assert tag == [
        *("tag", "--retry-lock", "2m", "--add", "rbs3", "--add", "profile:demo", "--"),
        *("aaaa1111" * 8, "bbbb2222" * 8),
    ]
    out = capsys.readouterr().out
    assert "1 snapshot(s) with tag immich and host oldvps are already this profile's" in out
    assert "Adopted" in out
    assert list((tmp_path / "root/var/log/resticbackups3/demo/adopt").iterdir())


def test_adopt_leaves_another_profiles_snapshots_alone(
    tmp_path: Path, fake_restic: FakeRestic, capsys: pytest.CaptureFixture[str]
) -> None:
    make_profile(tmp_path)
    snaps = [_snap("aaaa1111", 2, ["rbs3", "profile:other"]), _snap("bbbb2222", 1, ["rbs3"])]
    fake_restic.answer("snapshots", stdout=json.dumps(snaps))
    assert cli.main(["adopt", "demo", "--tag", "rbs3", "--yes"], prompter=NO_TTY) == 0
    (tag,) = _tags(fake_restic)
    assert tag[-1] == "bbbb2222" * 8 and "aaaa1111" * 8 not in tag
    assert "1 snapshot(s) with tag rbs3 belong to another rbs3 profile" in capsys.readouterr().out


def test_adopt_no_tags_nothing(tmp_path: Path, fake_restic: FakeRestic) -> None:
    make_profile(tmp_path)
    fake_restic.answer("snapshots", stdout=json.dumps([_snap("aaaa1111", 1, ["immich"])]))
    p = FakePrompter([("Tag these", False)])
    assert cli.main(["adopt", "demo", "--tag", "immich"], prompter=p) == 130
    assert _tags(fake_restic) == []


def test_adopt_with_nothing_to_adopt(
    tmp_path: Path, fake_restic: FakeRestic, capsys: pytest.CaptureFixture[str]
) -> None:
    make_profile(tmp_path)
    fake_restic.answer("snapshots", stdout="[]")
    assert cli.main(["adopt", "demo", "--tag", "immich", "--yes"], prompter=NO_TTY) == 0
    assert "No snapshot with tag immich to adopt." in capsys.readouterr().out
    assert _tags(fake_restic) == []


def test_adopt_a_failed_tag_fails(tmp_path: Path, fake_restic: FakeRestic) -> None:
    make_profile(tmp_path)
    fake_restic.answer("snapshots", stdout=json.dumps([_snap("aaaa1111", 1, ["immich"])]))
    fake_restic.answer("tag", rc=1, stderr="Fatal: unable to create lock\n")
    assert cli.main(["adopt", "demo", "--tag", "immich", "--yes"], prompter=NO_TTY) == 1


def test_adopt_needs_yes_without_a_terminal(tmp_path: Path) -> None:
    make_profile(tmp_path)
    with pytest.raises(SystemExit) as exc:
        cli.main(["adopt", "demo", "--tag", "immich"], prompter=NO_TTY)
    assert exc.value.code == 2
