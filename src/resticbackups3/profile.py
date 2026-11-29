"""Profile names, the `.env` format, and saving a profile's files."""

from __future__ import annotations

import re
import shlex
from collections.abc import Mapping
from pathlib import Path

from resticbackups3 import paths
from resticbackups3.errors import Rbs3Error

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
RESERVED = frozenset({"rm", "list", "all"})

_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SAFE_VALUE_RE = re.compile(r"^[A-Za-z0-9_@%+=:,./-]*$")


def check_name(name: str) -> str | None:
    """Return why `name` cannot be a profile name, or None if it can."""
    if name in RESERVED:
        return f"{name!r} is reserved (reserved names: {', '.join(sorted(RESERVED))})"
    if not NAME_RE.match(name):
        return (
            f"{name!r} is not a valid profile name: use 1-32 characters, lowercase letters, "
            "digits, '-' and '_', starting with a letter or digit"
        )
    return None


# --- .env -------------------------------------------------------------------------------------


def parse_env(text: str, source: str = ".env") -> dict[str, str]:
    """Parse KEY=VALUE lines.

    Accepts blank lines, `#` comments, an optional `export ` prefix, and single- or
    double-quoted values (shell rules). An unquoted value is taken as written, so spaces inside
    it are kept, and only a ` #` comment at its end is removed. `$VAR` is never expanded.
    """
    out: dict[str, str] = {}
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not _KEY_RE.match(key):
            raise Rbs3Error(f"{source}, line {n}: expected KEY=VALUE")
        value = value.strip()
        if value[:1] in ("'", '"'):
            try:
                parts = shlex.split(value, comments=True, posix=True)
            except ValueError as e:
                raise Rbs3Error(f"{source}, line {n}: {e} in the value of {key}") from None
            if len(parts) != 1:
                raise Rbs3Error(f"{source}, line {n}: unexpected text after the quoted value")
            value = parts[0]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0].rstrip()
        out[key] = value
    return out


def quote_env_value(value: str) -> str:
    if _SAFE_VALUE_RE.match(value):
        return value
    return "'" + value.replace("'", "'\\''") + "'"


def render_env(values: Mapping[str, str], order: list[str]) -> str:
    lines = [
        "# Managed by resticbackups3. Change it with `rbs3 update-profile`.",
        "# Keep RESTIC_PASSWORD in a password manager too: without it no backup can be restored.",
    ]
    for key in order:
        if key in values:
            value = values[key]
            if "\n" in value or "\r" in value:
                raise Rbs3Error(f"{key} must not contain a line break")
            lines.append(f"{key}={quote_env_value(value)}")
    return "\n".join(lines) + "\n"


def read_env_file(path: Path) -> dict[str, str]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise Rbs3Error(f"env file {path} does not exist") from None
    except PermissionError:
        raise Rbs3Error(f"env file {path} is not readable") from None
    except UnicodeDecodeError:
        raise Rbs3Error(f"env file {path} is not UTF-8 text") from None
    return parse_env(text, str(path))


# --- saving -----------------------------------------------------------------------------------


def exists(name: str) -> bool:
    p = paths.profile_paths(name)
    return p.env.exists() and p.config.exists()


def save(name: str, env_text: str, config_text: str) -> paths.ProfilePaths:
    """Create the profile's directories and write config.toml (0644), then .env (0600)."""
    p = paths.profile_paths(name)
    for base in (paths.etc_base(), paths.state_base(), paths.log_base()):
        paths.ensure_dir(base, paths.DIR_MODE)
    paths.ensure_dir(p.etc, paths.DIR_MODE)
    paths.ensure_dir(p.state, paths.DIR_MODE)
    paths.ensure_dir(p.log, paths.LOG_DIR_MODE)
    paths.atomic_write(p.config, config_text, paths.PUBLIC_MODE)
    paths.atomic_write(p.env, env_text, paths.SECRET_MODE)
    return p
