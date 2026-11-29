"""config.toml: schema, defaults, validation, the interactive builder and the template writer.

The file is written from a template rather than by a TOML library, so its comments survive.
"""

from __future__ import annotations

import json
import re
import tomllib
import zoneinfo
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from resticbackups3 import ui
from resticbackups3.errors import Rbs3Error
from resticbackups3.ui import Prompter

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
MAIL_ON = ("always", "warning", "failure")
_SUBSET_RE = re.compile(r"^\d+(\.\d+)?%$")


@dataclass
class Backup:
    sources: list[str]
    exclude: list[str] = field(default_factory=list)
    exclude_caches: bool = True
    one_file_system: bool = False
    extra_args: list[str] = field(default_factory=list)


@dataclass
class Retention:
    keep_daily: int = 7
    keep_weekly: int = 4
    keep_monthly: int = 6
    keep_yearly: int = 0


@dataclass
class Maintenance:
    prune_interval_days: int = 7
    prune_weekday: str = "sun"
    check_subset: str = "5%"


@dataclass
class Freshness:
    glob: str
    max_age_h: float = 30


@dataclass
class Report:
    timezone: str = ""
    log_keep_days: int = 30
    mail_on: str = "always"


@dataclass
class Restore:
    test_include: list[str] = field(default_factory=list)


@dataclass
class Config:
    backup: Backup
    retention: Retention = field(default_factory=Retention)
    maintenance: Maintenance = field(default_factory=Maintenance)
    freshness_check: Freshness | None = None
    report: Report = field(default_factory=Report)
    restore: Restore = field(default_factory=Restore)


class ConfigError(Rbs3Error):
    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__("config is not valid:\n  - " + "\n  - ".join(problems))


# --- parsing and validation --------------------------------------------------------------------

_SECTIONS: dict[str, set[str]] = {
    "backup": {"sources", "exclude", "exclude_caches", "one_file_system", "extra_args"},
    "retention": {"keep_daily", "keep_weekly", "keep_monthly", "keep_yearly"},
    "maintenance": {"prune_interval_days", "prune_weekday", "check_subset"},
    "freshness_check": {"glob", "max_age_h"},
    "report": {"timezone", "log_keep_days", "mail_on"},
    "restore": {"test_include"},
}


class _Reader:
    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data
        self.problems: list[str] = []

    def table(self, name: str) -> dict[str, Any]:
        value = self.data.get(name, {})
        if not isinstance(value, dict):
            self.problems.append(f"[{name}] must be a table")
            return {}
        return value

    def get(self, section: str, key: str, kind: type, default: Any) -> Any:
        table = self.table(section)
        if key not in table:
            return default
        value = table[key]
        ok = (
            isinstance(value, kind) and not (kind is int and isinstance(value, bool))
            if kind is not float
            else isinstance(value, int | float) and not isinstance(value, bool)
        )
        if not ok:
            self.problems.append(f"{section}.{key} must be {_kind_name(kind)}, not {value!r}")
            return default
        return value

    def str_list(self, section: str, key: str, default: list[str]) -> list[str]:
        value = self.get(section, key, list, default)
        if not all(isinstance(v, str) and v for v in value):
            self.problems.append(f"{section}.{key} must be a list of non-empty strings")
            return list(default)
        return list(value)

    def check(self, cond: bool, msg: str) -> None:
        if not cond:
            self.problems.append(msg)


def _kind_name(kind: type) -> str:
    return {
        bool: "true or false",
        int: "a whole number",
        float: "a number",
        str: "a string",
        list: "a list",
    }.get(kind, kind.__name__)


