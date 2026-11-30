from __future__ import annotations

import gzip
import json
import shutil
import stat
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pytest

from resticbackups3 import cli, lock, mailer, paths, restore, runlog, snapshots, state, targets
from resticbackups3.report import Report
from resticbackups3.runner import Run
from resticbackups3.tests.conftest import FakePrompter, FakeRestic, mail_parts
from resticbackups3.tests.test_backup import VALUES, make_profile
from resticbackups3.tests.test_mailer import VALUES as SMTP
from resticbackups3.tests.test_snapshots import ls_lines, node, snap_json

SNAP_ID = "c0ffee11" + "0" * 56
DIR_MODE = 2147484136  # restic's drwxr-x---


def _now_json(hours_ago: float = 1) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours_ago)).isoformat()


@pytest.fixture
def world(tmp_path: Path) -> Path:
    """Where the snapshot's sources lived: `<tmp>/srv`, which does not exist yet."""
    return tmp_path / "srv"


def answer_snapshot(
    fake: FakeRestic, sources: list[str], nodes: list[dict[str, Any]], hours_ago: float = 1
) -> None:
    fake.answer(
        "snapshots", stdout=json.dumps([snap_json(SNAP_ID, _now_json(hours_ago), paths=sources)])
    )
    fake.answer("ls", stdout=ls_lines(*nodes))


def _restore_summary(files: int = 2, size: int = 10) -> str:
    return (
        json.dumps({"message_type": "summary", "total_files": files, "bytes_restored": size}) + "\n"
    )


def _dir_snapshot(fake: FakeRestic, lib: Path) -> None:
    answer_snapshot(
        fake,
        [str(lib)],
        [
            node(str(lib), "dir", mode=DIR_MODE, mtime="2026-11-29T04:00:00Z"),
            node(f"{lib}/a.txt", size=10),
        ],
    )
    fake.answer("restore", stdout=_restore_summary(), create={"a.txt": "hello"})


def _restores(fake: FakeRestic) -> list[list[str]]:
    return [c["args"] for c in fake.calls if c["args"][0] == "restore"]


def _only_log(p: paths.ProfilePaths, kind: str = "restore") -> str:
    (log,) = (p.log / kind).glob("*.txt")
    return log.read_text()


# --- pieces --------------------------------------------------------------------------------------


def test_restore_args() -> None:
    assert restore.restore_args("abc", Path("/t"), subpath="/srv/a") == [
        *("restore", "abc:/srv/a", "--target", "/t", "--verify", "--json", "--retry-lock", "2m"),
    ]
    args = restore.restore_args("abc", Path("/t"), includes=["/srv/x", "/srv/y"])
    assert args[1] == "abc" and args[-4:] == ["--include", "/srv/x", "--include", "/srv/y"]


def test_progress_and_summary_text() -> None:
    assert restore.progress_text({}) == "Restoring…"  # restic 0.16 sends no status
    msg = {
        "percent_done": 0.5,
        "total_files": 4,
        "files_restored": 2,
        "total_bytes": 2048,
        "bytes_restored": 1024,
    }
    assert restore.progress_text(msg) == "Restoring… 50% · 2/4 files · 1.0 KiB/2.0 KiB"
    assert (
        restore.restored_text({"total_files": 1203, "bytes_restored": 1536})
        == "1,203 files and dirs, 1.5 KiB"
    )


def test_base_path() -> None:
    assert restore.base_path("/srv/a", None) == Path("/srv/a")
    assert restore.base_path("/srv/a", Path("/mnt/x")) == Path("/mnt/x/srv/a")
    assert restore.base_path("/", Path("/mnt/x")) == Path("/mnt/x")
    with pytest.raises(restore.Rbs3Error, match="--target"):
        restore.base_path("/", None)


def _item(where: targets.Where, kind: str = "dir", dest: str = "/srv/a") -> restore.Item:
    return restore.Item("/srv/a", {"type": kind}, 0, Path("/srv/a"), where, Path(dest))


