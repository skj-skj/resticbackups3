"""`rbs3 status <profile>` and `rbs3 list`: what a profile is set to do, and how it went.

Both only read, so they take no lock and write no log, and may run beside a backup. `list`
reads only the files everyone may read (config.toml, state.json, the cron files), so it needs
no root; `status` also asks the repository for its size, with the profile's secrets.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, tzinfo

from resticbackups3 import (
    config,
    creds,
    cron,
    job,
    maintenance,
    paths,
    profile,
    restic,
    snapshots,
    state,
    ui,
)
from resticbackups3.errors import EXIT_OK, Rbs3Error
from resticbackups3.report import Rows, count, human_bytes, section
from resticbackups3.state import State
from resticbackups3.utils import columns

LABELS = {
    state.BACKUP: "Backup",
    state.PRUNE: "Prune",
    state.CHECK: "Check",
    state.RESTORE_TEST: "Restore test",
}


def record_text(st: State, kind: str, tz: tzinfo) -> str:
    """`2026-11-29 04:00 OK`, or `never`."""
    r = st.last(kind)
    return f"{r.at.astimezone(tz):%Y-%m-%d %H:%M} {r.status}" if r else "never"


def state_rows(st: State, cfg: config.Config | None, tz: tzinfo) -> Rows:
    rows = [(LABELS[k], record_text(st, k, tz)) for k in state.KINDS]
    if cfg is not None:
        now = datetime.now(tz)
        why = maintenance.prune_blockers(cfg.maintenance, st.last_at(state.PRUNE), now)
        rows.append(("Next prune", "due at the next backup" if not why else "; ".join(why)))
    return rows


def repository_rows(name: str, values: Mapping[str, str], tz: tzinfo) -> Rows:
    """Size, snapshot count and the latest snapshot; a row says why when restic could not tell.

    `--no-lock`: status must neither wait for nor get in the way of a running prune.
    """
    try:  # restic missing, or the repository too slow: the rest of status still shows
        r = restic.run(
            ["stats", "--json", "--mode", "raw-data", "--no-lock"],
            values,
            timeout=restic.REPO_TIMEOUT,
        )
    except Rbs3Error as e:
        return [("Size", f"could not ask the repository: {e}")]
    doc = restic.json_or_none(r) if r.returncode == 0 else None
    size = human_bytes(doc.get("total_size", 0)) if isinstance(doc, dict) else None
    repo = values["RESTIC_REPOSITORY"]
    rows: Rows = [("Size", size or (restic.open_problem(r, repo) or r.tail(1) or "unknown"))]
    try:
        snaps = snapshots.fetch(name, values)
    except Rbs3Error as e:
        return [*rows, ("Snapshots", f"could not list them: {e}")]
    rows.append((f"Snapshots ({profile.snapshot_tag(name)})", count(len(snaps))))
    if snaps:
        rows.append(("Latest", snaps[-1].describe(tz)))
    return rows


def problem_rows(problem: str) -> Rows:
    return [("Problem", problem)] if problem else []


def status(name: str) -> int:
    p = profile.require(name)
    values = profile.load_env(name)
    cfg, cfg_problem = job.config_or_problem(p)
    st, st_problem = job.state_or_problem(p)
    tz = job.zone_of(cfg)
    blocks = [
        section(f"Profile {name}", creds.summary_rows(values)),
        section("Settings", config.summary_rows(cfg) if cfg else problem_rows(cfg_problem)),
        section("Last runs", state_rows(st, cfg, tz) + problem_rows(st_problem)),
        section("Cron (system time)", cron.rows(name, datetime.now())),
        section("Repository", repository_rows(name, values, tz)),
    ]
    ui.info("\n\n".join("\n".join(b) for b in blocks))
    return EXIT_OK


def list_profiles() -> int:
    """`rbs3 list`: every profile, its sources, its last backup and its cron jobs."""
    names = profile.names()
    if not names:
        ui.info("No profiles yet. Create one with `rbs3 init <profile>`.")
        return EXIT_OK
    cells = [["Profile", "Sources", "Last backup", "Cron"]]
    for name in names:
        p = paths.profile_paths(name)
        cfg, _ = job.config_or_problem(p)
        st, _ = job.state_or_problem(p)
        tz = job.zone_of(cfg)
        jobs = cron.read(name)
        cells.append(
            [
                name,
                ", ".join(cfg.backup.sources) if cfg else "(config.toml unreadable)",
                record_text(st, state.BACKUP, tz),
                "; ".join(f"{k} {e.schedule}" for k, e in jobs.items()) or "-",
            ]
        )
    for line in columns(cells):
        ui.info(line)
    return EXIT_OK