def parse(data: dict[str, Any]) -> Config:
    """Build a Config from TOML data, with defaults for what is left out. Raises ConfigError."""
    r = _Reader(data)
    for name, table in data.items():
        if name not in _SECTIONS:
            r.problems.append(f"unknown section [{name}]")
        elif isinstance(table, dict):
            r.problems += [f"unknown key {name}.{k}" for k in table if k not in _SECTIONS[name]]

    sources = r.str_list("backup", "sources", [])
    r.check(bool(sources), "backup.sources must list at least one path")
    for s in sources:
        r.check(s.startswith("/"), f"backup.sources: {s!r} must be an absolute path")
    backup = Backup(
        sources=[_clean_abs(s) for s in sources],
        exclude=r.str_list("backup", "exclude", []),
        exclude_caches=r.get("backup", "exclude_caches", bool, True),
        one_file_system=r.get("backup", "one_file_system", bool, False),
        extra_args=r.str_list("backup", "extra_args", []),
    )
    for pattern in backup.exclude:
        r.check("\n" not in pattern, f"backup.exclude: {pattern!r} contains a line break")

    d = Retention()
    retention = Retention(
        **{k: r.get("retention", k, int, getattr(d, k)) for k in _SECTIONS["retention"]}
    )
    for k in _SECTIONS["retention"]:
        r.check(getattr(retention, k) >= 0, f"retention.{k} must be 0 or more")
    r.check(
        any(getattr(retention, k) > 0 for k in _SECTIONS["retention"]),
        "retention: at least one keep_* value must be above 0",
    )

    m = Maintenance()
    maintenance = Maintenance(
        prune_interval_days=r.get("maintenance", "prune_interval_days", int, m.prune_interval_days),
        prune_weekday=r.get("maintenance", "prune_weekday", str, m.prune_weekday).lower(),
        check_subset=r.get("maintenance", "check_subset", str, m.check_subset),
    )
    r.check(
        maintenance.prune_interval_days >= 0, "maintenance.prune_interval_days must be 0 or more"
    )
    r.check(
        maintenance.prune_weekday in ("", *WEEKDAYS),
        f'maintenance.prune_weekday must be one of {", ".join(WEEKDAYS)} or "" (any day), '
        f"not {maintenance.prune_weekday!r}",
    )
    subset_ok = bool(_SUBSET_RE.match(maintenance.check_subset)) and (
        0 < float(maintenance.check_subset[:-1]) <= 100
    )
    r.check(
        subset_ok,
        f'maintenance.check_subset must be a percentage above 0 and at most 100, like "5%", '
        f"not {maintenance.check_subset!r}",
    )

    freshness = None
    if "freshness_check" in data:
        glob = r.get("freshness_check", "glob", str, "")
        r.check(glob.startswith("/"), "freshness_check.glob must be an absolute path pattern")
        max_age = r.get("freshness_check", "max_age_h", float, 30)
        r.check(max_age > 0, "freshness_check.max_age_h must be above 0")
        freshness = Freshness(glob, max_age)

    rp = Report()
    report = Report(
        timezone=r.get("report", "timezone", str, rp.timezone),
        log_keep_days=r.get("report", "log_keep_days", int, rp.log_keep_days),
        mail_on=r.get("report", "mail_on", str, rp.mail_on),
    )
    if report.timezone:
        r.check(
            _valid_timezone(report.timezone),
            f"report.timezone: unknown timezone {report.timezone!r}",
        )
    r.check(report.log_keep_days >= 1, "report.log_keep_days must be 1 or more")
    r.check(report.mail_on in MAIL_ON, f"report.mail_on must be one of {', '.join(MAIL_ON)}")

    restore = Restore(test_include=r.str_list("restore", "test_include", []))
    for p in restore.test_include:
        parts = PurePosixPath(p).parts
        r.check(
            not p.startswith("/") and ".." not in parts,
            f"restore.test_include: {p!r} must be a path relative to a source, without '..'",
        )

    if r.problems:
        raise ConfigError(r.problems)
    return Config(backup, retention, maintenance, freshness, report, restore)


def _clean_abs(path: str) -> str:
    return str(PurePosixPath(path)) if path.startswith("/") else path


