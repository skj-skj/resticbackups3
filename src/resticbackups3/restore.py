"""`rbs3 restore <profile>` and `rbs3 restore <profile> --test`.

A restore never overwrites: each source of the snapshot comes back at its own path when that is
missing or an empty directory, and otherwise next to it with a `-xxxx` suffix (targets.py). It
asks before every step, checks the free space first, and restores each source on its own with
restic's `<snapshot>:<path>` syntax, so `/srv/a` comes back at `/srv/a`, not `/srv/a/srv/a`.

`--test` restores `[restore] test_include` (or the whole snapshot) of the latest snapshot into a
scratch directory with `--verify`, checks the restored copy, and deletes it again.

restic 0.16 has no `<snapshot>:<file>` restore, so a source that is a file is restored from its
parent dir with an `--include`, into a scratch dir beside it, then renamed into place.
"""

from __future__ import annotations

import glob
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from resticbackups3 import freshness, job, paths, report, restic, snapshots, state, targets, ui
from resticbackups3.config import Config
from resticbackups3.errors import Cancelled, Rbs3Error
from resticbackups3.report import count, human_bytes
from resticbackups3.runner import Run
from resticbackups3.snapshots import Snapshot
from resticbackups3.state import State
from resticbackups3.targets import Where
from resticbackups3.ui import Prompter
from resticbackups3.utils import bullet_list, join_under

KIND = "restore"
TEST_KIND = "restore-test"
STAGING_PREFIX = ".rbs3-restore-"
TEST_PREFIX = "restore-test-"
SUFFIX_HINT = (
    "Compare each suffixed copy with the original, then `mv` or `rm` it yourself; "
    "rbs3 never deletes data."
)


# --- restic --------------------------------------------------------------------------------------


def restore_args(
    snapshot_id: str, target: Path, *, subpath: str | None = None, includes: Sequence[str] = ()
) -> list[str]:
    ref = f"{snapshot_id}:{subpath}" if subpath else snapshot_id
    args = ["restore", ref, "--target", str(target), "--verify", "--json"]
    args += ["--retry-lock", restic.RETRY_LOCK]
    for pattern in includes:
        args += ["--include", pattern]
    return args


def progress_text(msg: Mapping[str, Any]) -> str:
    """`Restoring… 42% · 1,203/2,841 files · 3.1 GiB/7.4 GiB`; only `Restoring…` on 0.16."""
    return report.progress_text("Restoring", msg, "files_restored", "bytes_restored")


def restored_text(summary: Mapping[str, Any]) -> str:
    """`1,203 files and dirs, 3.1 GiB` from restic's restore summary (its `total_files`
    counts the dirs too, on 0.16 and later alike)."""
    files, size = summary.get("total_files", 0), summary.get("bytes_restored", 0)
    return f"{count(files)} files and dirs, {human_bytes(size)}"


def run_restore(run: Run, args: list[str]) -> dict[str, Any]:
    """`restic restore`, with the live line; its summary, or an Rbs3Error saying why it failed."""
    r, got = run.call_with_progress(args, progress_text, elapsed=True)
    if r.returncode != 0:
        detail = restic.failure_reason(r) or "; ".join(got.error_lines[-3:]) or "no reason given"
        raise Rbs3Error(f"restic restore failed (exit {r.returncode}): {detail}")
    return got.summary or {}


# --- choosing the snapshot -----------------------------------------------------------------------


@dataclass(frozen=True)
class Options:
    snapshot: str | None = None  # an ID (prefix) or `latest`; None = ask, latest by default
    target: Path | None = None  # restore under DIR/<original path> instead of in place
    yes: bool = False  # accept every default answer


