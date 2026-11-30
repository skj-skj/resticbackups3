"""The `rbs3` / `resticbackups3` command line: argparse tree, sudo re-run, exit codes."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from resticbackups3 import (
    __version__,
    backup,
    config,
    creds,
    job,
    lock,
    profile,
    restore,
    snapshots,
    ui,
    validate,
)
from resticbackups3.errors import Rbs3Error
from resticbackups3.ui import Prompter, TerminalPrompter
from resticbackups3.utils import bullet_list

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_LOCKED = job.EXIT_LOCKED
EXIT_CANCELLED = 130

# Commands that read or write root's files, and so run as root.
NEEDS_ROOT = frozenset({"init", "backup", "restore", "snapshots"})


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
    return p


def check_restore_args(args: argparse.Namespace, prompter: Prompter) -> str | None:
    """Why these `restore` arguments cannot work, or None."""
    if args.test:
        if args.snapshot or args.target:
            return (
                "--test restores the latest snapshot into a scratch dir: no --snapshot or --target"
            )
        return None
    if not args.yes and (args.silent or not prompter.interactive):
        return (
            "restore asks before every step, and "
            + ("--silent hides the questions" if args.silent else "there is no terminal to ask on")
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


# --- init ----------------------------------------------------------------------------------------


def cmd_init(args: argparse.Namespace, prompter: Prompter) -> int:
    name: str = args.profile
    if profile.exists(name):
        raise Rbs3Error(
            f"profile {name!r} already exists; change it with `rbs3 update-profile {name}` "
            f"(secrets) or `rbs3 update-config {name}` (settings)"
        )

    flags = {k: getattr(args, k) for k in creds.KEY_NAMES}
    gathered = creds.gather(
        flags=flags, env_file=args.env_file, use_environment=args.env_var, prompter=prompter
    )
    if gathered.secret_flags:
        ui.warn(
            "secrets given as flags (" + ", ".join(gathered.secret_flags) + ") end up in shell "
            "history, in `ps` and in sudo's log (/var/log/auth.log); prefer --env-file or the "
            "prompts"
        )
    if gathered.ignored:
        ui.info("Ignored keys rbs3 does not use: " + ", ".join(gathered.ignored))
    problems = creds.validate(gathered.values)
    if problems:
        raise Rbs3Error(bullet_list("credentials are not valid", problems))
    values = creds.normalize(gathered.values)

    if args.config is not None:
        cfg = config.load_file(args.config)
    elif prompter.interactive:
        ui.info("Settings for this profile (Enter keeps the default):")
        cfg = config.build_interactive(prompter)
    else:
        raise Rbs3Error("no settings: give --config FILE (no terminal to ask on)")
    for w in config.warnings(cfg):
        ui.warn(w)

    # Asked before the checks: they may create the repository, which a "no" here must not leave.
    _print_summary(name, values, cfg)
    if (
        not args.yes
        and prompter.interactive
        and not prompter.confirm("Check and save this profile?", True)
    ):
        ui.info("Nothing saved.")
        return EXIT_CANCELLED

    ui.info("\nChecking the profile:")
    if not validate.run_all(values, name, prompter, yes=args.yes) and not ui.decide(
        prompter, "Some checks failed. Save the profile anyway?", default=False, yes=args.yes
    ):
        raise Rbs3Error("checks failed, nothing saved; fix the problems above and run init again")

    p = profile.save(
        name,
        profile.render_env(values, creds.KEY_NAMES),
        config.render(cfg, name),
    )
    ui.ok(f"saved {p.env} (0600) and {p.config} (0644)")
    ui.info(
        "rbs3 now keeps its own copy of these settings and secrets, so you may delete the env "
        "and config files you gave it. Keep RESTIC_PASSWORD in a password manager as well: "
        "without it no backup can be restored."
    )
    return EXIT_OK


def _print_summary(name: str, values: dict[str, str], cfg: config.Config) -> None:
    ui.info(f"\nProfile {name}:")
    for key in creds.KEY_NAMES:
        if key in values:
            ui.info(f"  {key} = {creds.mask(key, values[key])}")
    if "SMTP_SERVER" not in values:
        ui.info("  email reports: off")
    ui.info("  sources: " + ", ".join(cfg.backup.sources))
    if cfg.backup.exclude:
        ui.info("  exclude: " + ", ".join(cfg.backup.exclude))
    r = cfg.retention
    ui.info(
        f"  keep: {r.keep_daily} daily, {r.keep_weekly} weekly, {r.keep_monthly} monthly, "
        f"{r.keep_yearly} yearly"
    )


# --- main ----------------------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None, prompter: Prompter | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return EXIT_OK
    if hasattr(args, "profile") and (why := profile.check_name(args.profile)):
        parser.error(why)
    prompter = prompter or TerminalPrompter()
    if args.command == "restore" and (why := check_restore_args(args, prompter)):
        parser.error(why)
    ui.set_quiet(getattr(args, "silent", False))
    try:
        if args.command in NEEDS_ROOT:
            _elevate(argv, use_environment=getattr(args, "env_var", False))
        if args.command == "init":
            return cmd_init(args, prompter)
        if args.command == "backup":
            return backup.backup(args.profile, dry_run=args.dry_run, mail=args.mail)
        if args.command == "restore":
            return cmd_restore(args, prompter)
        if args.command == "snapshots":
            return snapshots.show(args.profile)
        raise AssertionError(args.command)
    except lock.Locked as e:
        ui.error(str(e))
        return EXIT_LOCKED
    except Rbs3Error as e:
        ui.error(str(e))
        return EXIT_FAILED
    except (KeyboardInterrupt, EOFError):  # Ctrl+C, or Ctrl+D at a prompt
        ui.error("cancelled")
        return EXIT_CANCELLED
