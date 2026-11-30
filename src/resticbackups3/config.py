"""config.toml: schema, defaults, validation, the interactive builder and the template writer.

The file is written from a template rather than by a TOML library, so its comments survive.
"""

from __future__ import annotations

import json
import re
import tomllib
import zoneinfo
from collections.abc import Callable
from dataclasses import dataclass, field, fields, replace
from pathlib import Path, PurePosixPath
from typing import Any, TypeVar

from resticbackups3 import paths, ui
from resticbackups3.errors import Rbs3Error
from resticbackups3.report import Rows
from resticbackups3.ui import Prompter
from resticbackups3.utils import bullet_list, parse_int

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
MAIL_ON = ("always", "warning", "failure")
_SUBSET_RE = re.compile(r"^\d+(\.\d+)?%$", re.ASCII)  # \d alone also matches non-ASCII digits
T = TypeVar("T")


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
    max_age_h: float = 30  # restore --test warns when the latest snapshot is older; 0 = never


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
        super().__init__(bullet_list("config is not valid", problems))


# --- parsing and validation --------------------------------------------------------------------


def _names(cls: type) -> tuple[str, ...]:
    return tuple(f.name for f in fields(cls))


_SECTIONS: dict[str, tuple[str, ...]] = {
    "backup": _names(Backup),
    "retention": _names(Retention),
    "maintenance": _names(Maintenance),
    "freshness_check": _names(Freshness),
    "report": _names(Report),
    "restore": _names(Restore),
}
RETENTION_KEYS = _SECTIONS["retention"]


def _type_ok(value: Any, kind: type) -> bool:
    if isinstance(value, bool):  # bool is an int subclass, but `true` is not a number here
        return kind is bool
    if kind is float:
        return isinstance(value, int | float)
    return isinstance(value, kind)


class _Reader:
    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data
        self.problems: list[str] = []
        self._reported_tables: set[str] = set()

    def table(self, name: str) -> dict[str, Any]:
        value = self.data.get(name, {})
        if isinstance(value, dict):
            return value
        if name not in self._reported_tables:  # once, however many keys are read from it
            self._reported_tables.add(name)
            self.problems.append(f"[{name}] must be a table")
        return {}

    def get(self, section: str, key: str, kind: type, default: Any) -> Any:
        table = self.table(section)
        if key not in table:
            return default
        value = table[key]
        if not _type_ok(value, kind):
            self.problems.append(f"{section}.{key} must be {_kind_name(kind)}, not {value!r}")
            return default
        return value

    def str_list(self, section: str, key: str, default: list[str]) -> list[str]:
        value = self.get(section, key, list, default)
        if not all(isinstance(v, str) and v for v in value):
            self.problems.append(f"{section}.{key} must be a list of non-empty strings")
            return list(default)
        return list(value)

    def defaults_or_given(self, section: str, defaults: T) -> T:
        """`defaults` with each key the section gives; every field has its default's type."""
        given = {}
        for name in _SECTIONS[section]:
            default = getattr(defaults, name)
            given[name] = self.get(section, name, type(default), default)
        return replace(defaults, **given)  # type: ignore[type-var]

    def check(self, cond: bool, msg: str) -> None:
        if not cond:
            self.problems.append(msg)

    def check_unknown(self) -> None:
        for name, table in self.data.items():
            if name not in _SECTIONS:
                self.problems.append(f"unknown section [{name}]")
            elif isinstance(table, dict):
                self.problems += [
                    f"unknown key {name}.{k}" for k in table if k not in _SECTIONS[name]
                ]


def _kind_name(kind: type) -> str:
    return {
        bool: "true or false",
        int: "a whole number",
        float: "a number",
        str: "a string",
        list: "a list",
    }.get(kind, kind.__name__)


