"""`rbs3 cronjob`: one /etc/cron.d/resticbackups3-<profile> file per profile.

The file holds the profile's backup job and, optionally, its restore-test job:

    # managed by resticbackups3, do not edit; change with `rbs3 cronjob`
    SHELL=/bin/sh
    PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
    0 4 * * * root /…/bin/python -m resticbackups3 backup p --mail --silent >/dev/null 2>&1

Each job runs the absolute path of the Python that runs rbs3, so it works wherever pip, pipx or
uv put it. There is no CRON_TZ line: Debian's and Ubuntu's cron ignore it, so a schedule is in
the system's timezone, and the next runs are shown in it.

The schedule is checked against what every cron takes (5 fields, numbers, ranges, steps, lists,
a month or weekday name standing alone, or an @-macro), then croniter works out the next runs.
"""

from __future__ import annotations

import re
import shlex
import shutil
import sys
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from pathlib import Path

from croniter import CroniterBadDateError, croniter

from resticbackups3 import config, notify, paths, profile, ui
from resticbackups3.errors import EXIT_OK, Rbs3Error
from resticbackups3.report import Rows
from resticbackups3.utils import columns

BACKUP = "backup"
RESTORE_TEST = "restore-test"
KINDS = (BACKUP, RESTORE_TEST)
FILE_PREFIX = "resticbackups3-"
HEADER = "# managed by resticbackups3, do not edit; change with `rbs3 cronjob`"
ENV_LINES = ("SHELL=/bin/sh", "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
QUIET = ">/dev/null 2>&1"
USER = "root"
MACROS = ("@yearly", "@annually", "@monthly", "@weekly", "@daily", "@midnight", "@hourly")
MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
DAYS = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")
NEXT_SHOWN = 3
EXAMPLE = '"0 4 * * *"'


@dataclass(frozen=True)
class Field:
    name: str
    low: int
    high: int
    names: tuple[str, ...] = ()


FIELDS = (
    Field("minute", 0, 59),
    Field("hour", 0, 23),
    Field("day of month", 1, 31),
    Field("month", 1, 12, MONTHS),
    Field("day of week", 0, 7, DAYS),  # 0 and 7 are both Sunday
)
# A step only after * or a range: vixie cron (Debian's) reads `5/15` as an error.
_ITEM_RE = re.compile(r"^(?:\*|(\d+)-(\d+)|(\d+))(?:/(\d+))?$")


# --- schedules -----------------------------------------------------------------------------------


def _field_problem(f: Field, text: str) -> str | None:
    if text in f.names:
        return None
    for item in text.split(","):
        m = _ITEM_RE.match(item)
        if m is None:
            names = f" or one name alone ({f.names[0]}…{f.names[-1]})" if f.names else ""
            return (
                f"{f.name} {text!r}: use *, numbers, ranges (1-5), steps (*/2) and lists (1,3)"
                + names
            )
        low, high, single, step = m.groups()
        if single is not None and step is not None:
            return f"{f.name} {text!r}: a step goes after * or a range (*/15, 0-30/15)"
        numbers = [int(n) for n in (low, high, single) if n is not None]
        if any(not f.low <= n <= f.high for n in numbers):
            return f"{f.name} {text!r}: numbers must be {f.low}-{f.high}"
        if low is not None and int(low) > int(high):
            return f"{f.name} {text!r}: a range must go from low to high"
        if step is not None and int(step) == 0:
            return f"{f.name} {text!r}: a step must be 1 or more"
    return None


def check_schedule(text: str) -> str:
    """The schedule in its saved form (lowercase, single spaces); an Rbs3Error saying what is
    wrong with it otherwise."""
    parts = text.lower().split()
    if len(parts) == 1 and parts[0].startswith("@"):
        if parts[0] not in MACROS:
            raise Rbs3Error(
                f"schedule {text!r}: use one of {', '.join(MACROS)} (an @reboot backup would "
                "run at every boot only)"
            )
        return parts[0]
    if len(parts) != len(FIELDS):
        extra = " (cron has no seconds field)" if len(parts) == 6 else ""
        raise Rbs3Error(
            f"schedule {text!r} has {len(parts)} field(s), not 5: minute hour day-of-month "
            f'month day-of-week, like "0 4 * * *"{extra}'
        )
    for f, part in zip(FIELDS, parts, strict=True):
        if why := _field_problem(f, part):
            raise Rbs3Error(f"schedule {text!r}: {why}")
    schedule = " ".join(parts)
    if not croniter.is_valid(schedule):
        raise Rbs3Error(f"schedule {text!r} is not valid")
    next_runs(schedule, datetime.now(), 1)  # a date that never comes (Feb 30) raises here
    return schedule


def next_runs(schedule: str, now: datetime, n: int = NEXT_SHOWN) -> list[datetime]:
    """The next `n` times `schedule` fires after `now` (cron's wall clock: naive local time);
    an Rbs3Error when it never fires, as on a day the month does not have."""
    it = croniter(schedule, now)
    try:
        return [it.get_next(datetime) for _ in range(n)]
    except CroniterBadDateError:
        raise Rbs3Error(f"schedule {schedule!r} never runs: no month has that day") from None


def runs_on(schedule: str, weekday: str, today: datetime, weeks: int = 53) -> bool:
    """Whether `schedule` fires on `weekday` (mon…sun) on any of the next `weeks` such days."""
    first = today.date() + timedelta(days=(DAYS.index(weekday) - (today.isoweekday() % 7)) % 7)
    for week in range(weeks):
        start = datetime.combine(first + timedelta(weeks=week), time.min)
        if next_runs(schedule, start - timedelta(seconds=1), 1)[0] < start + timedelta(days=1):
            return True
    return False


def hint(name: str) -> str:
    """How to add a job, in the messages that say there is none."""
    return f"rbs3 cronjob {name} {EXAMPLE} --mail --silent"


def when_text(times: list[datetime]) -> str:
    return ", ".join(f"{t:%a %Y-%m-%d %H:%M}" for t in times)


# --- the cron file -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Entry:
    kind: str  # BACKUP or RESTORE_TEST
    schedule: str
    python: str  # the absolute path of the Python that runs rbs3
    flags: tuple[str, ...] = ()  # --mail, --silent

    def command(self, name: str) -> list[str]:
        verb = ["backup", name] if self.kind == BACKUP else ["restore", name, "--test"]
        return [self.python, "-m", "resticbackups3", *verb, *self.flags]

    def line(self, name: str) -> str:
        return f"{self.schedule} {USER} {shlex.join(self.command(name))} {QUIET}"

    @property
    def python_missing(self) -> bool:
        return not Path(self.python).exists()


def cron_dir() -> Path:
    return paths.root() / "etc" / "cron.d"


def cron_file(name: str) -> Path:
    return cron_dir() / f"{FILE_PREFIX}{name}"


def parse_line(line: str) -> tuple[str, Entry] | None:
    """The profile and Entry of one job line rbs3 wrote; None for any other line."""
    try:
        tokens = shlex.split(line)
    except ValueError:
        return None
    n = 1 if tokens and tokens[0].startswith("@") else len(FIELDS)
    if len(tokens) < n + 6 or tokens[n] != USER or tokens[n + 2 : n + 4] != ["-m", paths.APP]:
        return None
    schedule, python, rest = " ".join(tokens[:n]), tokens[n + 1], tokens[n + 4 :]
    rest = [t for t in rest if t not in (">/dev/null", "2>&1")]
    if len(rest) < 2:  # a verb and a profile, at least
        return None
    if rest[:1] == ["backup"]:
        kind, name, flags = BACKUP, rest[1], rest[2:]
    elif rest[:1] == ["restore"] and "--test" in rest[2:]:
        kind, name, flags = RESTORE_TEST, rest[1], [f for f in rest[2:] if f != "--test"]
    else:
        return None
    return name, Entry(kind, schedule, python, tuple(flags))


def render(name: str, entries: dict[str, Entry]) -> str:
    jobs = [entries[k].line(name) for k in KINDS if k in entries]
    return "\n".join([HEADER, *ENV_LINES, *jobs]) + "\n"


def read(name: str) -> dict[str, Entry]:
    """The profile's jobs by kind; none when it has no cron file."""
    path = cron_file(name)
    if not path.exists():
        return {}
    out = {}
    for line in paths.read_text(path, "cron file").splitlines():
        parsed = parse_line(line)
        if parsed is not None and parsed[0] == name:
            out[parsed[1].kind] = parsed[1]
    return out


def write(name: str, entries: dict[str, Entry]) -> None:
    """Save the profile's jobs (root's, 0644, as cron wants); no jobs removes the file."""
    path = cron_file(name)
    if not entries:
        path.unlink(missing_ok=True)
        return
    for e in entries.values():
        if re.search(r"[%\n]", e.python):  # cron reads % as a line break
            raise Rbs3Error(f"cron cannot run a Python whose path has a % in it: {e.python}")
    paths.ensure_dir(cron_dir(), paths.DIR_MODE)
    paths.atomic_write(path, render(name, entries), paths.PUBLIC_MODE)


def profiles_with_jobs() -> list[str]:
    d = cron_dir()
    if not d.is_dir():
        return []
    names = (f.name.removeprefix(FILE_PREFIX) for f in d.glob(f"{FILE_PREFIX}*"))
    return sorted(n for n in names if profile.check_name(n) is None)


def describe(entry: Entry, now: datetime) -> str:
    """`0 4 * * * --mail --silent, next Mon 2026-12-01 04:00`, with a note when the Python it
    runs is gone (rbs3 uninstalled, or moved from pipx to uv)."""
    text = " ".join([entry.schedule, *entry.flags])
    if entry.python_missing:
        return f"{text}; BROKEN: {entry.python} is gone, run `rbs3 cronjob` again"
    try:
        return f"{text}; next {when_text(next_runs(entry.schedule, now, 1))}"
    except Rbs3Error as e:  # a file written by hand, or before rbs3 checked for this
        return f"{text}; BROKEN: {e}"


def rows(name: str, now: datetime) -> Rows:
    """The profile's jobs as report rows, for `rbs3 status`."""
    entries = read(name)
    if not entries:
        return [("Jobs", f"none; add one with `{hint(name)}`")]
    return [(e.kind, describe(e, now)) for e in entries.values()]


def broken(jobs: dict[str, Entry]) -> list[str]:
    """Why each of a profile's `jobs` cannot run, for doctor."""
    out = []
    for e in jobs.values():
        if e.python_missing:
            out.append(
                f"the {e.kind} cron job runs {e.python}, which no longer exists; run "
                "`rbs3 cronjob` again to fix it"
            )
        else:
            try:
                next_runs(e.schedule, _local_now(), 1)
            except Rbs3Error as why:
                out.append(f"the {e.kind} cron job: {why}; run `rbs3 cronjob` again")
    return out


# --- the commands --------------------------------------------------------------------------------


def _local_now() -> datetime:
    return datetime.now()  # naive local time: what cron itself goes by


def set_job(name: str, schedule: str, *, kind: str, flags: list[str]) -> int:
    """Add or replace the profile's `kind` job; prints the next runs and what to look out for."""
    p = profile.require(name)
    schedule = check_schedule(schedule)
    # Every check before the file is written: a job that is refused must not be left behind.
    if "--mail" in flags:
        notify.require_smtp(profile.load_env(name), name)
    cfg = config.load_file(p.config)
    now = _local_now()
    runs = next_runs(schedule, now)
    entries = read(name)
    replaced = kind in entries
    entries[kind] = Entry(kind, schedule, sys.executable, tuple(flags))
    write(name, entries)
    ui.ok(f"{'replaced' if replaced else 'added'} the {kind} job in {cron_file(name)}")
    ui.info(f"  {entries[kind].line(name)}")
    ui.info(f"Next runs (system time): {when_text(runs)}")
    if "--mail" not in flags:
        ui.warn("without --mail nobody hears of a failed run; only the log has it")
    weekday = cfg.maintenance.prune_weekday
    if kind == BACKUP and weekday and not runs_on(schedule, weekday, now):
        ui.warn(
            f"this schedule never runs on {weekday}, the prune day (maintenance."
            f"prune_weekday), so no backup will ever prune or check; change one of them"
        )
    if shutil.which("cron") is None and shutil.which("crond") is None:
        ui.warn("no cron daemon found on PATH; install cron (`sudo apt install cron`)")
    return EXIT_OK


def remove_job(name: str, kind: str | None) -> int:
    """Remove the profile's `kind` job, or (kind None) its cron file."""
    entries = read(name)
    gone = [k for k in KINDS if k in entries and kind in (None, k)]
    if not gone:
        what = f"no {kind} cron job" if kind else "no cron jobs"
        ui.info(f"Profile {name!r} has {what}; nothing to remove.")
        return EXIT_OK
    write(name, {k: e for k, e in entries.items() if k not in gone})
    ui.ok(f"removed the {' and '.join(gone)} job(s) of {name} from {cron_file(name)}")
    return EXIT_OK


def list_jobs() -> int:
    """`rbs3 cronjob list`: every profile's jobs, with their next run."""
    now = _local_now()
    cells = [["Profile", "Job", "Schedule and next run"]]
    for name in profiles_with_jobs():
        cells += [[name, e.kind, describe(e, now)] for e in read(name).values()]
    if len(cells) == 1:
        ui.info(f"No cron jobs. Add one with `{hint('<profile>')}`.")
        return EXIT_OK
    for line in columns(cells):
        ui.info(line)
    return EXIT_OK