def _valid_timezone(name: str) -> bool:
    try:
        zoneinfo.ZoneInfo(name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        return False
    return True


def load_file(path: Path) -> Config:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise Rbs3Error(f"config file {path} does not exist") from None
    except PermissionError:
        raise Rbs3Error(f"config file {path} is not readable") from None
    except UnicodeDecodeError:
        raise Rbs3Error(f"config file {path} is not UTF-8 text") from None
    except tomllib.TOMLDecodeError as e:
        raise Rbs3Error(f"config file {path} is not valid TOML: {e}") from None
    return parse(data)


def warnings(cfg: Config) -> list[str]:
    """Things worth a warning but not an error, such as a source that does not exist yet."""
    return [
        f"backup source {s} does not exist on this machine (yet)"
        for s in cfg.backup.sources
        if not Path(s).exists()
    ]


# --- writing -----------------------------------------------------------------------------------


def _s(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)  # a JSON string is a valid TOML basic string


def _list(values: list[str]) -> str:
    return "[" + ", ".join(_s(v) for v in values) + "]"


def _num(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else repr(float(value))


def render(cfg: Config, profile: str) -> str:
    b, rt, m, rp = cfg.backup, cfg.retention, cfg.maintenance, cfg.report
    if cfg.freshness_check is None:
        freshness = (
            "# [freshness_check]  # optional: warn when the newest matching file is old\n"
            '# glob      = "/srv/app/backups/*.sql.gz"\n'
            "# max_age_h = 30"
        )
    else:
        freshness = (
            "[freshness_check]\n"
            f"glob      = {_s(cfg.freshness_check.glob)}\n"
            f"max_age_h = {_num(cfg.freshness_check.max_age_h)}  "
            "# warn if the newest match is older than this many hours"
        )
    return f"""\
# /etc/resticbackups3/{profile}/config.toml
# Managed by resticbackups3. Change it with `rbs3 update-config {profile}`.

[backup]
sources  = {_list(b.sources)}  # one or more absolute dirs/files, all in one snapshot
exclude  = {_list(b.exclude)}  # relative to each source, or absolute, or a glob
exclude_caches = {str(b.exclude_caches).lower()}  # skip dirs with CACHEDIR.TAG
one_file_system = {str(b.one_file_system).lower()}  # true = skip other mounts under a source
extra_args = {_list(b.extra_args)}  # passed to `restic backup` as-is

[retention]
keep_daily   = {rt.keep_daily}
keep_weekly  = {rt.keep_weekly}
keep_monthly = {rt.keep_monthly}
keep_yearly  = {rt.keep_yearly}

[maintenance]
prune_interval_days = {m.prune_interval_days}  # prune when the last prune was ≥ this many days ago…
prune_weekday       = {_s(m.prune_weekday)}  # …and only on this weekday ("" = any day)
check_subset        = {_s(m.check_subset)}  # restic check --read-data-subset, after each prune

{freshness}

[report]
timezone      = {_s(rp.timezone)}  # "" = system timezone
log_keep_days = {rp.log_keep_days}
mail_on       = {_s(rp.mail_on)}  # always | warning | failure

[restore]
test_include = {_list(cfg.restore.test_include)}  # paths for `restore --test`, relative to a source
"""


# --- interactive -------------------------------------------------------------------------------


def _ask_list(prompter: Prompter, question: str, required: bool) -> list[str]:
    items: list[str] = []
    while True:
        label = question if not items else f"{question} (empty to finish)"
        value = prompter.ask(label, default="" if items or not required else None).strip()
        if not value:
            if items or not required:
                return items
            continue
        items.append(value)


def _ask_until_valid(prompter: Prompter, build: Any) -> Config:
    while True:
        try:
            cfg: Config = parse(build())
            return cfg
        except ConfigError as e:
            for p in e.problems:
                ui.warn(p)
            if not prompter.confirm("Answer the questions again?", default=True):
                raise


def build_interactive(prompter: Prompter) -> Config:
    """Ask for each setting, showing its default. Only on a TTY."""

    def ask_dash(question: str, default: str) -> str:
        answer = prompter.ask(question, default=default or "-").strip()
        return "" if answer == "-" else answer

    def ask_int(question: str, default: int) -> int | str:
        answer = prompter.ask(question, default=str(default)).strip()
        return int(answer) if answer.lstrip("-").isdigit() else answer

    def build() -> dict[str, Any]:
        d_ret, d_m, d_rp = Retention(), Maintenance(), Report()
        data: dict[str, Any] = {
            "backup": {
                "sources": _ask_list(prompter, "Path to back up (absolute)", required=True),
                "exclude": _ask_list(prompter, "Exclude pattern (empty for none)", required=False),
                "exclude_caches": prompter.confirm("Skip dirs with a CACHEDIR.TAG?", default=True),
                "one_file_system": prompter.confirm(
                    "Stay on one filesystem (skip other mounts under a source)?", default=False
                ),
            },
            "retention": {
                k: ask_int(f"Snapshots to keep: {k.removeprefix('keep_')}", getattr(d_ret, k))
                for k in ("keep_daily", "keep_weekly", "keep_monthly", "keep_yearly")
            },
            "maintenance": {
                "prune_interval_days": ask_int(
                    "Prune at most every N days", d_m.prune_interval_days
                ),
                "prune_weekday": ask_dash(
                    "Prune only on this weekday (mon…sun, or - for any day)", d_m.prune_weekday
                ),
                "check_subset": prompter.ask(
                    "Share of the data to read back after each prune", default=d_m.check_subset
                ).strip(),
            },
            "report": {
                "timezone": ask_dash(
                    "Timezone for reports, e.g. Asia/Kolkata (- for the system timezone)",
                    d_rp.timezone,
                ),
                "log_keep_days": ask_int("Keep log files for N days", d_rp.log_keep_days),
                "mail_on": prompter.ask(
                    "Send mail on (always/warning/failure)", default=d_rp.mail_on
                ).strip(),
            },
            "restore": {
                "test_include": _ask_list(
                    prompter,
                    "Path for `restore --test`, relative to a source (empty for none)",
                    required=False,
                )
            },
        }
        if prompter.confirm(
            "Warn when a file (such as a database dump) gets too old?", default=False
        ):
            data["freshness_check"] = {
                "glob": prompter.ask(
                    "File pattern (absolute, e.g. /srv/app/backups/*.sql.gz)"
                ).strip(),
                "max_age_h": ask_int("Warn when the newest match is older than N hours", 30),
            }
        return data

    return _ask_until_valid(prompter, build)
