from __future__ import annotations

import sys
import threading
import time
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
        (
            1,
            "Fatal: unable to open config file: stat /r/config: no such file or directory\n"
            "Is there a repository at the following location?\n/r\n",
            restic.RepoState.MISSING,
        ),
        # restic 0.16 asks "Is there a repository" after a network error too
        (
            1,
            'Fatal: unable to open config file: Stat: Head "https://h/b/config": dial tcp: '
            "lookup h on [::1]:53: connection refused\n"
            "Is there a repository at the following location?\ns3:https://h/b\n",
            restic.RepoState.ERROR,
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


def test_stream_passes_json_from_both_streams(fake_restic: FakeRestic) -> None:
    fake_restic.answer(
        "backup",
        rc=3,
        stdout='{"message_type":"status"}\nplain text\n{"message_type":"summary"}\n',
        stderr='{"message_type":"error","error":{"message":"bad\\n"},"item":"/x"}\noops\n',
    )
    got: list[str] = []
    r = restic.stream(["backup", "--json"], VALUES, lambda m: got.append(m["message_type"]))
    assert r.returncode == 3
    assert sorted(got) == ["error", "status", "summary"]
    assert r.stdout == "plain text\n" and r.stderr == "oops\n"


def test_stream_keeps_the_exit_error_text_for_the_tail(fake_restic: FakeRestic) -> None:
    msg = '{"message_type":"exit_error","code":12,"message":"Fatal: wrong password"}\n'
    fake_restic.answer("backup", rc=12, stderr=msg)
    got: list[object] = []
    r = restic.stream(["backup", "--json"], VALUES, got.append)
    assert r.tail() == "Fatal: wrong password" and got == []


@pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning")
def test_stream_stops_restic_when_the_callback_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Plenty of output still in the pipe when restic is stopped, then a long wait.
    slow = tmp_path / "slow-restic"
    script = (
        "import sys, time\n"
        'sys.stdout.write(\'{"message_type":"status"}\\n\' * 20000)\n'
        "sys.stdout.flush()\n"
        "time.sleep(60)\n"
    )
    slow.write_text(f"#!{sys.executable}\n{script}")
    slow.chmod(0o755)
    monkeypatch.setattr(restic, "BINARY", str(slow))

    def boom(_msg: object) -> None:
        raise RuntimeError("boom")

    start = time.monotonic()
    with pytest.raises(RuntimeError):
        restic.stream(["backup", "--json"], VALUES, boom)
    assert time.monotonic() - start < 20  # terminated, not waited out
    for t in threading.enumerate():  # an exception in a pump thread must surface in this test
        if "_pump" in t.name:
            t.join(timeout=5)


@pytest.mark.parametrize(
    ("msg", "line"),
    [
        ({"error": {"message": "open /a: denied\n"}, "item": "/a"}, "open /a: denied"),
        ({"error": {}, "item": "/b"}, "/b"),  # restic 0.16 can send an empty error object
        # restic 0.16 sends a Go *PathError; Err is the errno
        (
            {"error": {"Op": "open", "Path": "/c", "Err": 13}, "item": "/c"},
            "open /c: permission denied",
        ),
        ({"error": {"Op": "lstat", "Path": "/d", "Err": "?"}, "item": "/d"}, "lstat /d"),
        ({"error": {}, "during": "archival"}, "restic error during archival"),
        ({}, "unknown error"),
    ],
)
def test_error_lines(msg: dict[str, object], line: str) -> None:
    assert restic.error_lines([msg]) == [line]


def test_parse_json_line() -> None:
    assert restic.parse_json_line('{"a": 1}\n') == {"a": 1}
    assert restic.parse_json_line("[1]") is None
    assert restic.parse_json_line("{broken") is None


# Real stderr of a forget that found the repository locked by another run.
LOCKED_016 = """repo already locked, waiting up to 2m0s for the lock
unable to create lock in backend: repository is already locked by PID 30725 on vps by root
lock was created at 2026-11-30 06:11:09 (2m4.46977729s ago)
storage ID f4adcfc3
the `unlock` command can be used to remove stale locks
"""
LOCKED_020 = (
    '{"message_type":"exit_error","code":11,"message":"unable to create lock in backend: '
    "repository is already locked exclusively by PID 5877 on vps by root (UID 0, GID 0)\\n"
    "lock was created at 2026-11-30 06:14:21 (3.369283212s ago)\\nstorage ID 8616689a\\n"
    'the `unlock` command can be used to remove stale locks"}\n'
)


@pytest.mark.parametrize(
    ("stderr", "text"),
    [
        (
            LOCKED_016,
            "another restic run still held the lock after 2m: repository is already "
            "locked by PID 30725 on vps by root",
        ),
        (
            LOCKED_020,
            "another restic run still held the lock after 2m: repository is already "
            "locked exclusively by PID 5877 on vps by root (UID 0, GID 0)",
        ),
        (
            '{"message_type":"exit_error","code":1,"message":"Fatal: boom\\nmore"}\n',
            "Fatal: boom",
        ),
        ('{"message_type":"exit_error","code":1,"message":""}\n', ""),
        (
            "a\nb\nc\nFatal: repository contains errors\n",
            "b\nc\nFatal: repository contains errors",
        ),
        ("", ""),
    ],
)
def test_failure_reason(stderr: str, text: str) -> None:
    assert restic.failure_reason(restic.Result(1, "", stderr)) == text


def _script(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> Path:
    """A `restic` that runs `body`; it touches `<tmp>/got-sigint` when SIGINT reaches it."""
    fake = tmp_path / "fake-restic"
    header = f"import signal, sys, time\nMARK = {str(tmp_path / 'got-sigint')!r}\n"
    fake.write_text(f"#!{sys.executable}\n{header}{body}")
    fake.chmod(0o755)
    monkeypatch.setattr(restic, "BINARY", str(fake))
    return tmp_path / "got-sigint"


def test_timeout_stops_restic_with_sigint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # SIGINT, as Ctrl+C: restic 0.16 removes its repository lock on it, but not on SIGTERM.
    body = (
        "def stop(*_):\n    open(MARK, 'w').close()\n    sys.exit(130)\n"
        "signal.signal(signal.SIGINT, stop)\ntime.sleep(60)\n"
    )
    mark = _script(tmp_path, monkeypatch, body)
    with pytest.raises(Rbs3Error, match=r"`restic prune` did not finish within 1s, so it was"):
        restic.run(["prune"], VALUES, timeout=1)
    assert mark.exists()


def test_timeout_kills_a_restic_that_ignores_sigint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mark = _script(tmp_path, monkeypatch, "signal.signal(signal.SIGINT, signal.SIG_IGN)\n")
    mark.write_text("")  # not used: this restic ignores SIGINT
    (tmp_path / "fake-restic").write_text(
        (tmp_path / "fake-restic").read_text() + "time.sleep(60)\n"
    )
    monkeypatch.setattr(restic, "STOP_GRACE", 0.5)
    start = time.monotonic()
    with pytest.raises(Rbs3Error, match="did not finish"):
        restic.run(["check"], VALUES, timeout=0.5)
    assert time.monotonic() - start < 10  # killed after the grace period, not waited out


def test_stream_stops_restic_with_sigint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    body = (
        "def stop(*_):\n    open(MARK, 'w').close()\n    sys.exit(130)\n"
        "signal.signal(signal.SIGINT, stop)\n"
        'print(\'{"message_type":"status"}\', flush=True)\ntime.sleep(60)\n'
    )
    mark = _script(tmp_path, monkeypatch, body)

    def boom(_msg: object) -> None:
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        restic.stream(["backup", "--json"], VALUES, boom)
    assert mark.exists()
