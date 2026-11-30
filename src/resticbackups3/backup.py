"""`rbs3 backup <profile>`: lock, pre-flight, freshness check, `restic backup`, maintenance
(forget, prune, check), stats, state.json, report, and with --mail the report email.

The run around these steps (lock, log, report, mail) is job.py's, shared with restore.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from resticbackups3 import config, freshness, job, maintenance, profile, report, restic, state
from resticbackups3.config import Config
from resticbackups3.errors import Rbs3Error
from resticbackups3.report import count, human_bytes, human_duration, short_id
from resticbackups3.runner import Run
from resticbackups3.state import State
from resticbackups3.utils import bullet_list, join_under

KIND = "backup"


# --- restic arguments ----------------------------------------------------------------------------


def exclude_patterns(cfg: config.Backup) -> list[str]:
    """Each relative pattern once per source (`thumbs` -> `/srv/lib/thumbs`); absolute ones as-is.

    restic matches a relative pattern at any depth, which would also drop an unrelated `thumbs`
    deep inside a source; rooting it at each source keeps the meaning the config documents. The
    source part is escaped, so a source named like `/srv/photos[2024]` is not read as a glob.
    """
    out: list[str] = []
    for pattern in cfg.exclude:
        if pattern.startswith("/"):
            out.append(pattern)
        else:
            out += [join_under(restic.escape_pattern(s), pattern) for s in cfg.sources]
    return list(dict.fromkeys(out))


def backup_args(cfg: config.Backup, name: str, *, dry_run: bool) -> list[str]:
    args = ["backup", "--json", "--retry-lock", restic.RETRY_LOCK]
    args += ["--tag", profile.TAG, "--tag", profile.snapshot_tag(name)]
    if cfg.exclude_caches:
        args.append("--exclude-caches")
    if cfg.one_file_system:
        args.append("--one-file-system")
    if dry_run:
        args.append("--dry-run")
    for pattern in exclude_patterns(cfg):
        args += ["--exclude", pattern]
    return [*args, *cfg.extra_args, "--", *cfg.sources]


def progress_text(msg: Mapping[str, Any]) -> str:
    """`Backing up… 42% · 12,034/28,410 files · 31.2 GiB/74.0 GiB · ETA 6m`."""
    return report.progress_text("Backing up", msg, "files_done", "bytes_done")


def summary_rows(s: Mapping[str, Any], *, dry_run: bool) -> list[tuple[str, str]]:
    """The "This run" part of the report, from restic's backup summary."""
    uploaded = s.get("data_added_packed", s.get("data_added", 0))  # packed: restic ≥ 0.17
    snapshot_id = s.get("snapshot_id")
    snapshot = short_id(str(snapshot_id)) if snapshot_id else "none made (nothing changed)"
    rows = [] if dry_run else [("Snapshot", snapshot)]
    return [
        *rows,
        (
            "Files",
            f"{count(s.get('files_new', 0))} new, {count(s.get('files_changed', 0))} changed, "
            f"{count(s.get('files_unmodified', 0))} unmodified",
        ),
        (
            "Processed",
            f"{count(s.get('total_files_processed', 0))} files, "
            f"{human_bytes(s.get('total_bytes_processed', 0))}",
        ),
        ("Would upload" if dry_run else "Uploaded", human_bytes(uploaded)),
        ("restic took", human_duration(s.get("total_duration", 0))),
    ]


# --- steps ---------------------------------------------------------------------------------------


def check_freshness(run: Run, cfg: Config) -> None:
    if cfg.freshness_check is None:
        return
    problem = freshness.check(cfg.freshness_check)
    if problem:
        run.warn(problem)
    else:
        run.step(f"Freshness check passed: {cfg.freshness_check.glob}")


UNREADABLE_SHOWN = 10  # the rest are in the log


def unreadable_warning(lines: Sequence[str], fallback: str) -> str:
    """One warning for every file restic could not read, listing the first few.

    `fallback` (restic's own words) stands in when restic named no item.
    """
    if not lines:
        return f"the snapshot is incomplete: {fallback or 'restic exited 3'}"
    shown = list(lines[:UNREADABLE_SHOWN])
    if len(lines) > len(shown):
        shown.append(f"… and {count(len(lines) - len(shown))} more, listed in the log")
    return bullet_list(
        f"{count(len(lines))} item(s) could not be read, so the snapshot is incomplete", shown
    )


def run_restic_backup(run: Run, cfg: Config, *, dry_run: bool) -> dict[str, Any]:
    """`restic backup`, with the live progress line. Returns its summary."""
    run.step("Dry run: nothing is uploaded." if dry_run else "Backing up…")
    args = backup_args(cfg.backup, run.report.profile, dry_run=dry_run)
    r, got = run.call_with_progress(args, progress_text)
    unreadable = got.error_lines
    if got.summary is None or r.returncode not in (0, 3):
        detail = restic.failure_reason(r) or "; ".join(unreadable[-3:]) or "no summary"
        raise Rbs3Error(f"restic backup failed (exit {r.returncode}): {detail}")
    if r.returncode == 3:  # the snapshot was made, but some files could not be read
        run.warn(unreadable_warning(unreadable, r.tail(1)))
    return got.summary


def collect_stats(run: Run, snapshot_id: str) -> None:
    """The "Repository" part of the report. Missing numbers are warnings, not failures."""
    run.step("Reading repository stats…")
    tag = profile.snapshot_tag(run.report.profile)
    raw = run.call_json(["stats", "--json", "--mode", "raw-data"], "the repository size", dict)
    if raw is not None:
        run.report.repository.append(("Size", human_bytes(raw.get("total_size", 0))))
    restore = run.call_json(
        ["stats", snapshot_id, "--json", "--mode", "restore-size"],
        "the snapshot's restore size",
        dict,
    )
    if restore is not None:
        run.report.repository.append(
            (
                "Latest restores to",
                f"{human_bytes(restore.get('total_size', 0))}, "
                f"{count(restore.get('total_file_count', 0))} files and dirs",
            )
        )
    snaps = run.call_json(["snapshots", "--json", "--tag", tag], "the snapshot list", list)
    if snaps is not None:
        run.report.repository.append((f"Snapshots ({tag})", count(len(snaps))))


def steps(run: Run, cfg: Config, st: State, *, dry_run: bool) -> None:
    job.preflight(run)
    check_freshness(run, cfg)
    summary = run_restic_backup(run, cfg, dry_run=dry_run)
    run.report.this_run = summary_rows(summary, dry_run=dry_run)
    if dry_run:
        return
    maintenance.maintain(run, cfg, st, run.report.started)
    # No snapshot_id: `--skip-if-unchanged` (in extra_args) found nothing new, so none was made.
    if snapshot_id := summary.get("snapshot_id"):
        collect_stats(run, str(snapshot_id))  # after the prune, so the size is the new one


# --- the command ---------------------------------------------------------------------------------


def backup(name: str, *, dry_run: bool = False, mail: bool = False) -> int:
    """Run one backup of profile `name`; returns the exit code (0 OK, 3 WARNING, 1 FAILED).

    Raises lock.Locked (exit 75) or an Rbs3Error when the run cannot start (see job.execute).
    A dry run changes nothing, state.json included.
    """

    def run_steps(run: Run, cfg: Config, st: State) -> None:
        steps(run, cfg, st, dry_run=dry_run)

    record = None if dry_run else state.BACKUP
    return job.execute(name, job.Job(KIND, run_steps, record, dry_run), mail=mail)