def ask_snapshot(run: Run, prompter: Prompter, snaps: list[Snapshot]) -> Snapshot:
    """Show the newest snapshots, numbered, and ask in one question: y for the latest, n for
    none (Cancelled), or a number or the start of an ID for another one."""
    name, tz = run.report.profile, run.report.tz
    ui.info(f"Snapshots of {name}, newest first:")
    for line in snapshots.table(snaps[-snapshots.SHOWN :], tz, numbered=True):
        ui.info("  " + line)
    if len(snaps) > snapshots.SHOWN:
        older = len(snaps) - snapshots.SHOWN
        ui.info(f"  … and {older} older (`rbs3 snapshots {name}` lists them; an ID works here)")
    latest = snaps[-1]
    question = f"Restore latest ({latest.describe(tz)})? y, n, or a # or ID from the list"
    while True:
        answer = prompter.ask(question, "y").strip().lower()
        if answer in ("y", "yes"):
            return latest
        if answer in ("n", "no"):
            raise Cancelled
        try:
            return snapshots.pick(snaps, answer, snapshots.SHOWN)
        except Rbs3Error as e:
            ui.warn(str(e))


def choose_snapshot(run: Run, prompter: Prompter, opts: Options) -> Snapshot:
    snaps = snapshots.list_for(run)
    if opts.snapshot is not None:
        return snapshots.find(snaps, opts.snapshot)
    if opts.yes or not prompter.interactive:
        return snaps[-1]
    return ask_snapshot(run, prompter, snaps)


# --- planning: where each source goes ------------------------------------------------------------


@dataclass(frozen=True)
class Item:
    """One source of the snapshot, and where it is restored to."""

    source: str
    node: dict[str, Any]  # its `restic ls` node: type, mode, owner, mtime
    size: int  # bytes of the files in it
    base: Path  # its own path, or its path under --target
    where: Where  # what is at `base` now
    dest: Path  # `base`, or a free suffixed name beside it

    @property
    def is_file(self) -> bool:
        return is_file_node(self.node)


def is_file_node(node: dict[str, Any]) -> bool:
    """A file or a symlink: anything that is restored through its parent dir."""
    return node.get("type") != "dir"


def base_path(source: str, target: Path | None) -> Path:
    """Where `source` belongs: itself, or `<target>/<source>` with --target."""
    if target is None:
        if source == "/":
            raise Rbs3Error(
                "the snapshot holds all of /, which cannot be restored in place; give --target DIR"
            )
        return Path(source)
    return target / source.lstrip("/")


def question(item: Item) -> str:
    """The plan's question for one source, by what is at its path now."""
    if item.where is Where.MISSING:
        return f"{item.base} does not exist. Create it (and parent dirs) and restore here?"
    if item.where is Where.EMPTY:
        return f"{item.base} exists and is empty. Restore here?"
    what = "already exists" if item.is_file else "already exists and is not empty"
    return f"{item.base} {what}. Restore will create {item.dest} and restore there. Continue?"


def plan_items(run: Run, snap: Snapshot, opts: Options) -> list[Item]:
    """One Item per source of the snapshot, with its size and planned destination."""
    scan = snapshots.scan(run, snap.id, snap.paths)
    items = []
    for source in snap.paths:
        node = scan.roots.get(source)
        if node is None:
            run.warn(f"{source} is listed in snapshot {snap.short} but holds nothing; skipped")
            continue
        base = base_path(source, opts.target)
        where, dest = targets.plan(base, is_file=is_file_node(node))
        items.append(Item(source, node, scan.sizes.get(source, 0), base, where, dest))
    return items


def confirm_items(run: Run, items: list[Item], prompter: Prompter, opts: Options) -> list[Item]:
    """The items the user says yes to; a no skips that source only."""
    chosen = []
    for item in items:
        if ui.decide(prompter, question(item), default=True, yes=opts.yes):
            chosen.append(item)
        else:
            run.step(f"Skipped {item.source}")
            run.report.this_run.append(("Skipped", item.source))
    return chosen


def require_space(needs: Sequence[tuple[Path, int]]) -> None:
    if problems := targets.space_problems(needs):
        raise Rbs3Error(bullet_list("the restore would not fit", problems))


def show_plan(run: Run, snap: Snapshot, items: list[Item]) -> None:
    run.step(f"\nRestore snapshot {snap.describe(run.report.tz)}:")
    for item in items:
        run.step(f"  {item.source} -> {item.dest}  ({human_bytes(item.size)})")
    run.step(f"Total: {human_bytes(sum(i.size for i in items))}")


# --- restoring -----------------------------------------------------------------------------------