def _bad_glob(pattern: str) -> bool:
    """True if Go's filepath.Match, which restic runs on each `/` part, rejects the pattern.

    Go rejects: a `[` that is never closed, an empty class (`[]`, `[^]`), a class whose range
    starts or ends with an unescaped `-` or `]` (`[-a]`, `[a-]`), and a trailing `\\`.
    """

    def class_char(i: int, part: str) -> int:  # index after one class character, or -1
        if i >= len(part) or part[i] in "-]":
            return -1
        if part[i] == "\\":
            i += 1
            if i >= len(part):
                return -1
        return i + 1

    for part in pattern.split("/"):
        i = 0
        while i < len(part):
            if part[i] == "\\":
                if i + 1 >= len(part):
                    return True
                i += 2
            elif part[i] == "[":
                i += 1
                if i < len(part) and part[i] == "^":
                    i += 1
                ranges = 0
                while not (i < len(part) and part[i] == "]" and ranges > 0):
                    i = class_char(i, part)
                    if i >= 0 and i < len(part) and part[i] == "-":
                        i = class_char(i + 1, part)
                    if i < 0:
                        return True
                    ranges += 1
                i += 1
            else:
                i += 1
    return False


def _parse_backup(r: _Reader) -> Backup:
    sources = r.str_list("backup", "sources", [])
    r.check(bool(sources), "backup.sources must list at least one path")
    for s in sources:
        r.check(s.startswith("/"), f"backup.sources: {s!r} must be an absolute path")
    exclude = r.str_list("backup", "exclude", [])
    for pattern in exclude:
        r.check("\n" not in pattern, f"backup.exclude: {pattern!r} contains a line break")
        r.check(
            not _bad_glob(pattern),
            f"backup.exclude: {pattern!r} is not a valid pattern (check its [ ] and \\)",
        )
    return Backup(
        sources=list(dict.fromkeys(_clean_abs(s) for s in sources)),  # duplicates dropped
        exclude=exclude,
        exclude_caches=r.get("backup", "exclude_caches", bool, True),
        one_file_system=r.get("backup", "one_file_system", bool, False),
        extra_args=r.str_list("backup", "extra_args", []),
    )


def _parse_retention(r: _Reader) -> Retention:
    retention = r.defaults_or_given("retention", Retention())
    for k in RETENTION_KEYS:
        r.check(getattr(retention, k) >= 0, f"retention.{k} must be 0 or more")
    r.check(
        any(getattr(retention, k) > 0 for k in RETENTION_KEYS),
        "retention: at least one keep_* value must be above 0",
    )
    return retention


def _parse_maintenance(r: _Reader) -> Maintenance:
    m = r.defaults_or_given("maintenance", Maintenance())
    m.prune_weekday = m.prune_weekday.lower()
    r.check(m.prune_interval_days >= 0, "maintenance.prune_interval_days must be 0 or more")
    r.check(
        m.prune_weekday in ("", *WEEKDAYS),
        f'maintenance.prune_weekday must be one of {", ".join(WEEKDAYS)} or "" (any day), '
        f"not {m.prune_weekday!r}",
    )
    subset_ok = bool(_SUBSET_RE.match(m.check_subset)) and 0 < float(m.check_subset[:-1]) <= 100
    r.check(
        subset_ok,
        f'maintenance.check_subset must be a percentage above 0 and at most 100, like "5%", '
        f"not {m.check_subset!r}",
    )
    return m


def _parse_freshness(r: _Reader) -> Freshness | None:
    if "freshness_check" not in r.data:
        return None
    if not isinstance(r.data["freshness_check"], dict):
        r.table("freshness_check")  # reports it; checking glob too would only repeat the problem
        return None
    glob = r.get("freshness_check", "glob", str, "")
    r.check(glob.startswith("/"), "freshness_check.glob must be an absolute path pattern")
    max_age = r.get("freshness_check", "max_age_h", float, 30)
    r.check(max_age > 0, "freshness_check.max_age_h must be above 0")
    return Freshness(glob, max_age)


def _parse_report(r: _Reader) -> Report:
    report = r.defaults_or_given("report", Report())
    if report.timezone:
        r.check(
            _valid_timezone(report.timezone),
            f"report.timezone: unknown timezone {report.timezone!r}",
        )
    r.check(report.log_keep_days >= 1, "report.log_keep_days must be 1 or more")
    r.check(report.mail_on in MAIL_ON, f"report.mail_on must be one of {', '.join(MAIL_ON)}")
    return report


def _parse_restore(r: _Reader) -> Restore:
    restore = Restore(
        test_include=r.str_list("restore", "test_include", []),
        max_age_h=r.get("restore", "max_age_h", float, Restore.max_age_h),
    )
    r.check(restore.max_age_h >= 0, "restore.max_age_h must be 0 or more")
    for p in restore.test_include:
        r.check(
            not p.startswith("/") and ".." not in PurePosixPath(p).parts,
            f"restore.test_include: {p!r} must be a path relative to a source, without '..'",
        )
    return restore


