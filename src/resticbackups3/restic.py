"""Running restic: the environment it gets, its version, and opening or creating a repository."""

from __future__ import annotations

import contextlib
import enum
import json
import os
import queue
import re
import signal
import subprocess
import threading
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, TextIO

from resticbackups3.errors import Rbs3Error
from resticbackups3.report import human_duration

BINARY = "restic"
MIN_VERSION = (0, 16, 0)
REPO_TIMEOUT = 300  # seconds for one call that talks to the repository
# prune and check: hours on a big repository, but a hung one must not keep the profile's lock
# (and so every later cron run) forever.
LONG_TIMEOUT = 12 * 3600
STOP_GRACE = 30  # seconds restic gets to remove its lock after SIGINT, before SIGKILL
# How long a command that writes to the repository (backup, forget, prune, check) waits for
# another restic run's lock: a backup or prune of another profile in the same repository, a
# manual restic command. Below REPO_TIMEOUT, so forget fails on the lock, not on the timeout.
RETRY_LOCK = "2m"

# The profile keys restic reads from its environment.
ENV_KEYS = (
    "RESTIC_REPOSITORY",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "RESTIC_PASSWORD",
    "AWS_DEFAULT_REGION",
)
# Exit codes from restic 0.17 on; 0.16 exits 1 for both, so stderr is matched as well.
EXIT_NO_REPO = 10
EXIT_WRONG_PASSWORD = 12
_NO_REPO_MARKERS = ("repository does not exist",)
# restic 0.16 adds "Is there a repository at the following location?" to every failure to open
# the config file, a network error included; only these mean the file is not there.
_NO_CONFIG_MARKERS = ("the specified key does not exist", "no such file or directory")
_WRONG_PASSWORD_MARKERS = ("wrong password",)

Version = tuple[int, int, int]


class NotInstalled(Rbs3Error):
    pass


@dataclass(frozen=True)
class Result:
    returncode: int
    stdout: str
    stderr: str

    def tail(self, lines: int = 5) -> str:
        """The last lines of stderr (or of stdout when stderr is empty), for an error message."""
        text = (self.stderr or self.stdout).strip()
        return "\n".join(text.splitlines()[-lines:])


def environment(values: Mapping[str, str]) -> dict[str, str]:
    """This process's environment without any RESTIC_* / AWS_* variable, plus the profile's keys.

    A stray RESTIC_PASSWORD_FILE or AWS_PROFILE from the caller would otherwise win over, or
    clash with, the profile.
    """
    base = {k: v for k, v in os.environ.items() if not k.startswith(("RESTIC_", "AWS_"))}
    return base | {k: values[k] for k in ENV_KEYS if values.get(k)}