def restore_dir(run: Run, snap: Snapshot, item: Item, dest: Path) -> dict[str, Any]:
    summary = run_restore(run, restore_args(snap.id, dest, subpath=item.source))
    try:
        targets.copy_metadata(dest, item.node)  # restic restores what is in the dir, not the dir
    except OSError as e:  # the data is there; only the dir's own mode, owner or time is off
        run.warn(f"{dest}: could not set the snapshot's mode, owner and time: {e.strerror or e}")
    return summary


def restore_file(run: Run, snap: Snapshot, item: Item, dest: Path) -> dict[str, Any]:
    """Restore a file source through its parent dir into a scratch dir, then rename it onto
    `dest` (the empty placeholder `claim` made)."""
    src = PurePosixPath(item.source)
    include = "/" + restic.escape_pattern(src.name)
    with targets.scratch_dir(dest.parent, STAGING_PREFIX) as staging:
        args = restore_args(snap.id, staging, subpath=str(src.parent), includes=[include])
        summary = run_restore(run, args)
        restored = staging / src.name
        if not os.path.lexists(restored):
            raise Rbs3Error(f"restic restored nothing for {item.source}")
        os.replace(restored, dest)
    return summary


def restore_item(run: Run, snap: Snapshot, item: Item) -> Path | None:
    """Restore one source; the path it went to, or None when it failed. Rows and failures go
    into the report, so one failed source does not stop the others. A failure removes what
    `claim` made for it while that is still empty."""
    claimed: targets.Claim | None = None
    try:
        claimed = targets.claim(item.base, item.dest, is_file=item.is_file)
        run.step(f"Restoring {item.source} -> {claimed.path}…")
        restore_one = restore_file if item.is_file else restore_dir
        summary = restore_one(run, snap, item, claimed.path)
    except (Rbs3Error, OSError) as e:
        if claimed is not None:
            targets.release(claimed)
        why = f"{e.strerror}: {e.filename}" if isinstance(e, OSError) and e.strerror else str(e)
        run.fail(f"{item.source}: {why}")
        dest = claimed.path if claimed else item.dest
        run.report.this_run.append(("FAILED", f"{item.source} -> {dest}"))
        return None
    dest = claimed.path
    run.report.this_run.append(("Restored", f"{item.source} -> {dest} ({restored_text(summary)})"))
    return dest


def restore_steps(run: Run, snap: Snapshot, items: list[Item]) -> None:
    dests = [restore_item(run, snap, item) for item in items]
    if any(d not in (None, item.base) for d, item in zip(dests, items, strict=True)):
        run.step(SUFFIX_HINT)
        run.report.this_run.append(("Next", SUFFIX_HINT))


def steps(run: Run, prompter: Prompter, opts: Options) -> None:
    job.preflight(run)
    snap = choose_snapshot(run, prompter, opts)
    run.report.this_run.append(("Snapshot", snap.describe(run.report.tz)))
    items = confirm_items(run, plan_items(run, snap, opts), prompter, opts)
    if not items:
        run.step("Nothing to restore.")
        return
    require_space([(i.dest, i.size) for i in items])
    show_plan(run, snap, items)
    if not ui.decide(prompter, "Start restore?", default=True, yes=opts.yes):
        raise Cancelled
    restore_steps(run, snap, items)


def restore(name: str, opts: Options, prompter: Prompter, *, mail: bool = False) -> int:
    """Restore a snapshot of profile `name`; the exit code (0 OK, 1 a source failed)."""

    def run_steps(run: Run, _cfg: Config, _st: State) -> None:
        steps(run, prompter, opts)

    return job.execute(name, job.Job(KIND, run_steps), mail=mail)


# --- restore --test ------------------------------------------------------------------------------


def include_patterns(
    sources: Sequence[str], test_include: Sequence[str], fresh_glob: str | None = None
) -> list[str]:
    """restic `--include` patterns: each test path under each source (the source part escaped,
    so `/srv/a[1]` is not a glob), and the freshness check's glob, so the check finds its file
    even outside test_include (a dump that is a source of its own). An empty test_include
    restores the whole snapshot, so it gives no patterns at all."""
    if not test_include:
        return []
    patterns = [join_under(restic.escape_pattern(s), p) for s in sources for p in test_include]
    return patterns + ([fresh_glob] if fresh_glob else [])


