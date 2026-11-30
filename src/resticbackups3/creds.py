"""Credentials: the four ways to give them, their precedence, prompts and checks.

Precedence is flags > env file > environment. A required key that is still missing is asked
for on a TTY; without a TTY it is an error.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from resticbackups3 import profile, ui
from resticbackups3.errors import Rbs3Error
from resticbackups3.ui import Prompter
from resticbackups3.utils import parse_int, split_list


@dataclass(frozen=True)
class Key:
    name: str
    label: str
    required: bool = False  # for an smtp key: required when SMTP_SERVER is set
    secret: bool = False  # asked without echo, warned about as a flag
    smtp: bool = False  # dropped when mail is off
    confirm: bool = False  # typed twice at the prompt
    mask: Literal["full", "partial", "hidden"] = "full"  # partial = `AKIA…7Q`


KEYS: tuple[Key, ...] = (
    Key(
        "RESTIC_REPOSITORY",
        "Restic repository (s3:https://<account>.r2.cloudflarestorage.com/<bucket>)",
        required=True,
    ),
    Key("AWS_ACCESS_KEY_ID", "S3 access key id", required=True, mask="partial"),
    Key(
        "AWS_SECRET_ACCESS_KEY", "S3 secret access key", required=True, secret=True, mask="partial"
    ),
    # Asked twice: a typo here makes every backup impossible to restore.
    Key(
        "RESTIC_PASSWORD",
        "Restic repository password",
        required=True,
        secret=True,
        confirm=True,
        mask="hidden",
    ),
    Key("AWS_DEFAULT_REGION", "S3 region"),
    Key("SMTP_SERVER", "SMTP server", smtp=True),
    Key("SMTP_PORT", "SMTP port", required=True, smtp=True),
    Key("SMTP_SECURITY", "SMTP security (starttls or ssl)", required=True, smtp=True),
    Key("SMTP_USER", "SMTP user", required=True, smtp=True),
    Key("SMTP_PASSWORD", "SMTP password", required=True, secret=True, smtp=True, mask="hidden"),
    Key("MAIL_TO", "Send reports to (comma-separated)", required=True, smtp=True),
    Key("MAIL_FROM", "Send reports from", smtp=True),
)
KEY_NAMES = [k.name for k in KEYS]
BY_NAME = {k.name: k for k in KEYS}
REQUIRED = [k.name for k in KEYS if k.required and not k.smtp]
SMTP_REQUIRED = [k.name for k in KEYS if k.required and k.smtp]
SECRET_NAMES = frozenset(k.name for k in KEYS if k.secret)
DEFAULT_REGION = "auto"  # what R2 expects

# The keys of the pre-rbs3 script's env file, mapped onto SMTP_* (Gmail only).
_LEGACY_GMAIL = {"GMAIL_USER": "SMTP_USER", "GMAIL_APP_PASSWORD": "SMTP_PASSWORD"}

_EMAIL_RE = re.compile(r"^[^@\s,]+@[^@\s,]+$")


def flag_name(key: str) -> str:
    return "--" + key.lower().replace("_", "-")


@dataclass
class Gathered:
    values: dict[str, str]
    ignored: list[str] = field(default_factory=list)  # unknown keys in the env file / environment
    secret_flags: list[str] = field(default_factory=list)  # secrets given on the command line


def _from_env_file(path: Path, ignored: list[str]) -> dict[str, str]:
    raw = profile.read_env_file(path)
    out = {k: v for k, v in raw.items() if k in BY_NAME}
    if any(k in raw for k in _LEGACY_GMAIL) and "SMTP_SERVER" not in raw:
        out.setdefault("SMTP_SERVER", "smtp.gmail.com")
        for old, new in _LEGACY_GMAIL.items():
            if old in raw:
                out.setdefault(new, raw[old])
    ignored.extend(sorted(k for k in raw if k not in BY_NAME and k not in _LEGACY_GMAIL))
    return out


def _from_environment(environ: Mapping[str, str]) -> dict[str, str]:
    return {k: environ[k] for k in KEY_NAMES if k in environ}


def gather(
    *,
    flags: Mapping[str, str | None],
    env_file: Path | None,
    use_environment: bool,
    prompter: Prompter,
    environ: Mapping[str, str] | None = None,
) -> Gathered:
    """Merge the given sources, then prompt for what is missing. Does not validate."""
    ignored: list[str] = []
    merged: dict[str, str] = {}
    if use_environment:
        merged.update(_from_environment(os.environ if environ is None else environ))
    if env_file is not None:
        merged.update(_from_env_file(env_file, ignored))
    given_flags = {k: v for k, v in flags.items() if v is not None}
    merged.update(given_flags)
    secret_flags = [flag_name(k) for k in KEY_NAMES if k in given_flags and k in SECRET_NAMES]

    nothing_given = not use_environment and env_file is None and not given_flags
    values = _complete(merged, prompter, full_interactive=nothing_given)
    return Gathered(values, ignored, secret_flags)


def _missing(values: Mapping[str, str]) -> list[str]:
    need = list(REQUIRED)
    if values.get("SMTP_SERVER"):
        need += SMTP_REQUIRED
    return [k for k in need if not values.get(k)]


def apply_defaults(values: dict[str, str]) -> None:
    values.setdefault("AWS_DEFAULT_REGION", DEFAULT_REGION)
    if values.get("SMTP_SERVER"):
        if not values.get("SMTP_PORT"):
            values["SMTP_PORT"] = "465" if values.get("SMTP_SECURITY") == "ssl" else "587"
        if not values.get("SMTP_SECURITY"):
            values["SMTP_SECURITY"] = "ssl" if values["SMTP_PORT"] == "465" else "starttls"


def _ask(key: str, prompter: Prompter, default: str | None = None) -> str:
    k = BY_NAME[key]
    while True:
        value = (
            prompter.secret(k.label, confirm=k.confirm)
            if k.secret
            else prompter.ask(k.label, default=default)
        ).strip()
        if value or not k.required:
            return value
        ui.warn(f"{key} is required")


def _complete(
    merged: dict[str, str], prompter: Prompter, *, full_interactive: bool
) -> dict[str, str]:
    values = {k: v for k, v in merged.items() if v != ""}
    if full_interactive and prompter.interactive:
        for key in REQUIRED:
            values[key] = _ask(key, prompter)
        values["AWS_DEFAULT_REGION"] = _ask("AWS_DEFAULT_REGION", prompter, default=DEFAULT_REGION)
        if prompter.confirm("Configure email reports?", default=True):
            values["SMTP_SERVER"] = _ask("SMTP_SERVER", prompter)
            port = _ask("SMTP_PORT", prompter, default="587")
            values["SMTP_PORT"] = port
            security = "ssl" if port == "465" else "starttls"
            values["SMTP_SECURITY"] = _ask("SMTP_SECURITY", prompter, default=security)
            values["SMTP_USER"] = _ask("SMTP_USER", prompter)
            values["SMTP_PASSWORD"] = _ask("SMTP_PASSWORD", prompter)
            values["MAIL_TO"] = _ask("MAIL_TO", prompter, default=values["SMTP_USER"])
            mail_from = _ask("MAIL_FROM", prompter, default=values["SMTP_USER"])
            if mail_from != values["SMTP_USER"]:
                values["MAIL_FROM"] = mail_from
        apply_defaults(values)
        return values

    apply_defaults(values)
    missing = _missing(values)
    if missing and not prompter.interactive:
        raise Rbs3Error(
            "missing " + ", ".join(missing) + " (no terminal to ask on; give them with "
            "--env-file, --env-var or flags such as " + flag_name(missing[0]) + ")"
        )
    for key in missing:
        values[key] = _ask(key, prompter)
    apply_defaults(values)
    return values


def validate(values: Mapping[str, str]) -> list[str]:
    """Check the format of each value (no network). Returns the problems found."""
    problems = [f"{k} is missing" for k in _missing(values)]
    repo = values.get("RESTIC_REPOSITORY", "")
    if repo:
        try:
            parse_repository(repo)
        except ValueError as e:
            problems.append(str(e))
    if values.get("SMTP_SERVER"):
        port = values.get("SMTP_PORT", "")
        number = parse_int(port)
        if port and (number is None or not 1 <= number <= 65535):
            problems.append(f"SMTP_PORT must be a port number (1-65535), not {port!r}")
        security = values.get("SMTP_SECURITY", "")
        if security and security not in ("starttls", "ssl"):
            problems.append(f"SMTP_SECURITY must be 'starttls' or 'ssl', not {security!r}")
        for key in ("MAIL_TO", "MAIL_FROM"):
            for addr in split_list(values.get(key, "")):
                if not _EMAIL_RE.match(addr):
                    problems.append(f"{key}: {addr!r} is not an email address")
        if "," in values.get("MAIL_FROM", ""):
            problems.append("MAIL_FROM must be one address")
    return problems


def normalize(values: Mapping[str, str]) -> dict[str, str]:
    """The form that is saved: values stripped, SMTP keys dropped when mail is off.

    Spaces inside a value, SMTP_PASSWORD included, are kept: a Gmail app password must be given
    without the spaces Google shows it with.
    """
    out = {k: v.strip() for k, v in values.items() if k in BY_NAME and v.strip()}
    if not out.get("SMTP_SERVER"):
        out = {k: v for k, v in out.items() if not BY_NAME[k].smtp}
    if "MAIL_TO" in out:
        out["MAIL_TO"] = ",".join(split_list(out["MAIL_TO"]))
    return out


@dataclass(frozen=True)
class S3Repo:
    endpoint: str  # https://host[:port]
    bucket: str
    prefix: str


def parse_repository(repo: str) -> S3Repo:
    """Split `s3:https://host/bucket[/prefix]`; a bare `s3:host/bucket…` means HTTPS."""
    if not repo.startswith("s3:"):
        raise ValueError(
            "RESTIC_REPOSITORY must be an S3 repository starting with 's3:', for example "
            "s3:https://<account>.r2.cloudflarestorage.com/<bucket>"
        )
    rest = repo[3:]
    scheme = "https"
    m = re.match(r"^(https?)://", rest)
    if m:
        scheme = m.group(1)
        rest = rest[m.end() :]
    host, _, path = rest.partition("/")
    bucket, _, prefix = path.partition("/")
    if not host or not bucket:
        raise ValueError(
            f"RESTIC_REPOSITORY {repo!r} needs a host and a bucket: s3:https://<host>/<bucket>"
        )
    return S3Repo(f"{scheme}://{host}", bucket, prefix.strip("/"))


def mask(key: str, value: str) -> str:
    """How a value is shown back: passwords hidden, keys as `AKIA…7Q`, the rest in full."""
    how = BY_NAME[key].mask
    if how == "hidden":
        return "********"
    if how == "partial":
        return value[:4] + "…" + value[-2:] if len(value) > 8 else "****"
    return value