def test_questions() -> None:
    assert restore.question(_item(targets.Where.MISSING)) == (
        "/srv/a does not exist. Create it (and parent dirs) and restore here?"
    )
    assert (
        restore.question(_item(targets.Where.EMPTY)) == "/srv/a exists and is empty. Restore here?"
    )
    assert restore.question(_item(targets.Where.BUSY, dest="/srv/a-uiop")) == (
        "/srv/a already exists and is not empty. Restore will create /srv/a-uiop and restore "
        "there. Continue?"
    )
    assert "already exists. Restore" in restore.question(_item(targets.Where.BUSY, "file"))


def test_include_patterns_and_size_roots() -> None:
    sources = ["/srv/a[1]", "/srv/b/"]
    assert restore.include_patterns(sources, ["backups"]) == [
        r"/srv/a\[1\]/backups",
        "/srv/b/backups",
    ]
    assert restore.include_patterns(sources, []) == []
    assert restore.include_patterns(sources, [], "/srv/*.gz") == []  # the whole snapshot
    assert restore.size_roots(sources, ["backups"]) == ["/srv/a[1]/backups", "/srv/b/backups"]
    assert restore.size_roots(sources, ["db/*.gz"]) == ["/srv/a[1]/db", "/srv/b/db"]
    assert restore.size_roots(sources, []) == sources


def test_the_freshness_glob_is_restored_too() -> None:
    """A dump that is a source of its own is not under any test_include path."""
    sources = ["/srv/lib", "/srv/dump.sql.gz"]
    assert restore.include_patterns(sources, ["sub"], "/srv/*.sql.gz")[-1] == "/srv/*.sql.gz"
    assert restore.size_roots(sources, ["sub"], "/srv/*.sql.gz") == [
        *("/srv/lib/sub", "/srv/dump.sql.gz/sub", "/srv"),
    ]


def test_missing_includes(tmp_path: Path) -> None:
    (tmp_path / "srv" / "a" / "backups").mkdir(parents=True)
    (tmp_path / "srv" / "a" / "x.gz").write_text("")
    (tmp_path / "srv" / "a" / "x" / "y" / "deep").mkdir(parents=True)
    includes = ["backups", "*.gz", "**/deep", "nope"]  # restic's ** spans dirs, as glob's does
    assert restore.missing_includes(tmp_path, ["/srv/a", "/srv/b"], includes) == ["nope"]


@pytest.fixture
def run(tmp_path: Path) -> Iterator[Run]:
    report = Report("demo", "restore", datetime.now(UTC))
    with runlog.open_log(tmp_path / "logs", [], UTC, report.started) as log:
        yield Run(report, log, VALUES)


def test_scan_sums_each_root(run: Run, fake_restic: FakeRestic) -> None:
    fake_restic.answer(
        "ls",
        stdout=ls_lines(
            node("/srv/a", "dir"),
            node("/srv/a/x", size=10),
            node("/srv/a/sub/y", size=5),
            node("/srv/f.sql", size=7),
            node("/srv/other", size=1000),  # not asked for
        ),
    )
    got = snapshots.scan(run, SNAP_ID, ["/srv/a", "/srv/f.sql"])
    assert got.sizes == {"/srv/a": 15, "/srv/f.sql": 7} and got.size == 22
    assert set(got.roots) == {"/srv/a", "/srv/f.sql"}
    assert fake_restic.calls[-1]["args"] == [
        *("ls", "--json", "--recursive", SNAP_ID, "/srv/a", "/srv/f.sql")
    ]


def test_list_for_says_when_there_is_nothing(run: Run, fake_restic: FakeRestic) -> None:
    fake_restic.answer("snapshots", stdout="[]")
    with pytest.raises(
        restore.Rbs3Error, match="no snapshot tagged profile:demo yet; run `rbs3 backup demo`"
    ):
        snapshots.list_for(run)


