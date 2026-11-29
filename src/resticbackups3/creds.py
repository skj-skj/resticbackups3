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

from resticbackups3 import profile, ui
from resticbackups3.errors import Rbs3Error
from resticbackups3.ui import Prompter


@dataclass(frozen=True)
class Key:
    name: str
    label: str
    secret: bool = False
    smtp: bool = False


KEYS: tuple[Key, ...] = (
    Key(
        "RESTIC_REPOSITORY",
        "Restic repository (s3:https://<account>.r2.cloudflarestorage.com/<bucket>)",
    ),
    Key("AWS_ACCESS_KEY_ID", "S3 access key id"),
    Key("AWS_SECRET_ACCESS_KEY", "S3 secret access key", secret=True),
    Key("RESTIC_PASSWORD", "Restic repository password", secret=True),
    Key("AWS_DEFAULT_REGION", "S3 region"),
    Key("SMTP_SERVER", "SMTP server", smtp=True),
    Key("SMTP_PORT", "SMTP port", smtp=True),
    Key("SMTP_SECURITY", "SMTP security (starttls or ssl)", smtp=True),
    Key("SMTP_USER", "SMTP user", smtp=True),
    Key("SMTP_PASSWORD", "SMTP password", secret=True, smtp=True),
    Key("MAIL_TO", "Send reports to (comma-separated)", smtp=True),
    Key("MAIL_FROM", "Send reports from", smtp=True),
)
KEY_NAMES = [k.name for k in KEYS]
BY_NAME = {k.name: k for k in KEYS}
REQUIRED = ["RESTIC_REPOSITORY", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "RESTIC_PASSWORD"]
SMTP_REQUIRED = ["SMTP_PORT", "SMTP_SECURITY", "SMTP_USER", "SMTP_PASSWORD", "MAIL_TO"]
SECRET_NAMES = frozenset(k.name for k in KEYS if k.secret)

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
    values.setdefault("AWS_DEFAULT_REGION", "auto")
    if values.get("SMTP_SERVER"):
        if not values.get("SMTP_PORT"):
            values["SMTP_PORT"] = "465" if values.get("SMTP_SECURITY") == "ssl" else "587"
        if not values.get("SMTP_SECURITY"):
            values["SMTP_SECURITY"] = "ssl" if values["SMTP_PORT"] == "465" else "starttls"


def _ask(key: str, prompter: Prompter, default: str | None = None) -> str:
    k = BY_NAME[key]
    while True:
        value = (
            prompter.secret(k.label) if k.secret else prompter.ask(k.label, default=default)
        ).strip()
        if value or key not in REQUIRED + SMTP_REQUIRED:
            return value
        ui.warn(f"{key} is required")


def _complete(
    merged: dict[str, str], prompter: Prompter, *, full_interactive: bool
) -> dict[str, str]:
    values = {k: v for k, v in merged.items() if v != ""}
    if full_interactive and prompter.interactive:
        for key in REQUIRED:
            values[key] = _ask(key, prompter)
        values["AWS_DEFAULT_REGION"] = _ask("AWS_DEFAULT_REGION", prompter, default="auto")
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
        if port and not (port.isdigit() and 1 <= int(port) <= 65535):
            problems.append(f"SMTP_PORT must be a port number (1-65535), not {port!r}")
        security = values.get("SMTP_SECURITY", "")
        if security and security not in ("starttls", "ssl"):
            problems.append(f"SMTP_SECURITY must be 'starttls' or 'ssl', not {security!r}")
        for key in ("MAIL_TO", "MAIL_FROM"):
            for addr in filter(None, (a.strip() for a in values.get(key, "").split(","))):
                if not _EMAIL_RE.match(addr):
                    problems.append(f"{key}: {addr!r} is not an email address")
        if "," in values.get("MAIL_FROM", ""):
            problems.append("MAIL_FROM must be one address")
    return problems


def normalize(values: Mapping[str, str]) -> dict[str, str]:
    """The form that is saved: SMTP keys dropped when mail is off, app-password spaces removed."""
    out = {k: v.strip() for k, v in values.items() if k in BY_NAME and v.strip()}
    if not out.get("SMTP_SERVER"):
        out = {k: v for k, v in out.items() if not BY_NAME[k].smtp}
    if "SMTP_PASSWORD" in out:
        out["SMTP_PASSWORD"] = "".join(out["SMTP_PASSWORD"].split())
    if "MAIL_TO" in out:
        out["MAIL_TO"] = ",".join(a.strip() for a in out["MAIL_TO"].split(",") if a.strip())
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
    if key in ("RESTIC_PASSWORD", "SMTP_PASSWORD"):
        return "********"
    if key in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        return value[:4] + "…" + value[-2:] if len(value) > 8 else "****"
    return value