def literal_root(base: str, pattern: str) -> str:
    """The path every match of `pattern` under the literal path `base` is in: `base` plus the
    components of `pattern` before the first with a glob character (`/srv/a`, `*/x.gz` ->
    `/srv/a`; `/srv/a`, `backups` -> `/srv/a/backups`)."""
    root = PurePosixPath(base)
    for part in PurePosixPath(pattern).parts:
        if glob.has_magic(part):
            break
        root /= part
    return str(root)


def size_roots(
    sources: Sequence[str], test_include: Sequence[str], fresh_glob: str | None = None
) -> list[str]:
    """The paths to size with `restic ls`, one per `include_patterns` pattern. `ls` takes no
    patterns, so a pattern is sized by its `literal_root`: more than is restored, never less."""
    if not test_include:
        return list(sources)
    roots = [literal_root(s, p) for s in sources for p in test_include]
    roots += [literal_root("/", fresh_glob)] if fresh_glob else []
    return list(dict.fromkeys(roots))


def missing_includes(root: Path, sources: Sequence[str], test_include: Sequence[str]) -> list[str]:
    """The test paths that matched nothing under any source in the restored copy at `root`."""

    def found(pattern: str) -> bool:
        return any(
            glob.glob(join_under(glob.escape(str(root) + s), pattern), recursive=True)
            for s in sources
        )

    return [p for p in test_include if not found(p)]


def check_age(run: Run, snap: Snapshot, max_age_h: float) -> None:
    age_h = (run.report.started - snap.time).total_seconds() / 3600
    if max_age_h and age_h > max_age_h:
        run.warn(
            f"the latest snapshot, {snap.short}, is {freshness.age_text(age_h)} old (more than "
            f"{max_age_h:g} h, restore.max_age_h); are the backups running?"
        )


def check_restored(run: Run, root: Path, snap: Snapshot, cfg: Config) -> None:
    for p in missing_includes(root, snap.paths, cfg.restore.test_include):
        run.fail(f"restore.test_include {p!r} matched nothing in snapshot {snap.short}")
    if cfg.freshness_check is not None:
        if problem := freshness.check_restored(cfg.freshness_check, root):
            run.fail(problem)
        else:
            run.step(f"Freshness check passed on the restored copy: {cfg.freshness_check.glob}")


def restore_test_steps(run: Run, cfg: Config) -> None:
    job.preflight(run)
    snap = snapshots.list_for(run)[-1]
    run.report.this_run.append(("Snapshot", snap.describe(run.report.tz)))
    check_age(run, snap, cfg.restore.max_age_h)
    include = cfg.restore.test_include
    fresh_glob = cfg.freshness_check.glob if cfg.freshness_check else None
    size = snapshots.scan(run, snap.id, size_roots(snap.paths, include, fresh_glob)).size
    scratch_parent = paths.profile_paths(run.report.profile).state
    require_space([(scratch_parent, size)])
    with targets.scratch_dir(scratch_parent, TEST_PREFIX) as root:
        what = ", ".join(include) if include else "the whole snapshot"
        run.step(f"Restoring {what} of {snap.short} into {root}…")
        patterns = include_patterns(snap.paths, include, fresh_glob)
        summary = run_restore(run, restore_args(snap.id, root, includes=patterns))
        run.report.this_run.append(("Restored", f"{restored_text(summary)}, verified"))
        check_restored(run, root, snap, cfg)
    run.step(f"Removed {root}")
    passed = run.report.status is not report.Status.FAILED
    run.report.this_run.append(("Result", "PASSED" if passed else "FAILED"))


def restore_test(name: str, *, mail: bool = False) -> int:
    """`restore --test` of profile `name`; the exit code (0 PASSED, 3 a warning, 1 FAILED)."""

    def run_steps(run: Run, cfg: Config, _st: State) -> None:
        restore_test_steps(run, cfg)

    return job.execute(name, job.Job(TEST_KIND, run_steps, record=state.RESTORE_TEST), mail=mail)
