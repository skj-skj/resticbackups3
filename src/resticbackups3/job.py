"""One run of a profile command, start to end: what backup, restore and restore --test share.

The profile's lock, its `.env` and config, the log file, the Report, the state.json entry, the
console summary and, with --mail, the report email. A command gives only its own steps (a Job);
`execute` does the rest, the same way for each.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, tzinfo
from pathlib import Path

from resticbackups3 import config, creds, lock, notify, paths, profile, restic, runlog, state, ui
from resticbackups3.config import Config
from resticbackups3.errors import Rbs3Error
from resticbackups3.report import Report, Status, render_text, zone
from resticbackups3.runner import Run
from resticbackups3.state import State

Steps = Callable[[Run, Config, State], None]


@dataclass(frozen=True)
class Job:
    kind: str  # the report's kind and the log directory: backup, restore, restore-test
    steps: Steps
    record: str | None = None  # the state.json entry this run updates; None for none
    dry_run: bool = False


def secrets_of(values: Mapping[str, str]) -> list[str]:
    return [values[k] for k in creds.SECRET_NAMES if values.get(k)]


def log_dir(p: paths.ProfilePaths, kind: str) -> Path:
    return p.log / kind


# --- steps every command starts with -------------------------------------------------------------


def preflight(run: Run) -> None:
    """`restic unlock` (stale locks of dead runs only), then `restic cat config`."""
    run.step("Opening the repository…")
    run.call(["unlock"])  # a failure here shows again, explained, in `cat config`
    r = run.call(["cat", "config"])
    if why := restic.open_problem(r, run.values["RESTIC_REPOSITORY"]):
        raise Rbs3Error(why)


# --- before the run ------------------------------------------------------------------------------


def zone_of(cfg: Config | None) -> tzinfo:
    """`cfg`'s report.timezone; the system's without a config (it could not be read)."""
    return zone(cfg.report.timezone if cfg is not None else "")


def profile_zone(p: paths.ProfilePaths) -> tzinfo:
    """The profile's report.timezone, or the system's when the config cannot be read (a run
    that stopped early may have stopped on the config)."""
    try:
        return zone_of(config.load_file(p.config))
    except (Rbs3Error, KeyError, ValueError):
        return zone("")


def fail_early(
    p: paths.ProfilePaths, kind: str, values: Mapping[str, str], msg: str, *, mail: bool
) -> None:
    """A run that stops before the profile loads still leaves a log, if the profile has logs,
    and still mails, if --mail was given and the email settings could be read."""
    tz = profile_zone(p)
    secrets = secrets_of(values)
    report = Report(p.name, kind, datetime.now(tz))
    report.finished = report.started
    report.fail(runlog.redact(msg, secrets))
    note: notify.Note = notify.no_note
    with ExitStack() as stack:
        if p.log.is_dir():
            log = stack.enter_context(
                runlog.open_log(log_dir(p, kind), secrets, tz, report.started)
            )
            log.line(f"FAILED before the {kind} started: {msg}")
            report.log_path, report.log_tail, note = log.path, log.tail(), log.line
        if mail and notify.configured(values):
            # No mail_on: the config may be what failed, and every setting mails a failure.
            notify.deliver(report, values, note)


def load_config(p: paths.ProfilePaths) -> Config:
    if not p.config.exists():
        raise Rbs3Error(f"profile {p.name!r} has no {p.config}; run `rbs3 init {p.name}` again")
    return config.load_file(p.config)


def config_or_problem(p: paths.ProfilePaths) -> tuple[Config | None, str]:
    """The profile's config, or None and why it cannot be used: for the commands that report
    on a profile (status, list, doctor), where a broken file is news, not a failure."""
    try:
        return load_config(p), ""
    except Rbs3Error as e:
        return None, str(e)


def state_or_problem(p: paths.ProfilePaths) -> tuple[State, str]:
    """The profile's state (empty when it cannot be read), and why it cannot be."""
    try:
        return state.load(p.state_file), ""
    except Rbs3Error as e:
        return State(), str(e)


# --- state.json ----------------------------------------------------------------------------------


def load_state(run: Run, path: Path) -> State:
    """The profile's state; a damaged file is a warning and a fresh start, never a failure."""
    try:
        return state.load(path)
    except Rbs3Error as e:
        run.warn(f"{e}; starting a new one, so the next prune may come early")
        return State()


def save_state(run: Run, path: Path, st: State, kind: str) -> None:
    st.record(kind, run.report.started, run.report.status.name)
    try:
        state.save(path, st)
    except Rbs3Error as e:
        run.warn(str(e))


# --- after the run -------------------------------------------------------------------------------


def finish(run: Run) -> None:
    """The summary: at the end of the log, and on the console (stderr when the run failed)."""
    report = run.report
    report.finished = datetime.now(report.started.tzinfo)
    report.log_tail = run.log.tail()  # before the summary: the mail shows that on its own
    text = render_text(report)
    run.log.line("summary:\n" + text)
    if report.status is Status.FAILED:
        ui.err.print(text, markup=False, highlight=False)  # stays visible under --silent
    else:
        ui.info("\n" + text)


# --- the run -------------------------------------------------------------------------------------


def execute(name: str, job: Job, *, mail: bool = False) -> int:
    """Run `job` for profile `name`; returns the exit code (0 OK, 3 WARNING, 1 FAILED).

    Raises lock.Locked (exit 75) or an Rbs3Error when the run cannot start; both are logged,
    and with `mail` the second is mailed too. A refused lock is not: the run holding it mails.
    Ctrl+C, Ctrl+D or a "no" at a prompt is logged and raised again, without a mail.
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
            fail_early(p, job.kind, values, str(e), mail=mail and not isinstance(e, lock.Locked))
            raise
        return _run(p, values, cfg, job, mail=mail)


def _run(
    p: paths.ProfilePaths, values: dict[str, str], cfg: Config, job: Job, *, mail: bool
) -> int:
    tz = zone(cfg.report.timezone)
    started = datetime.now(tz)
    logs = log_dir(p, job.kind)
    with runlog.open_log(logs, secrets_of(values), tz, started) as log:
        report = Report(p.name, job.kind, started, log_path=log.path, dry_run=job.dry_run)
        run = Run(report, log, values)
        st = load_state(run, p.state_file) if job.record else State()

        def close() -> None:
            if job.record:
                save_state(run, p.state_file, st, job.record)
            finish(run)

        def report_it() -> None:
            close()
            if mail:
                notify.deliver(report, values, log.line, cfg.report.mail_on)

        try:
            job.steps(run, cfg, st)
        except (KeyboardInterrupt, EOFError):  # EOFError: Ctrl+D at a prompt
            run.fail("cancelled", console=False)  # the command line says so itself
            close()  # a prune that finished before Ctrl+C counts
            raise  # no mail: whoever pressed Ctrl+C is watching
        except Rbs3Error as e:
            run.fail(str(e))
        except Exception as e:  # a bug in rbs3: still logged and mailed, then the traceback
            run.fail(f"rbs3 crashed: {type(e).__name__}: {e}")
            report_it()
            raise
        report_it()
    runlog.remove_old(logs, cfg.report.log_keep_days)
    return report.status.exit_code