def _spawn(
    args: Sequence[str], values: Mapping[str, str] | None, bufsize: int = -1
) -> subprocess.Popen[str]:
    """Start `restic <args>` with the profile's keys, stdout and stderr piped as text."""
    try:
        return subprocess.Popen(
            [BINARY, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=bufsize,
            env=environment(values or {}),
        )
    except FileNotFoundError:
        raise NotInstalled("restic is not installed") from None
    except OSError as e:  # not executable, built for another CPU, a noexec mount
        raise Rbs3Error(f"{BINARY} cannot be run ({e.strerror or e})") from None


def run(
    args: Sequence[str], values: Mapping[str, str] | None = None, timeout: float = 30
) -> Result:
    """Run `restic <args>` with the profile's keys. Never reads the terminal.

    On a timeout restic is stopped as Ctrl+C would stop it, so it removes its repository lock.
    """
    with _spawn(args, values) as p:
        try:
            stdout, stderr = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            p.send_signal(signal.SIGINT)
            try:
                p.communicate(timeout=STOP_GRACE)  # reading on, so a full pipe cannot block it
            except subprocess.TimeoutExpired:
                p.kill()
                p.communicate()
            raise Rbs3Error(
                f"`restic {args[0]}` did not finish within {human_duration(timeout)}, so it was "
                "stopped"
            ) from None
    return Result(p.returncode, stdout, stderr)


_KEEP_LINES = 200  # of a stream's plain text: enough for a tail, bounded for a noisy run


def _pump(name: str, stream: TextIO, q: queue.Queue[tuple[str, str | None]]) -> None:
    try:
        for line in stream:
            q.put((name, line))
    except (ValueError, OSError):  # `_stop` closed the pipe: the run is over anyway
        pass
    finally:
        q.put((name, None))


def parse_json_line(line: str) -> dict[str, Any] | None:
    """One `--json` message, or None for a line that is not one (restic mixes in plain text)."""
    line = line.strip()
    if not line.startswith("{"):
        return None
    try:
        msg = json.loads(line)
    except ValueError:
        return None
    return msg if isinstance(msg, dict) else None


def stream(
    args: Sequence[str],
    values: Mapping[str, str],
    on_message: Callable[[dict[str, Any]], None],
) -> Result:
    """Run `restic <args>` (a `--json` command) with no time limit, calling `on_message` for
    every JSON message on stdout or stderr, in this thread, as it arrives.

    restic writes progress and the summary to stdout, and errors to stderr. The returned
    Result holds the other, plain-text lines: the last few hundred of each stream. The text of
    an `exit_error` message (restic ≥ 0.17 sends its fatal error as one) goes into its stderr
    too, so `Result.tail()` still says why restic failed.
    """
    proc = _spawn(args, values, bufsize=1)  # line-buffered: messages arrive as they happen
    q: queue.Queue[tuple[str, str | None]] = queue.Queue()
    text: dict[str, deque[str]] = {
        "out": deque(maxlen=_KEEP_LINES),
        "err": deque(maxlen=_KEEP_LINES),
    }
    pumps = [
        threading.Thread(target=_pump, args=("out", proc.stdout, q), daemon=True),
        threading.Thread(target=_pump, args=("err", proc.stderr, q), daemon=True),
    ]
    try:
        for t in pumps:
            t.start()
        open_streams = 2
        while open_streams:
            name, line = q.get()
            if line is None:
                open_streams -= 1
            elif (msg := parse_json_line(line)) is None:
                text[name].append(line)
            elif msg.get("message_type") == "exit_error":
                text["err"].append(f"{msg.get('message', '')}\n")
            else:
                on_message(msg)
        rc = proc.wait()
    finally:
        _stop(proc)  # Ctrl+C or an error in on_message: restic must not keep running alone
    return Result(rc, "".join(text["out"]), "".join(text["err"]))


def _stop(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is None:
        # SIGINT, not SIGTERM: restic 0.16 leaves its repository lock behind on SIGTERM.
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=STOP_GRACE)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    for f in (proc.stdout, proc.stderr):
        if f is not None:
            with contextlib.suppress(OSError):
                f.close()


_LOCKED_RE = re.compile(r"repository is already locked[^\n\\\"]*")


def failure_reason(r: Result) -> str:
    """Why a failed restic command failed, in a line or three; "" when restic said nothing.

    A lock held by another restic run gets its own words: restic's last lines then are only
    "lock was created at …" and "the `unlock` command can be used to remove stale locks", which
    is the wrong advice for a lock that is not stale. restic ≥ 0.17 reports a `--json`
    command's error as an `exit_error` JSON line; its message is used instead of the raw JSON.
    """
    if locked := _LOCKED_RE.search(r.stderr):
        why = f"another restic run still held the lock after {RETRY_LOCK}: {locked.group(0)}"
        return why.strip()
    tail = r.tail(3)
    try:
        doc = json.loads(tail.splitlines()[-1]) if tail else None
    except ValueError:
        doc = None
    if isinstance(doc, dict) and doc.get("message_type") == "exit_error":
        message = str(doc.get("message", "")).strip()
        tail = message.splitlines()[0] if message else ""
    return tail


_FRACTION_RE = re.compile(r"(\.\d{6})\d+")  # restic gives nanoseconds; Python takes micro


def parse_time(text: str) -> datetime:
    """restic's RFC 3339 time (`2026-11-29T04:00:02.761567859+05:30`, or `…Z`) as a datetime."""
    return datetime.fromisoformat(_FRACTION_RE.sub(r"\1", text.replace("Z", "+00:00")))


def escape_pattern(path: str) -> str:
    """`path` as a restic pattern that matches only itself: `/srv/a[1]` -> `/srv/a\\[1\\]`."""
    return re.sub(r"([*?\[\]\\])", r"\\\1", path)


def json_or_none(r: Result) -> Any:
    """The JSON document a `--json` command printed, or None if it printed something else."""
    try:
        return json.loads(r.stdout)
    except ValueError:
        return None


def error_lines(messages: Iterable[dict[str, Any]]) -> list[str]:
    """The text of restic's JSON `error` messages: the message, or the item when it has none."""
    out = []
    for m in messages:
        err = m.get("error")
        text = (err.get("message") or _path_error(err)) if isinstance(err, dict) else err
        during = f"restic error during {m['during']}" if m.get("during") else ""
        out.append(str(text or m.get("item") or during or "unknown error").strip())
    return out


def _path_error(err: dict[str, Any]) -> str:
    """restic 0.16 sends a Go *PathError as {"Op": "open", "Path": "/x", "Err": 13}."""
    op, path, errno = err.get("Op"), err.get("Path"), err.get("Err")
    if not (op and path):
        return ""
    reason = os.strerror(errno).lower() if isinstance(errno, int) else ""
    return f"{op} {path}: {reason}" if reason else f"{op} {path}"


# --- version -------------------------------------------------------------------------------------


def parse_version(text: str) -> Version | None:
    """`restic 0.16.4 compiled with go1.21.6 on linux/amd64` -> (0, 16, 4)."""
    m = re.search(r"\brestic (\d+)\.(\d+)\.(\d+)", text)
    return (int(m[1]), int(m[2]), int(m[3])) if m else None


def format_version(v: Version) -> str:
    return ".".join(map(str, v))


def version() -> Version:
    r = run(["version"])
    v = parse_version(r.stdout)
    if r.returncode != 0 or v is None:
        raise Rbs3Error(f"`restic version` gave no version: {r.tail()}")
    return v


# --- repository ----------------------------------------------------------------------------------


class RepoState(enum.Enum):
    OK = "ok"
    MISSING = "missing"
    WRONG_PASSWORD = "wrong password"
    ERROR = "error"


def _has(text: str, markers: Sequence[str]) -> bool:
    low = text.lower()
    return any(m in low for m in markers)


def classify_open(r: Result) -> RepoState:
    """What a `restic cat config` result says about the repository and the password."""
    if r.returncode == 0:
        return RepoState.OK
    if r.returncode == EXIT_WRONG_PASSWORD or _has(r.stderr, _WRONG_PASSWORD_MARKERS):
        return RepoState.WRONG_PASSWORD
    if r.returncode == EXIT_NO_REPO or _has(r.stderr, _NO_REPO_MARKERS):
        return RepoState.MISSING
    if _has(r.stderr, ("unable to open config file",)) and _has(r.stderr, _NO_CONFIG_MARKERS):
        return RepoState.MISSING  # restic 0.16
    return RepoState.ERROR


_OPEN_FAILURES = {
    RepoState.MISSING: "no restic repository at {repo}; check RESTIC_REPOSITORY",
    RepoState.WRONG_PASSWORD: "the repository at {repo} does not accept RESTIC_PASSWORD",
}


def open_problem(r: Result, repo: str) -> str | None:
    """Why restic could not open the repository at `repo`, going by `r`; None when it did."""
    state = classify_open(r)
    if state is RepoState.OK:
        return None
    why = _OPEN_FAILURES.get(state, "cannot open the repository at {repo}: {tail}")
    return why.format(repo=repo, tail=r.tail(2))


def open_repo(values: Mapping[str, str]) -> tuple[RepoState, Result]:
    r = run(["cat", "config"], values, timeout=REPO_TIMEOUT)
    return classify_open(r), r


def init_repo(values: Mapping[str, str]) -> None:
    r = run(["init"], values, timeout=REPO_TIMEOUT)
    if r.returncode != 0:
        raise Rbs3Error(f"`restic init` failed: {r.tail()}")
