"""Running restic: the environment it gets, its version, and opening or creating a repository."""

from __future__ import annotations

import enum
import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from resticbackups3.errors import Rbs3Error

BINARY = "restic"
MIN_VERSION = (0, 16, 0)
REPO_TIMEOUT = 300  # seconds for one call that talks to the repository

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
_NO_REPO_MARKERS = ("is there a repository at the following location", "repository does not exist")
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


def run(
    args: Sequence[str], values: Mapping[str, str] | None = None, timeout: float = 30
) -> Result:
    """Run `restic <args>` with the profile's keys. Never reads the terminal."""
    try:
        p = subprocess.run(
            [BINARY, *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=environment(values or {}),
            timeout=timeout,
        )
    except FileNotFoundError:
        raise NotInstalled("restic is not installed") from None
    except OSError as e:  # not executable, built for another CPU, a noexec mount
        raise Rbs3Error(f"{BINARY} cannot be run ({e.strerror or e})") from None
    except subprocess.TimeoutExpired:
        raise Rbs3Error(f"`restic {args[0]}` did not finish within {timeout:g} seconds") from None
    return Result(p.returncode, p.stdout, p.stderr)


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
    return RepoState.ERROR


def open_repo(values: Mapping[str, str]) -> tuple[RepoState, Result]:
    r = run(["cat", "config"], values, timeout=REPO_TIMEOUT)
    return classify_open(r), r


def init_repo(values: Mapping[str, str]) -> None:
    r = run(["init"], values, timeout=REPO_TIMEOUT)
    if r.returncode != 0:
        raise Rbs3Error(f"`restic init` failed: {r.tail()}")