def parse(data: dict[str, Any]) -> Config:
    """Build a Config from TOML data, with defaults for what is left out. Raises ConfigError."""
    r = _Reader(data)
    r.check_unknown()
    cfg = Config(
        _parse_backup(r),
        _parse_retention(r),
        _parse_maintenance(r),
        _parse_freshness(r),
        _parse_report(r),
        _parse_restore(r),
    )
    if r.problems:
        raise ConfigError(r.problems)
    return cfg


def _clean_abs(path: str) -> str:
    """`/srv//a/` -> `/srv/a`; `//a` -> `/a` (POSIX keeps a leading `//`, restic would not)."""
    return str(PurePosixPath("/" + path.lstrip("/"))) if path.startswith("/") else path


def _valid_timezone(name: str) -> bool:
    try:
        zoneinfo.ZoneInfo(name)
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        return False
    return True


def load_file(path: Path) -> Config:
    text = paths.read_text(path, "config file")
    try:
        data = tomllib.loads(text)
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


# --- describing ---------------------------------------------------------------------------------


def prune_rule(m: Maintenance) -> str:
    """The prune rule in words: `on sun, at least 7 days apart`."""
    day = f"on {m.prune_weekday}" if m.prune_weekday else "on any day"
    if m.prune_interval_days:
        return f"{day}, at least {m.prune_interval_days} day(s) apart"
    return f"every run {day}" if m.prune_weekday else "every run"


