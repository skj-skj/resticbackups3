"""`rbs3 backup <profile>`: lock, pre-flight, freshness check, `restic backup`, maintenance
(forget, prune, check), stats, state.json, report, and with --mail the report email.

Every step goes through a `Run` (runner.py), which shows it on the console, writes it to the log
file and records it in the Report, so the three never disagree.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any

from resticbackups3 import (
    config,
    creds,
    freshness,
    lock,
    maintenance,
    notify,
    paths,
    profile,
    restic,
    runlog,
    state,
    ui,
)
from resticbackups3.config import Config
from resticbackups3.errors import Rbs3Error
from resticbackups3.report import (
    Report,
    Status,
    count,
    human_bytes,
    human_duration,
    render_text,
    short_id,
    zone,
)
from resticbackups3.runner import Run
from resticbackups3.state import State
from resticbackups3.utils import bullet_list

KIND = "backup"
EXIT_LOCKED = 75  # EX_TEMPFAIL: another run of this profile holds the lock


def secrets_of(values: Mapping[str, str]) -> list[str]:
    return [values[k] for k in creds.SECRET_NAMES if values.get(k)]


# --- restic arguments ----------------------------------------------------------------------------


def _escape_glob(path: str) -> str:
    """`path` as a restic pattern that matches only itself: `/srv/a[1]` -> `/srv/a\\[1\\]`."""
    return re.sub(r"([*?\[\]\\])", r"\\\1", path)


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
            out += [f"{_escape_glob(source.rstrip('/'))}/{pattern}" for source in cfg.sources]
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
    """`Backing up… 42% · 12,034/28,410 files · 31.2 GiB/74.0 GiB · ETA 6m` from a status message.

    The totals are missing while restic is still scanning, so each part shows only when known.
    """
    parts = [f"Backing up… {float(msg.get('percent_done', 0)) * 100:.0f}%"]
    if "total_files" in msg:
        parts.append(f"{count(msg.get('files_done', 0))}/{count(msg['total_files'])} files")
    if "total_bytes" in msg:
        parts.append(f"{human_bytes(msg.get('bytes_done', 0))}/{human_bytes(msg['total_bytes'])}")
    if msg.get("seconds_remaining"):
        parts.append(f"ETA {human_duration(msg['seconds_remaining'])}")
    return " · ".join(parts)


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


_OPEN_FAILURES = {
    restic.RepoState.MISSING: "no restic repository at {repo}; check RESTIC_REPOSITORY",
    restic.RepoState.WRONG_PASSWORD: "the repository at {repo} does not accept RESTIC_PASSWORD",
}


def preflight(run: Run) -> None:
    """`restic unlock` (stale locks of dead runs only), then `restic cat config`."""
    run.step("Opening the repository…")
    run.call(["unlock"])  # a failure here shows again, explained, in `cat config`
    r = run.call(["cat", "config"])
    repo_state = restic.classify_open(r)
    if repo_state is not restic.RepoState.OK:
        repo = run.values["RESTIC_REPOSITORY"]
        why = _OPEN_FAILURES.get(repo_state, "cannot open the repository at {repo}: {tail}")
        raise Rbs3Error(why.format(repo=repo, tail=r.tail(2)))


def check_freshness(run: Run, cfg: Config) -> None:
    if cfg.freshness_check is None:
        return
    problem = freshness.check(cfg.freshness_check)
    if problem:
        run.warn(problem)
    else:
        run.step(f"Freshness check passed: {cfg.freshness_check.glob}")


@dataclass
class _Collected:
    """The `on_message` of `restic backup`: shows progress, keeps the summary and the errors."""

    show: Callable[[str], None]
    summary: dict[str, Any] | None = None
    errors: list[dict[str, Any]] = field(default_factory=list)

    def __call__(self, msg: dict[str, Any]) -> None:
        kind = msg.get("message_type")
        if kind == "status":
            self.show(progress_text(msg))
        elif kind == "summary":
            self.summary = msg
        elif kind == "error":
            self.errors.append(msg)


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
    with ui.live_line() as show:
        got = _Collected(show)
        run.step("Dry run: nothing is uploaded." if dry_run else "Backing up…")
        r = run.call_stream(backup_args(cfg.backup, run.report.profile, dry_run=dry_run), got)

    unreadable = restic.error_lines(got.errors)
    for line in unreadable:
        run.log.line(f"restic: {line}")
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
    preflight(run)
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


def log_dir(p: paths.ProfilePaths) -> Path:
    return p.log / KIND


def early_zone(p: paths.ProfilePaths) -> tzinfo:
    """The profile's timezone for a run that stopped early; the config may be what failed."""
    try:
        return zone(config.load_file(p.config).report.timezone)
    except (Rbs3Error, KeyError, ValueError):
        return zone("")


