"""The `rbs3` / `resticbackups3` command line: argparse tree, sudo re-run, exit codes."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from resticbackups3 import (
    __version__,
    adopt,
    backup,
    creds,
    cron,
    lock,
    manage,
    profile,
    restore,
    snapshots,
    status,
    ui,
)
from resticbackups3.errors import EXIT_CANCELLED, EXIT_FAILED, EXIT_LOCKED, EXIT_OK, Rbs3Error
from resticbackups3.ui import Prompter, TerminalPrompter

# Commands that only read what everyone may read; every other one runs as root.
NO_ROOT = frozenset({"list"})
# Commands that ask before they change anything: without a terminal they need --yes.
ASKS = {
    "restore": "restore asks before every step",
    "delete-profile": "delete-profile asks before deleting anything",
    "adopt": "adopt asks before tagging any snapshot",
}


def _add_cred_source(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group(
        "credentials",
        "Give them in an env file, the environment, flags, or at the prompts (nothing given, on a "
        "terminal). These combine: flags > env file > environment, and what is still missing "
        "is asked for.",
    )
    g.add_argument("--env-file", "--envFile", dest="env_file", type=Path, metavar="FILE")
    g.add_argument(
        "--env-var",
        "--envVar",
        dest="env_var",
        action="store_true",
        help="read the keys from this shell's environment",
    )
    for key in creds.KEYS:
        g.add_argument(
            creds.flag_name(key.name),
            dest=key.name,
            metavar="VALUE",
            help="secret: lands in shell history, prefer --env-file or the prompt"
            if key.secret
            else None,
        )


def _add_report_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--mail",
        action="store_true",
        help="email the report (as report.mail_on allows); needs the profile's SMTP settings",
    )
    p.add_argument(
        "--silent", action="store_true", help="print nothing but errors (the log is still written)"
    )


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="rbs3",
        description="restic + S3-compatible storage: init once, then back up from cron.",
        allow_abbrev=False,
    )
    p.add_argument("--version", action="version", version=f"rbs3 {__version__}")
    sub = p.add_subparsers(dest="command", metavar="COMMAND")

    init = sub.add_parser(
        "init",
        help="create a profile: credentials, settings, checks",
        description="Create a profile: one restic repository, its sources and retention.",
        allow_abbrev=False,
    )
    init.add_argument("profile")
    init.add_argument("--config", type=Path, metavar="FILE", help="settings from this TOML file")
    init.add_argument(
        "--yes",
        action="store_true",
        help="accept every default answer: create a missing repository, save without asking",
    )
    _add_cred_source(init)

    bk = sub.add_parser(
        "backup",
        help="back up a profile's sources now",
        description="Back up the profile's sources into one snapshot. Exit codes: 0 OK, "
        "3 WARNING (snapshot made, some files unreadable), 1 FAILED, 75 another run of this "
        "profile is still going.",
        allow_abbrev=False,
    )
    bk.add_argument("profile")
    _add_report_flags(bk)
    bk.add_argument(
        "--dry-run", action="store_true", help="show what would be uploaded; change nothing"
    )

    rs = sub.add_parser(
        "restore",
        help="restore a snapshot, never overwriting anything",
        description="Restore each source of a snapshot at its own path when that is missing or "
        "an empty dir, otherwise beside it as <path>-xxxx. Asks before every step. With --test, "
        "restore [restore] test_include of the latest snapshot into a scratch dir, check it and "
        "delete it. Exit codes: 0 OK, 3 WARNING, 1 FAILED, 75 another run of this profile is "
        "still going, 130 cancelled.",
        allow_abbrev=False,
    )
    rs.add_argument("profile")
    rs.add_argument("--snapshot", metavar="ID", help="a snapshot ID (or its start), or latest")
    rs.add_argument(
        "--target", type=Path, metavar="DIR", help="restore under DIR/<original path> instead"
    )
    rs.add_argument(
        "--yes", action="store_true", help="accept every default answer (for scripted restores)"
    )
    rs.add_argument(
        "--test", action="store_true", help="a restore test: restore, check and delete again"
    )
    _add_report_flags(rs)

    sn = sub.add_parser(
        "snapshots",
        help="list a profile's snapshots, newest first",
        description="List the profile's snapshots (tag profile:<profile>), newest first, with "
        "the IDs that `rbs3 restore --snapshot` takes.",
        allow_abbrev=False,
    )
    sn.add_argument("profile")

    cj = sub.add_parser(
        "cronjob",
        help="run a profile's backup (or restore test) from cron",
        usage="rbs3 cronjob PROFILE SCHEDULE [--mail] [--silent] [--restore-test]\n"
        "       rbs3 cronjob rm PROFILE [--restore-test]\n"
        "       rbs3 cronjob list",
        description="Write /etc/cron.d/resticbackups3-<profile>, which runs `rbs3 backup` (or "
        "with --restore-test, `rbs3 restore --test`) on SCHEDULE, a 5-field cron expression "
        f"such as {cron.EXAMPLE} or @daily, in the system's timezone. Running it again replaces "
        "that job. `rm` removes the profile's jobs, `list` shows every profile's.",
        allow_abbrev=False,
    )
    cj.add_argument("target", metavar="PROFILE", help="a profile, or rm, or list")
    cj.add_argument("schedule", nargs="?", metavar="SCHEDULE")
    # Flags of the job, not of this command: their own dests, so --silent does not quiet it.
    cj.add_argument("--mail", dest="job_mail", action="store_true", help="the job mails reports")
    cj.add_argument(
        "--silent", dest="job_silent", action="store_true", help="the job prints nothing"
    )
    cj.add_argument(
        "--restore-test",
        action="store_true",
        help="the restore-test job instead of the backup job",
    )

    st = sub.add_parser(
        "status",
        help="a profile's settings, last runs, cron jobs and repository size",
        allow_abbrev=False,
    )
    st.add_argument("profile")

    sub.add_parser("list", help="list every profile", allow_abbrev=False)

    up = sub.add_parser(
        "update-profile",
        help="change a profile's credentials (secrets)",
        description="Change the keys given (in an env file, the environment or flags); the "
        "others stay as saved. With nothing given, every key is asked for, Enter keeping it. "
        "The result is checked as init checks it before it is saved.",
        allow_abbrev=False,
    )
    up.add_argument("profile")
    up.add_argument(
        "--yes", action="store_true", help="accept every default answer: save without asking"
    )
    _add_cred_source(up)

    uc = sub.add_parser(
        "update-config",
        help="change a profile's settings (config.toml)",
        description="Replace the profile's settings with --config FILE, or answer each question "
        "with the current value as the default.",
        allow_abbrev=False,
    )
    uc.add_argument("profile")
    uc.add_argument("--config", type=Path, metavar="FILE", help="settings from this TOML file")
    uc.add_argument("--yes", action="store_true", help="save without asking")

    dr = sub.add_parser(
        "doctor",
        help="run init's checks again, and check the profile's files and cron jobs",
        description="Check restic, S3 access, the repository and password, the SMTP login, the "
        "config, state.json and the cron jobs. Changes nothing and sends no email. Exit code 0 "
        "when all passed, else 1.",
        allow_abbrev=False,
    )
    dr.add_argument("profile")

    dp = sub.add_parser(
        "delete-profile",
        help="delete a profile's local files (never the repository)",
        description="Delete the profile's settings, secrets, state, logs and cron jobs. The "
        "repository and its snapshots are not touched.",
        allow_abbrev=False,
    )
    dp.add_argument("profile")
    dp.add_argument("--yes", action="store_true", help="delete without asking")

    ad = sub.add_parser(
        "adopt",
        help="take over snapshots made without rbs3",
        description="Tag the snapshots that have tag OLD (and host OLD) as this profile's, so "
        "its retention, restore and snapshots include them. Deletes nothing itself, but the "
        "next backup's forget applies the profile's retention to them.",
        allow_abbrev=False,
    )
    ad.add_argument("profile")
    ad.add_argument("--tag", required=True, metavar="OLD", help="the old snapshots' tag")
    ad.add_argument("--host", metavar="OLD", help="only the old snapshots of this host")
    ad.add_argument("--yes", action="store_true", help="tag without asking")
    return p


def resolve_cronjob(args: argparse.Namespace) -> str | None:
    """Sort `cronjob`'s positionals into args.action (set, rm, list) and args.profile; why
    they do not fit, or None."""
    target, schedule = args.target, args.schedule
    args.action = target if target in ("rm", "list") else "set"
    args.profile = None if target == "list" else (schedule if target == "rm" else target)
    if target == "list":
        if schedule or args.job_mail or args.job_silent or args.restore_test:
            return "cronjob list takes no other arguments"
    elif target == "rm":
        if schedule is None:
            return "cronjob rm needs a profile: rbs3 cronjob rm PROFILE"
        if args.job_mail or args.job_silent:
            return "cronjob rm takes no --mail or --silent"
    elif schedule is None:
        return f"cronjob needs a schedule: {cron.hint(target)}"
    return None


def needs_root(args: argparse.Namespace) -> bool:
    return args.command not in NO_ROOT and not (args.command == "cronjob" and args.action == "list")


def check_args(args: argparse.Namespace, prompter: Prompter) -> str | None:
    """Why these arguments cannot work, or None: --test's limits, and a command that asks
    with no one to answer."""
    if args.command == "cronjob":
        return resolve_cronjob(args)
    if args.command == "restore" and args.test:
        if args.snapshot or args.target:
            return (
                "--test restores the latest snapshot into a scratch dir: no --snapshot or --target"
            )
        return None
    silent = getattr(args, "silent", False)
    if args.command in ASKS and not args.yes and (silent or not prompter.interactive):
        return (
            ASKS[args.command]
            + ", and "
            + ("--silent hides the questions" if silent else "there is no terminal to ask on")
            + "; give --yes to accept every default answer"
        )
    return None


def cmd_restore(args: argparse.Namespace, prompter: Prompter) -> int:
    if args.test:
        return restore.restore_test(args.profile, mail=args.mail)
    target = args.target.absolute() if args.target is not None else None
    opts = restore.Options(snapshot=args.snapshot, target=target, yes=args.yes)
    return restore.restore(args.profile, opts, prompter, mail=args.mail)


# --- sudo ----------------------------------------------------------------------------------------


def sudo_argv(argv: Sequence[str], preserve: Sequence[str]) -> list[str]:
    cmd = ["sudo"]
    if preserve:
        cmd.append("--preserve-env=" + ",".join(preserve))
    return [*cmd, sys.executable, "-m", "resticbackups3", *argv]


def _elevate(argv: Sequence[str], use_environment: bool) -> None:
    """Run this same command again as root through sudo, then exit with its exit code.

    The absolute path of this Python is used, so an install in ~/.local works under sudo.
    sudo drops the environment, so with --env-var the known keys are passed on by name, and
    RBS3_ROOT always is: without it the root run would write to the real /etc.
    """
    if os.geteuid() == 0 or os.environ.get("RBS3_NO_SUDO") == "1":
        return
    if shutil.which("sudo") is None:
        raise Rbs3Error("this command needs root, and sudo is not installed; run it as root")
    keys = [k for k in creds.KEY_NAMES if k in os.environ] if use_environment else []
    preserve = [*keys, "RBS3_ROOT"] if os.environ.get("RBS3_ROOT") else keys
    if preserve:
        # A strict sudoers rule may refuse to keep the environment: find out first, so the
        # message can say what to do instead. This also asks for the password once.
        check = subprocess.run(
            ["sudo", "--preserve-env=" + ",".join(preserve), "true"],
            stderr=subprocess.PIPE,
            text=True,
        )
        if check.returncode != 0:
            if "preserve the environment" in check.stderr:
                cannot = []
                if keys:
                    cannot.append("--env-var cannot work; use --env-file FILE or the prompts")
                if "RBS3_ROOT" in preserve:
                    cannot.append(
                        "RBS3_ROOT cannot be passed on; run as root or set RBS3_NO_SUDO=1"
                    )
                raise Rbs3Error(
                    "sudo is not allowed to keep environment variables here, so "
                    + ", and ".join(cannot)
                )
            sys.stderr.write(check.stderr)
            raise SystemExit(EXIT_FAILED)
    cmd = sudo_argv(argv, preserve)
    sys.stdout.flush()
    sys.stderr.flush()
    os.execvp(cmd[0], cmd)


# --- main ----------------------------------------------------------------------------------------


def cmd_cronjob(args: argparse.Namespace) -> int:
    if args.action == "list":
        return cron.list_jobs()
    kind = cron.RESTORE_TEST if args.restore_test else cron.BACKUP
    if args.action == "rm":
        return cron.remove_job(args.profile, kind if args.restore_test else None)
    flags = [f for f, on in (("--mail", args.job_mail), ("--silent", args.job_silent)) if on]
    return cron.set_job(args.profile, args.schedule, kind=kind, flags=flags)


def dispatch(args: argparse.Namespace, prompter: Prompter) -> int:
    """Run the command `args` names; its exit code."""
    commands: dict[str, Callable[[], int]] = {
        "init": lambda: manage.init(args, prompter),
        "update-profile": lambda: manage.update_profile(args, prompter),
        "update-config": lambda: manage.update_config(args, prompter),
        "doctor": lambda: manage.doctor(args.profile, prompter),
        "delete-profile": lambda: manage.delete_profile(args.profile, prompter, yes=args.yes),
        "backup": lambda: backup.backup(args.profile, dry_run=args.dry_run, mail=args.mail),
        "restore": lambda: cmd_restore(args, prompter),
        "snapshots": lambda: snapshots.show(args.profile),
        "status": lambda: status.status(args.profile),
        "list": status.list_profiles,
        "cronjob": lambda: cmd_cronjob(args),
        "adopt": lambda: adopt.adopt(args.profile, args.tag, args.host, prompter, yes=args.yes),
    }
    return commands[args.command]()


def main(argv: Sequence[str] | None = None, prompter: Prompter | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return EXIT_OK
    prompter = prompter or TerminalPrompter()
    if why := check_args(args, prompter):
        parser.error(why)
    name = getattr(args, "profile", None)
    if name is not None and (why := profile.check_name(name)):
        parser.error(why)
    ui.set_quiet(getattr(args, "silent", False))
    try:
        if needs_root(args):
            _elevate(argv, use_environment=getattr(args, "env_var", False))
        return dispatch(args, prompter)
    except lock.Locked as e:
        ui.error(str(e))
        return EXIT_LOCKED
    except Rbs3Error as e:
        ui.error(str(e))
        return EXIT_FAILED
    except (KeyboardInterrupt, EOFError):  # Ctrl+C, or Ctrl+D at a prompt
        ui.error("cancelled")
        return EXIT_CANCELLED
