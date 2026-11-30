"""After a backup: `restic forget` every run, `prune` on a prune day, `check` after each prune.

The prune rule (section 8 of the plan): prune when at least `prune_interval_days` calendar days
have passed since the last successful prune, and today is `prune_weekday`. Either part may be
switched off (0, ""). A missed prune weekday waits for the next one.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from resticbackups3 import profile, restic, state
from resticbackups3.config import RETENTION_KEYS, WEEKDAYS, Config, Maintenance, Retention
from resticbackups3.errors import Rbs3Error
from resticbackups3.report import Status, count, human_duration
from resticbackups3.runner import Run
from resticbackups3.state import State

# --- restic arguments ----------------------------------------------------------------------------


def keep_args(r: Retention) -> list[str]:
    """`--keep-daily 7 --keep-weekly 4 …`, leaving out the zeros (restic's "keep none")."""
    out: list[str] = []
    for key in RETENTION_KEYS:
        if (n := getattr(r, key)) > 0:
            out += [f"--{key.replace('_', '-')}", str(n)]
    return out


def forget_args(r: Retention, name: str) -> list[str]:
    # `--group-by ''`: the profile's snapshots are one group, so a new hostname (a new VPS) or a
    # changed source list does not start a second retention series beside the old one.
    tag = profile.snapshot_tag(name)
    return [
        *("forget", "--json", "--retry-lock", restic.RETRY_LOCK),
        *("--tag", tag, "--group-by", ""),
        *keep_args(r),
    ]


def check_args(subset: str) -> list[str]:
    return ["check", "--retry-lock", restic.RETRY_LOCK, "--read-data-subset", subset]


# --- the prune rule ------------------------------------------------------------------------------


def days_between(earlier: datetime, now: datetime) -> int:
    """Calendar days from `earlier` to `now`, in `now`'s timezone.

    Calendar days, not 24-hour periods: a prune at 04:00:30 last Sunday must not make today's
    04:00:10 run "6 days" and skip a whole week.
    """
    return (now.date() - earlier.astimezone(now.tzinfo).date()).days


def weekday(now: datetime) -> str:
    return WEEKDAYS[now.weekday()]


def prune_blockers(m: Maintenance, last_prune: datetime | None, now: datetime) -> list[str]:
    """Why no prune is due at `now`; an empty list when one is.

    A last prune dated after today (the clock was wrong then, or is now) is not counted:
    otherwise it would hold off every prune until that date comes round, maybe years later.
    """
    out = []
    if last_prune is not None:
        days = days_between(last_prune, now)
        if 0 <= days < m.prune_interval_days:
            out.append(
                f"last prune {last_prune:%Y-%m-%d}, {days} day(s) ago "
                f"(at least {m.prune_interval_days} between prunes)"
            )
    if m.prune_weekday and weekday(now) != m.prune_weekday:
        out.append(f"prunes run on {m.prune_weekday}, today is {weekday(now)}")
    return out


# --- reading restic's output ---------------------------------------------------------------------


def _sum_of(groups: Sequence[Any], key: str) -> int:
    return sum(len(g.get(key) or []) for g in groups if isinstance(g, dict))


def forget_text(r: restic.Result) -> str:
    """`kept 12, removed 2` from `forget --json`'s groups; `done` if its output is unexpected.

    restic prints nothing at all when no snapshot has the profile's tag.
    """
    if not r.stdout.strip():
        return "kept 0, removed 0"
    doc = restic.json_or_none(r)
    if not isinstance(doc, list):
        return "done"
    return f"kept {count(_sum_of(doc, 'keep'))}, removed {count(_sum_of(doc, 'remove'))}"


# --- steps ---------------------------------------------------------------------------------------


Describe = Callable[[restic.Result, float], str]


@dataclass(frozen=True)
class Step:
    title: str  # the report row
    doing: str  # the console line while it runs
    args: tuple[str, ...]
    done: Describe  # the report row's text, from restic's result and the seconds it took
    timeout: float


def run_step(run: Run, step: Step) -> bool:
    """Run one step and add its report row. False when it failed; the run is then FAILED."""
    run.step(step.doing)
    try:
        r, seconds = run.call_timed(step.args, timeout=step.timeout)
    except Rbs3Error as e:  # a timeout, or restic gone
        problem = str(e)
    else:
        if r.returncode == 0:
            run.report.maintenance.append((step.title, step.done(r, seconds)))
            return True
        problem = f"exit {r.returncode}: {restic.failure_reason(r) or 'no output'}"
    run.fail(f"restic {step.args[0]} failed ({problem})")
    run.report.maintenance.append((step.title, "FAILED"))
    return False


def _took(prefix: str) -> Describe:
    return lambda _r, seconds: f"{prefix} in {human_duration(seconds)}"


def forget_step(retention: Retention, name: str) -> Step:
    return Step(
        "Forget",
        "Forgetting snapshots the retention policy no longer keeps…",
        tuple(forget_args(retention, name)),
        lambda r, _s: forget_text(r),
        restic.REPO_TIMEOUT,
    )


PRUNE_STEP = Step(
    "Prune",
    "Pruning unused data (this can take a while)…",
    ("prune", "--retry-lock", restic.RETRY_LOCK),
    _took("done"),
    restic.LONG_TIMEOUT,
)


def check_step(subset: str) -> Step:
    return Step(
        "Check",
        f"Checking the repository, reading {subset} of the data…",
        tuple(check_args(subset)),
        _took(f"passed, {subset} of the data read,"),
        restic.LONG_TIMEOUT,
    )


def maintain(run: Run, cfg: Config, st: State, now: datetime) -> None:
    """forget; then, on a prune day, prune and check. Records each prune and check in `st`.

    Both are dated `now`, the run's start, not the moment they ran: the prune rule counts
    calendar days from the run's start, so a prune that finishes after midnight must not move
    the next prune day back by one (a Saturday-night run dated Sunday would skip next Saturday).
    """
    if not run_step(run, forget_step(cfg.retention, run.report.profile)):
        return
    last_prune = st.last_at(state.PRUNE)
    if last_prune is not None and days_between(last_prune, now) < 0:
        run.warn(
            f"the last prune is dated {last_prune:%Y-%m-%d}, after today: the clock was wrong "
            "then or is wrong now. It is not counted for the prune rule."
        )
    blockers = prune_blockers(cfg.maintenance, last_prune, now)
    if blockers:
        why = "; ".join(blockers)
        run.step(f"Prune not due: {why}")
        run.report.maintenance.append(("Prune", f"not due: {why}"))
        return
    if not run_step(run, PRUNE_STEP):
        return  # not recorded: the next run tries again
    st.record(state.PRUNE, now, Status.OK.name)
    checked = run_step(run, check_step(cfg.maintenance.check_subset))
    st.record(state.CHECK, now, (Status.OK if checked else Status.FAILED).name)