def fail_early(p: paths.ProfilePaths, values: Mapping[str, str], msg: str, *, mail: bool) -> None:
    """A run that stops before the profile loads still leaves a log, if the profile has logs,
    and still mails, if --mail was given and the email settings could be read."""
    tz = early_zone(p)
    secrets = secrets_of(values)
    report = Report(p.name, KIND, datetime.now(tz))
    report.finished = report.started
    report.fail(runlog.redact(msg, secrets))
    note: notify.Note = notify.no_note
    with ExitStack() as stack:
        if p.log.is_dir():
            log = stack.enter_context(runlog.open_log(log_dir(p), secrets, tz, report.started))
            log.line(f"FAILED before the backup started: {msg}")
            report.log_path, report.log_tail, note = log.path, log.tail(), log.line
        if mail and notify.configured(values):
            # No mail_on: the config may be what failed, and every setting mails a failure.
            notify.deliver(report, values, note)


def load_config(p: paths.ProfilePaths) -> Config:
    if not p.config.exists():
        raise Rbs3Error(f"profile {p.name!r} has no {p.config}; run `rbs3 init {p.name}` again")
    return config.load_file(p.config)


def load_state(run: Run, path: Path) -> State:
    """The profile's state; a damaged file is a warning and a fresh start, never a failure."""
    try:
        return state.load(path)
    except Rbs3Error as e:
        run.warn(f"{e}; starting a new one, so the next prune may come early")
        return State()


def save_state(run: Run, path: Path, st: State) -> None:
    st.record(state.BACKUP, run.report.started, run.report.status.name)
    try:
        state.save(path, st)
    except Rbs3Error as e:
        run.warn(str(e))


def finish(run: Run) -> None:
    report = run.report
    report.finished = datetime.now(report.started.tzinfo)
    report.log_tail = run.log.tail()  # before the summary: the mail shows that on its own
    text = render_text(report)
    run.log.line("summary:\n" + text)
    if report.status is Status.FAILED:
        ui.err.print(text, markup=False, highlight=False)  # stays visible under --silent
    else:
        ui.info("\n" + text)


def close(run: Run, p: paths.ProfilePaths, st: State, *, dry_run: bool) -> None:
    if not dry_run:  # a dry run changes nothing, state.json included
        save_state(run, p.state_file, st)
    finish(run)


def backup(name: str, *, dry_run: bool = False, mail: bool = False) -> int:
    """Run one backup of profile `name`; returns the exit code (0 OK, 3 WARNING, 1 FAILED).

    Raises lock.Locked (exit 75) or an Rbs3Error when the run cannot start; both are logged,
    and with `mail` the second is mailed too. A refused lock is not: the run holding it mails.
    """
    p = profile.require(name)
    values: dict[str, str] = {}
    with ExitStack() as held:
        try:
            held.enter_context(lock.hold(p.lock, name))
            values = profile.load_env(name)
            if mail:
                notify.require_smtp(values, name)
            cfg = load_config(p)
        except Rbs3Error as e:
            fail_early(p, values, str(e), mail=mail and not isinstance(e, lock.Locked))
            raise
        return _run(p, values, cfg, dry_run=dry_run, mail=mail)


def _run(
    p: paths.ProfilePaths, values: dict[str, str], cfg: Config, *, dry_run: bool, mail: bool
) -> int:
    tz = zone(cfg.report.timezone)
    started = datetime.now(tz)
    with runlog.open_log(log_dir(p), secrets_of(values), tz, started) as log:
        report = Report(p.name, KIND, started, log_path=log.path, dry_run=dry_run)
        run = Run(report, log, values)
        st = State() if dry_run else load_state(run, p.state_file)  # a dry run never uses it

        def report_it() -> None:
            close(run, p, st, dry_run=dry_run)
            if mail:
                notify.deliver(report, values, log.line, cfg.report.mail_on)

        try:
            steps(run, cfg, st, dry_run=dry_run)
        except KeyboardInterrupt:
            run.fail("cancelled", console=False)  # the command line says so itself
            close(run, p, st, dry_run=dry_run)  # a prune that finished before Ctrl+C counts
            raise  # no mail: whoever pressed Ctrl+C is watching
        except Rbs3Error as e:
            run.fail(str(e))
        except Exception as e:  # a bug in rbs3: still logged and mailed, then the traceback
            run.fail(f"rbs3 crashed: {type(e).__name__}: {e}")
            report_it()
            raise
        report_it()
    runlog.remove_old(log_dir(p), cfg.report.log_keep_days)
    return report.status.exit_code
