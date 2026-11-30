"""`rbs3 adopt <profile> --tag OLD [--host OLD]`: take over snapshots made without rbs3.

It lists the snapshots with the old tag (and host), asks, then adds the tags `rbs3` and
`profile:<profile>` to them (`restic tag --add`, which works on restic 0.16). From then on the
profile's `forget`, `restore` and `snapshots` include them, and the old ones age out under the
profile's retention. Nothing is deleted here. The run is locked and logged like a backup.

A snapshot that already belongs to another profile (a `profile:<other>` tag) is left alone:
in two profiles, either one's forget could remove a snapshot the other still keeps.
"""

from __future__ import annotations

from resticbackups3 import job, profile, restic, snapshots, ui
from resticbackups3.config import Config
from resticbackups3.errors import Cancelled, Rbs3Error
from resticbackups3.runner import Run
from resticbackups3.snapshots import Snapshot
from resticbackups3.state import State
from resticbackups3.ui import Prompter

KIND = "adopt"


def find_args(tag: str, host: str | None) -> list[str]:
    return ["snapshots", "--json", "--tag", tag, *(["--host", host] if host else [])]


def tag_args(name: str, ids: list[str]) -> list[str]:
    own = ["--add", profile.TAG, "--add", profile.snapshot_tag(name)]
    return ["tag", "--retry-lock", restic.RETRY_LOCK, *own, "--", *ids]


def owners(s: Snapshot) -> set[str]:
    """The rbs3 profiles `s` belongs to, by its `profile:<name>` tags."""
    prefix = profile.snapshot_tag("")
    return {t.removeprefix(prefix) for t in s.tags if t.startswith(prefix)}


def sort_out(snaps: list[Snapshot], name: str) -> tuple[list[Snapshot], int, int]:
    """The snapshots to adopt; how many are this profile's already; how many another's."""
    mine = sum(1 for s in snaps if name in owners(s))
    others = sum(1 for s in snaps if owners(s) and name not in owners(s))
    return [s for s in snaps if not owners(s)], mine, others


def steps(run: Run, prompter: Prompter, tag: str, host: str | None, *, yes: bool) -> None:
    name = run.report.profile
    job.preflight(run)
    which = f"tag {tag}" + (f" and host {host}" if host else "")
    found = snapshots.from_result(run.call(find_args(tag, host)), run.values["RESTIC_REPOSITORY"])
    todo, mine, others = sort_out(found, name)
    if mine:
        run.step(f"{mine} snapshot(s) with {which} are already this profile's")
    if others:
        run.step(f"{others} snapshot(s) with {which} belong to another rbs3 profile: left alone")
    if not todo:
        run.step(f"No snapshot with {which} to adopt.")
        run.report.this_run.append(("Adopted", "none"))
        return
    run.step(f"Snapshots with {which}, newest first:")
    for line in snapshots.table(todo, run.report.tz):
        run.step("  " + line)
    question = (
        f"Tag these {len(todo)} snapshot(s) {profile.snapshot_tag(name)}? The next backup's "
        "forget then applies this profile's retention to them, and removes those it does not keep"
    )
    if not ui.decide(prompter, question, default=True, yes=yes):
        raise Cancelled
    run.step("Tagging…")
    r = run.call(tag_args(name, [s.id for s in todo]))
    if r.returncode != 0:
        raise Rbs3Error(f"restic tag failed (exit {r.returncode}): {restic.failure_reason(r)}")
    run.report.this_run.append(("Adopted", f"{len(todo)} snapshot(s) with {which}"))


def adopt(name: str, tag: str, host: str | None, prompter: Prompter, *, yes: bool) -> int:
    """Adopt profile `name`'s old snapshots; the exit code (0 OK, 1 FAILED)."""

    def run_steps(run: Run, _cfg: Config, _st: State) -> None:
        steps(run, prompter, tag, host, yes=yes)

    return job.execute(name, job.Job(KIND, run_steps))