# --- rbs3 restore --------------------------------------------------------------------------------


def _yes(*args: str) -> list[str]:
    return ["restore", "demo", "--yes", "--silent", *args]


def test_restore_into_a_missing_dir(tmp_path: Path, fake_restic: FakeRestic, world: Path) -> None:
    """A fresh machine: not even the parent dirs exist."""
    p = make_profile(tmp_path)
    lib = world / "immich" / "library"
    _dir_snapshot(fake_restic, lib)
    assert cli.main(_yes()) == 0
    assert (lib / "a.txt").read_text() == "hello"
    assert stat.S_IMODE(lib.stat().st_mode) == 0o750  # the dir's own mode, from the snapshot
    assert _restores(fake_restic) == [restore.restore_args(SNAP_ID, lib, subpath=str(lib))]
    log = _only_log(p)
    assert f"Restored  {lib} -> {lib} (2 files and dirs, 10 B)" in log
    assert "Next" not in log
    assert not p.state_file.exists()  # a restore records nothing


def test_restore_into_an_empty_dir(tmp_path: Path, fake_restic: FakeRestic, world: Path) -> None:
    make_profile(tmp_path)
    lib = world / "lib"
    lib.mkdir(parents=True)
    _dir_snapshot(fake_restic, lib)
    assert cli.main(_yes()) == 0
    assert (lib / "a.txt").read_text() == "hello"


def test_restore_never_overwrites(tmp_path: Path, fake_restic: FakeRestic, world: Path) -> None:
    p = make_profile(tmp_path)
    lib = world / "lib"
    lib.mkdir(parents=True)
    (lib / "a.txt").write_text("mine")
    _dir_snapshot(fake_restic, lib)
    assert cli.main(_yes()) == 0
    assert (lib / "a.txt").read_text() == "mine"
    (copy,) = world.glob("lib-????")
    assert (copy / "a.txt").read_text() == "hello"
    assert restore.SUFFIX_HINT in _only_log(p)


def test_restore_a_file_source(tmp_path: Path, fake_restic: FakeRestic, world: Path) -> None:
    """restic 0.16 cannot restore `<snapshot>:<file>`: the parent dir is restored with an
    include, into a scratch dir that is renamed away and removed."""
    make_profile(tmp_path)
    world.mkdir()
    dump = world / "dump.sql"
    dump.write_text("mine")
    answer_snapshot(fake_restic, [str(dump)], [node(str(dump), size=6)])
    fake_restic.answer("restore", stdout=_restore_summary(1, 6), create={"dump.sql": "theirs"})
    assert cli.main(_yes()) == 0
    (args,) = _restores(fake_restic)
    assert args[1] == f"{SNAP_ID}:{world}" and args[-2:] == ["--include", "/dump.sql"]
    assert dump.read_text() == "mine"
    (copy,) = world.glob("dump-????.sql")
    assert copy.read_text() == "theirs"
    assert sorted(x.name for x in world.iterdir()) == sorted([dump.name, copy.name])  # no scratch


def test_a_file_restore_that_restores_nothing_leaves_no_placeholder(
    tmp_path: Path, fake_restic: FakeRestic, world: Path
) -> None:
    make_profile(tmp_path)
    dump = world / "dump.sql"
    answer_snapshot(fake_restic, [str(dump)], [node(str(dump), size=6)])
    fake_restic.answer("restore", stdout=_restore_summary(0, 0))
    assert cli.main(_yes()) == 1
    assert list(world.iterdir()) == []


def test_restore_under_target(tmp_path: Path, fake_restic: FakeRestic, world: Path) -> None:
    make_profile(tmp_path)
    lib = world / "lib"
    _dir_snapshot(fake_restic, lib)
    assert cli.main(_yes("--target", str(tmp_path / "elsewhere"))) == 0
    assert (tmp_path / "elsewhere" / str(lib).lstrip("/") / "a.txt").read_text() == "hello"
    assert not lib.exists()