def summary_rows(cfg: Config) -> Rows:
    """The settings as report rows, for init, update-config and status."""
    b, r, m = cfg.backup, cfg.retention, cfg.maintenance
    rows = [("Sources", ", ".join(b.sources))]
    if b.exclude:
        rows.append(("Exclude", ", ".join(b.exclude)))
    rows += [
        (
            "Keep",
            f"{r.keep_daily} daily, {r.keep_weekly} weekly, {r.keep_monthly} monthly, "
            f"{r.keep_yearly} yearly",
        ),
        ("Prune", prune_rule(m)),
        ("Check", f"{m.check_subset} of the data, after each prune"),
    ]
    if cfg.freshness_check is not None:
        f = cfg.freshness_check
        rows.append(("Freshness", f"{f.glob}, at most {f.max_age_h:g} h old"))
    rows += [
        ("Timezone", cfg.report.timezone or "system"),
        ("Mail on", cfg.report.mail_on),
        ("Restore test", ", ".join(cfg.restore.test_include) or "the whole snapshot"),
    ]
    return rows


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
max_age_h    = {_num(cfg.restore.max_age_h)}  # restore --test warns if the latest snapshot is older
"""


# --- interactive -------------------------------------------------------------------------------


def _to_int(answer: str) -> int | str:
    """A whole number as an int; anything else stays text, so parse() names the problem."""
    number = parse_int(answer)
    return answer if number is None else number


def _to_float(answer: str) -> float | int | str:
    """A number as an int or a float; anything else stays text, so parse() names the problem."""
    number = _to_int(answer)
    if isinstance(number, int):
        return number
    try:
        return float(answer)
    except ValueError:
        return answer


def _dash(answer: str) -> str:
    return "" if answer == "-" else answer


class _Answers:
    """Collects answers as TOML-shaped data and checks each one as it is given, so a mistake
    is asked again on the spot instead of after every other question."""

    def __init__(self, prompter: Prompter) -> None:
        self.prompter = prompter
        # A valid stand-in until the real sources are given, so any answer can be checked alone.
        self.data: dict[str, dict[str, Any]] = {"backup": {"sources": ["/"]}}

    def _accept(self, section: str, key: str, value: Any) -> bool:
        trial = {name: dict(table) for name, table in self.data.items()}
        trial.setdefault(section, {})[key] = value
        try:
            parse(trial)
        except ConfigError as e:
            for problem in e.problems:
                ui.warn(problem)
            return False
        self.data = trial
        return True

    def ask(
        self,
        section: str,
        key: str,
        question: str,
        default: str | None,
        convert: Callable[[str], Any] = str,
    ) -> None:
        while True:
            answer = self.prompter.ask(question, default=default).strip()
            if self._accept(section, key, convert(answer)):
                return

    def ask_list(
        self,
        section: str,
        key: str,
        question: str,
        *,
        required: bool,
        current: list[str] | None = None,
        what: str = "",
    ) -> None:
        """Ask for the items one by one; with `current` items, first offer to keep them all."""
        if current:
            keep = f"Keep {what}: {', '.join(current)}?"
            if self.prompter.confirm(keep, default=True) and self._accept(
                section, key, list(current)
            ):
                return
        items: list[str] = []
        while True:
            label = question if not items else f"{question} (empty to finish)"
            value = self.prompter.ask(label, default="" if items or not required else None)
            value = value.strip()
            if not value:
                if items or not required:
                    self._accept(section, key, items)
                    return
            elif self._accept(section, key, [*items, value]):
                items.append(value)

    def confirm(self, section: str, key: str, question: str, default: bool) -> None:
        self.data.setdefault(section, {})[key] = self.prompter.confirm(question, default=default)


def build_interactive(prompter: Prompter, current: Config | None = None) -> Config:
    """Ask for each setting, Enter keeping `current`'s value (the defaults for a new profile).
    Only on a TTY."""
    a = _Answers(prompter)
    cur = current or Config(Backup(sources=[]))
    b, ret, m, rp, rs = cur.backup, cur.retention, cur.maintenance, cur.report, cur.restore

    a.ask_list(
        "backup",
        "sources",
        "Path to back up (absolute)",
        required=True,
        current=b.sources,
        what="the paths to back up",
    )
    a.ask_list(
        "backup",
        "exclude",
        "Exclude pattern (empty for none)",
        required=False,
        current=b.exclude,
        what="the exclude patterns",
    )
    a.data["backup"]["extra_args"] = list(b.extra_args)  # an escape hatch: only in the file
    a.confirm("backup", "exclude_caches", "Skip dirs with a CACHEDIR.TAG?", b.exclude_caches)
    a.confirm(
        "backup",
        "one_file_system",
        "Stay on one filesystem (skip other mounts under a source)?",
        b.one_file_system,
    )
    # Stand-ins above 0, so "all of them are 0" is judged only once the last one is answered.
    a.data["retention"] = dict.fromkeys(RETENTION_KEYS, 1)
    for k in RETENTION_KEYS:
        a.ask(
            "retention",
            k,
            f"Snapshots to keep: {k.removeprefix('keep_')}",
            str(getattr(ret, k)),
            _to_int,
        )
    a.ask(
        "maintenance",
        "prune_interval_days",
        "Prune at most every N days",
        str(m.prune_interval_days),
        _to_int,
    )
    a.ask(
        "maintenance",
        "prune_weekday",
        "Prune only on this weekday (mon…sun, or - for any day)",
        m.prune_weekday or "-",
        _dash,
    )
    a.ask(
        "maintenance",
        "check_subset",
        "Share of the data to read back after each prune",
        m.check_subset,
    )
    a.ask(
        "report",
        "timezone",
        "Timezone for reports, e.g. Asia/Kolkata (- for the system timezone)",
        rp.timezone or "-",
        _dash,
    )
    a.ask("report", "log_keep_days", "Keep log files for N days", str(rp.log_keep_days), _to_int)
    a.ask("report", "mail_on", "Send mail on (always/warning/failure)", rp.mail_on)
    a.ask_list(
        "restore",
        "test_include",
        "Path for `restore --test`, relative to a source (empty for the whole snapshot)",
        required=False,
        current=rs.test_include,
        what="the restore test paths",
    )
    a.ask(
        "restore",
        "max_age_h",
        "Warn in a restore test when the latest snapshot is older than N h (0 = never)",
        _num(rs.max_age_h),
        _to_float,
    )
    fresh = cur.freshness_check
    if prompter.confirm(
        "Warn when a file (such as a database dump) gets too old?", default=fresh is not None
    ):
        a.ask(
            "freshness_check",
            "glob",
            "File pattern (absolute, e.g. /srv/app/backups/*.sql.gz)",
            fresh.glob if fresh else None,
        )
        a.ask(
            "freshness_check",
            "max_age_h",
            "Warn when the newest match is older than N hours",
            _num(fresh.max_age_h) if fresh else "30",
            _to_float,
        )
    return parse(a.data)
