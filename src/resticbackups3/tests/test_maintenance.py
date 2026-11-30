from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone

import pytest

from resticbackups3 import maintenance, restic
from resticbackups3.config import Maintenance, Retention

SUN = datetime(2026, 11, 29, 4, 0, 10, tzinfo=UTC)  # a Sunday
MON = SUN + timedelta(days=1)


def _m(interval: int = 7, weekday: str = "sun") -> Maintenance:
    return Maintenance(prune_interval_days=interval, prune_weekday=weekday)


# --- arguments -----------------------------------------------------------------------------------


def test_keep_args_leave_out_zeros() -> None:
    r = Retention(keep_daily=7, keep_weekly=0, keep_monthly=6, keep_yearly=0)
    assert maintenance.keep_args(r) == ["--keep-daily", "7", "--keep-monthly", "6"]


def test_forget_selects_by_profile_tag_in_one_group() -> None:
    args = maintenance.forget_args(Retention(keep_daily=3, keep_weekly=0, keep_monthly=0), "demo")
    assert args == [
        *("forget", "--json", "--retry-lock", "2m", "--tag", "profile:demo", "--group-by", ""),
        *("--keep-daily", "3"),
    ]


def test_every_step_waits_for_a_lock() -> None:
    steps = [maintenance.forget_step(Retention(), "demo"), maintenance.PRUNE_STEP]
    for step in [*steps, maintenance.check_step("5%")]:
        at = step.args.index("--retry-lock")
        assert step.args[at + 1] == restic.RETRY_LOCK == "2m"
    assert restic.REPO_TIMEOUT > 120  # forget's own limit: it must fail on the lock, not on time


# --- the prune rule ------------------------------------------------------------------------------


def test_days_are_calendar_days() -> None:
    last = SUN - timedelta(days=7) + timedelta(seconds=20)  # 04:00:30, a week ago
    assert maintenance.days_between(last, SUN) == 7  # 6.99 days, but 7 dates apart


def test_days_count_in_nows_timezone() -> None:
    ist = timezone(timedelta(hours=5, minutes=30))
    last = datetime(2026, 11, 28, 20, 0, tzinfo=UTC)  # already the 29th in IST
    assert maintenance.days_between(last, SUN.astimezone(ist)) == 0


@pytest.mark.parametrize(
    ("m", "last", "now", "due"),
    [
        # both set (the default): the weekday, and at least N days since the last prune
        (_m(), None, SUN, True),
        (_m(), None, MON, False),
        (_m(), SUN - timedelta(days=7), SUN, True),
        (_m(), SUN - timedelta(days=3), SUN, False),  # pruned by hand on Thursday
        (_m(14), SUN - timedelta(days=7), SUN, False),
        (_m(14), SUN - timedelta(days=14), SUN, True),
        (_m(), SUN - timedelta(days=8), MON, False),  # a missed Sunday waits for the next
        # only the interval
        (_m(7, ""), None, MON, True),
        (_m(7, ""), MON - timedelta(days=6), MON, False),
        (_m(7, ""), MON - timedelta(days=7), MON, True),
        # only the weekday: interval 0 means no minimum
        (_m(0, "sun"), SUN, SUN, True),  # even twice on the same Sunday
        (_m(0, "sun"), SUN - timedelta(days=1), MON, False),
        # neither: every run
        (_m(0, ""), MON, MON, True),
        # a last prune after today (a wrong clock) is not counted
        (_m(), SUN + timedelta(days=3), SUN, True),
        (_m(0, ""), MON + timedelta(days=400), MON, True),
        (_m(), SUN + timedelta(days=3), MON, False),  # the weekday still applies
    ],
)
def test_prune_due(m: Maintenance, last: datetime | None, now: datetime, due: bool) -> None:
    assert (maintenance.prune_blockers(m, last, now) == []) is due


def test_prune_blockers_say_why() -> None:
    blockers = maintenance.prune_blockers(_m(), SUN - timedelta(days=4), MON)
    assert blockers == [
        "last prune 2026-11-25, 5 day(s) ago (at least 7 between prunes)",
        "prunes run on sun, today is mon",
    ]


# --- output --------------------------------------------------------------------------------------


def _out(stdout: str) -> restic.Result:
    return restic.Result(0, stdout, "")


def test_forget_text() -> None:
    groups = [{"keep": [{}, {}, {}], "remove": [{}]}, {"keep": [{}], "remove": None}]
    assert maintenance.forget_text(_out(json.dumps(groups))) == "kept 4, removed 1"
    assert maintenance.forget_text(_out("\n")) == "kept 0, removed 0"  # no snapshot matched
    assert maintenance.forget_text(_out("{}")) == "done"