def test_one_failed_source_does_not_stop_the_others(
    tmp_path: Path, fake_restic: FakeRestic, world: Path
) -> None:
    p = make_profile(tmp_path)
    a, b = world / "a", world / "b"
    answer_snapshot(fake_restic, [str(a), str(b)], [node(str(a), "dir"), node(str(b), "dir")])
    fake_restic.answer("restore", rc=1, stderr="Fatal: There were 2 errors\n")
    assert cli.main(_yes()) == 1
    assert len(_restores(fake_restic)) == 2
    log = _only_log(p)
    assert f"FAILED: {a}: restic restore failed (exit 1): Fatal: There were 2 errors" in log
    assert f"FAILED    {b} -> {b}" in log
    assert list(world.iterdir()) == []  # the dirs made for them are gone again


def test_a_failed_suffixed_restore_leaves_nothing_and_gives_no_hint(
    tmp_path: Path, fake_restic: FakeRestic, world: Path
) -> None:
    p = make_profile(tmp_path)
    lib = world / "lib"
    lib.mkdir(parents=True)
    (lib / "a.txt").write_text("mine")
    answer_snapshot(fake_restic, [str(lib)], [node(str(lib), "dir")])
    fake_restic.answer("restore", rc=1, stderr="Fatal: boom\n")
    assert cli.main(_yes()) == 1
    assert sorted(x.name for x in world.iterdir()) == ["lib"]  # no empty lib-xxxx
    assert restore.SUFFIX_HINT not in _only_log(p)


def test_a_dir_mode_that_cannot_be_set_is_a_warning(
    tmp_path: Path, fake_restic: FakeRestic, world: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = make_profile(tmp_path)
    lib = world / "lib"
    _dir_snapshot(fake_restic, lib)

    def refuse(path: Path, _node: dict[str, Any]) -> None:
        raise PermissionError(1, "Operation not permitted", str(path))

    monkeypatch.setattr(targets, "copy_metadata", refuse)
    assert cli.main(_yes()) == 3
    assert (lib / "a.txt").read_text() == "hello"
    assert "could not set the snapshot's mode, owner and time" in _only_log(p)


def test_not_enough_space_restores_nothing(
    tmp_path: Path, fake_restic: FakeRestic, world: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_profile(tmp_path)
    _dir_snapshot(fake_restic, world / "lib")
    monkeypatch.setattr(targets.shutil, "disk_usage", lambda _p: type("U", (), {"free": 5})())
    assert cli.main(_yes()) == 1
    assert _restores(fake_restic) == []
    assert not world.exists()


def test_a_wrong_snapshot_id(tmp_path: Path, fake_restic: FakeRestic, world: Path) -> None:
    p = make_profile(tmp_path)
    _dir_snapshot(fake_restic, world / "lib")
    assert cli.main(_yes("--snapshot", "beef")) == 1
    assert "no snapshot of this profile has an ID starting with 'beef'" in _only_log(p)


def test_a_wrong_password_is_named(tmp_path: Path, fake_restic: FakeRestic) -> None:
    p = make_profile(tmp_path)
    fake_restic.answer("cat", rc=12, stderr="Fatal: wrong password or no key found\n")
    assert cli.main(_yes()) == 1
    assert "does not accept RESTIC_PASSWORD" in _only_log(p)


# --- the questions -------------------------------------------------------------------------------


def _two_sources(fake: FakeRestic, world: Path) -> tuple[Path, Path]:
    a, b = world / "a", world / "b"
    answer_snapshot(fake, [str(a), str(b)], [node(str(a), "dir"), node(str(b), "dir")])
    fake.answer("restore", stdout=_restore_summary())
    return a, b


def test_interactive_restore_asks_each_step(
    tmp_path: Path, fake_restic: FakeRestic, world: Path
) -> None:
    p = make_profile(tmp_path)
    a, b = _two_sources(fake_restic, world)
    prompter = FakePrompter(
        [
            ("Restore latest (c0ffee11", "y"),
            (f"{a} does not exist", True),
            (f"{b} does not exist", False),
            ("Start restore?", True),
        ]
    )
    assert cli.main(["restore", "demo"], prompter=prompter) == 0
    prompter.done()
    assert a.is_dir() and not b.exists()
    assert f"Skipped   {b}" in _only_log(p)


def test_choose_another_snapshot(tmp_path: Path, fake_restic: FakeRestic, world: Path) -> None:
    make_profile(tmp_path)
    lib = world / "lib"
    older = "deadbeef" + "0" * 56
    fake_restic.answer(
        "snapshots",
        stdout=json.dumps(
            [
                snap_json(older, _now_json(48), paths=[str(lib)]),
                snap_json(SNAP_ID, _now_json(1), paths=[str(lib)]),
            ]
        ),
    )
    fake_restic.answer("ls", stdout=ls_lines(node(str(lib), "dir")))
    prompter = FakePrompter(
        [
            ("Restore latest", "what"),  # no such snapshot: asked again
            ("Restore latest", "dead"),  # the start of an ID
            ("does not exist", True),
            ("Start restore?", True),
            ("Restore latest", "2"),  # a number from the list: 1 is the latest
            ("does not exist", True),
            ("Start restore?", True),
        ]
    )
    assert cli.main(["restore", "demo"], prompter=prompter) == 0
    shutil.rmtree(lib)
    assert cli.main(["restore", "demo"], prompter=prompter) == 0
    prompter.done()
    assert [args[1] for args in _restores(fake_restic)] == [f"{older}:{lib}"] * 2


@pytest.mark.parametrize("where", ["Restore latest", "Start restore?"])
def test_a_no_cancels_with_130(
    tmp_path: Path,
    fake_restic: FakeRestic,
    world: Path,
    where: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[EmailMessage] = []
    monkeypatch.setattr(mailer, "send", lambda _values, msg: sent.append(msg))
    p = make_profile(tmp_path, env=VALUES | SMTP)
    _two_sources(fake_restic, world)
    answers: list[tuple[str, str | bool]] = [
        ("Restore latest", "y"),
        ("a does not", True),
        ("b does not", True),
        ("Start restore?", False),
    ]
    if where == "Restore latest":
        answers = [("Restore latest", "n")]
    prompter = FakePrompter(answers)
    assert cli.main(["restore", "demo", "--mail"], prompter=prompter) == cli.EXIT_CANCELLED
    prompter.done()
    assert _restores(fake_restic) == [] and not world.exists()
    assert "FAILED: cancelled" in _only_log(p)
    assert sent == []  # whoever said no is watching


def test_ctrl_d_at_a_prompt_is_a_cancel_not_a_crash(
    tmp_path: Path, fake_restic: FakeRestic, world: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[EmailMessage] = []
    monkeypatch.setattr(mailer, "send", lambda _values, msg: sent.append(msg))
    p = make_profile(tmp_path, env=VALUES | SMTP)
    _two_sources(fake_restic, world)

    class CtrlD(FakePrompter):
        def confirm(self, question: str, default: bool) -> bool:
            raise EOFError

    prompter = CtrlD([("Restore latest", "y")])
    assert cli.main(["restore", "demo", "--mail"], prompter=prompter) == cli.EXIT_CANCELLED
    log = _only_log(p)
    assert "FAILED: cancelled" in log and "crashed" not in log
    assert sent == []


def test_answering_no_to_every_source_restores_nothing(
    tmp_path: Path, fake_restic: FakeRestic, world: Path
) -> None:
    make_profile(tmp_path)
    _two_sources(fake_restic, world)
    prompter = FakePrompter([("Restore latest", "y"), ("does not", False), ("does not", False)])
    assert cli.main(["restore", "demo"], prompter=prompter) == 0
    prompter.done()
    assert _restores(fake_restic) == []


@pytest.mark.parametrize(
    ("argv", "interactive", "message"),
    [
        (["restore", "demo"], False, "there is no terminal to ask on; give --yes"),
        (["restore", "demo", "--silent"], True, "--silent hides the questions; give --yes"),
        (["restore", "demo", "--test", "--target", "/x"], True, "no --snapshot or --target"),
        (["restore", "demo", "--test", "--snapshot", "latest"], True, "no --snapshot or --target"),
    ],
)
def test_arguments_that_cannot_work(
    argv: list[str], interactive: bool, message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(argv, prompter=FakePrompter([], interactive=interactive))
    assert exc.value.code == 2
    assert message in capsys.readouterr().err


def test_restore_takes_the_profile_lock(tmp_path: Path, fake_restic: FakeRestic) -> None:
    p = make_profile(tmp_path)
    with lock.hold(p.lock, "demo"):
        assert cli.main(_yes()) == cli.EXIT_LOCKED
    assert fake_restic.calls == []


# --- rbs3 restore --test -------------------------------------------------------------------------


def _gz(text: str) -> str:
    return gzip.compress(text.encode()).decode("latin-1")


def _test_profile(tmp_path: Path, world: Path) -> paths.ProfilePaths:
    toml = '[restore]\ntest_include = ["backups"]\n'
    toml += f'[freshness_check]\nglob = "{world}/lib/backups/*.sql"\n'
    return make_profile(tmp_path, toml)


def _test_snapshot(
    fake: FakeRestic, world: Path, dump: str = "SELECT 1;", hours_ago: float = 1
) -> None:
    lib = world / "lib"
    answer_snapshot(
        fake,
        [str(lib)],
        [node(f"{lib}/backups", "dir"), node(f"{lib}/backups/db.sql", size=9)],
        hours_ago,
    )
    fake.answer("restore", stdout=_restore_summary(2, 9), create={f"{lib}/backups/db.sql": dump})


def test_restore_test_passes(tmp_path: Path, fake_restic: FakeRestic, world: Path) -> None:
    p = _test_profile(tmp_path, world)
    _test_snapshot(fake_restic, world)
    assert cli.main(["restore", "demo", "--test", "--silent"]) == 0
    (args,) = _restores(fake_restic)
    includes = [f"{world}/lib/backups", f"{world}/lib/backups/*.sql"]  # + the freshness glob
    assert args[1] == SNAP_ID and args[-4:] == [x for i in includes for x in ("--include", i)]
    scratch = Path(args[args.index("--target") + 1])
    assert scratch.parent == p.state and not scratch.exists()  # removed again
    log = _only_log(p, "restore-test")
    assert "Freshness check passed on the restored copy" in log and "Result    PASSED" in log
    record = state.load(p.state_file).last(state.RESTORE_TEST)
    assert record is not None and record.status == "OK"
    assert ["ls", "--json", "--recursive", SNAP_ID, f"{world}/lib/backups"] in [
        c["args"] for c in fake_restic.calls
    ]


def test_restore_test_fails_on_an_empty_dump(
    tmp_path: Path, fake_restic: FakeRestic, world: Path
) -> None:
    p = _test_profile(tmp_path, world)
    _test_snapshot(fake_restic, world, dump="")
    assert cli.main(["restore", "demo", "--test", "--silent"]) == 1
    log = _only_log(p, "restore-test")
    assert f"the restored copy of {world}/lib/backups/db.sql is empty" in log
    assert "Result    FAILED" in log
    record = state.load(p.state_file).last(state.RESTORE_TEST)
    assert record is not None and record.status == "FAILED"


def test_restore_test_warns_on_an_old_snapshot(
    tmp_path: Path, fake_restic: FakeRestic, world: Path
) -> None:
    p = make_profile(tmp_path, '[restore]\ntest_include = ["backups"]\nmax_age_h = 24\n')
    _test_snapshot(fake_restic, world, hours_ago=40)
    assert cli.main(["restore", "demo", "--test", "--silent"]) == 3
    assert "is 40 h old (more than 24 h, restore.max_age_h)" in _only_log(p, "restore-test")


def test_restore_test_names_an_include_that_matched_nothing(
    tmp_path: Path, fake_restic: FakeRestic, world: Path
) -> None:
    p = make_profile(tmp_path, '[restore]\ntest_include = ["backups", "nope"]\n')
    _test_snapshot(fake_restic, world)
    assert cli.main(["restore", "demo", "--test", "--silent"]) == 1
    assert "restore.test_include 'nope' matched nothing in snapshot c0ffee11" in _only_log(
        p, "restore-test"
    )


def test_restore_test_of_the_whole_snapshot(
    tmp_path: Path, fake_restic: FakeRestic, world: Path
) -> None:
    make_profile(tmp_path)
    _test_snapshot(fake_restic, world)
    assert cli.main(["restore", "demo", "--test", "--silent"]) == 0
    (args,) = _restores(fake_restic)
    assert "--include" not in args


def test_restore_test_mails_its_report(
    tmp_path: Path, fake_restic: FakeRestic, world: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[EmailMessage] = []
    monkeypatch.setattr(mailer, "send", lambda _values, msg: sent.append(msg))
    make_profile(tmp_path, '[freshness_check]\nglob = "/x/*.gz"\n', env=VALUES | SMTP)
    _test_snapshot(fake_restic, world, dump=_gz("x"))
    assert cli.main(["restore", "demo", "--test", "--mail", "--silent"]) == 1
    (msg,) = sent
    assert msg["Subject"].startswith("[FAILED] rbs3 demo restore-test · ")
    text, _html = mail_parts(msg)
    assert "no file matching /x/*.gz was restored; the snapshot holds none" in text


# --- rbs3 snapshots ------------------------------------------------------------------------------


def test_snapshots_command(
    tmp_path: Path, fake_restic: FakeRestic, capsys: pytest.CaptureFixture[str]
) -> None:
    p = make_profile(tmp_path)
    older = "deadbeef" + "0" * 56
    fake_restic.answer(
        "snapshots",
        stdout=json.dumps([snap_json(older, _now_json(48)), snap_json(SNAP_ID, _now_json(1))]),
    )
    assert cli.main(["snapshots", "demo"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].split() == ["ID", "Date", "Host"]
    assert [line.split()[0] for line in out[1:3]] == ["c0ffee11", "deadbeef"]
    assert "2 snapshot(s). Restore one with `rbs3 restore demo --snapshot <ID>`" in out[-1]
    assert fake_restic.calls[-1]["args"] == ["snapshots", "--json", "--tag", "profile:demo"]
    assert not (p.log / "snapshots").exists()  # a listing writes no log


def test_snapshots_command_with_none_yet(
    tmp_path: Path, fake_restic: FakeRestic, capsys: pytest.CaptureFixture[str]
) -> None:
    make_profile(tmp_path)
    fake_restic.answer("snapshots", stdout="[]")
    assert cli.main(["snapshots", "demo"]) == 0
    assert "no snapshot tagged profile:demo yet" in capsys.readouterr().out


def test_snapshots_command_names_a_wrong_password(
    tmp_path: Path, fake_restic: FakeRestic, capsys: pytest.CaptureFixture[str]
) -> None:
    make_profile(tmp_path)
    fake_restic.answer("snapshots", rc=12, stderr="Fatal: wrong password or no key found\n")
    assert cli.main(["snapshots", "demo"]) == 1
    assert "does not accept RESTIC_PASSWORD" in capsys.readouterr().err


def test_snapshots_of_an_unknown_profile(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["snapshots", "nope"]) == 1
    assert "no profile 'nope'" in capsys.readouterr().err
