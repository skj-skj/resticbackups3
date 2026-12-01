"""The commands that create, change, check and delete a profile's own files:
`init`, `update-profile`, `update-config`, `doctor` and `delete-profile`.

init and update-profile share one path: gather the credentials (over the saved ones, for an
update), show them masked, run the checks, save. Nothing is written until the checks pass,
unless the user answers "save anyway".
"""

from __future__ import annotations

import argparse
import shutil

from resticbackups3 import config, creds, cron, job, lock, paths, profile, ui, validate
from resticbackups3.errors import EXIT_CANCELLED, EXIT_FAILED, EXIT_OK, Cancelled, Rbs3Error
from resticbackups3.report import Rows, section
from resticbackups3.ui import Prompter
from resticbackups3.utils import bullet_list

PASSWORD_CHANGED = (
    "RESTIC_PASSWORD changes only the password rbs3 opens the repository with, not the "
    "repository's own: to change that, run `restic key passwd` first (or `restic key add`)"
)


# --- shared steps --------------------------------------------------------------------------------


def show_rows(title: str, rows: Rows) -> None:
    ui.info("\n" + "\n".join(section(title, rows)))


def go_ahead(prompter: Prompter, question: str, *, yes: bool) -> bool:
    """True under --yes or without a terminal (the flags said it all), else the answer."""
    return yes or not prompter.interactive or prompter.confirm(question, True)


def cred_flags(args: argparse.Namespace) -> dict[str, str | None]:
    return {k: getattr(args, k) for k in creds.KEY_NAMES}


def creds_given(args: argparse.Namespace) -> bool:
    flags = cred_flags(args).values()
    return args.env_file is not None or args.env_var or any(v is not None for v in flags)


def gather_creds(
    args: argparse.Namespace, prompter: Prompter, current: dict[str, str] | None = None
) -> dict[str, str]:
    """The credentials from the command's sources (over `current`), checked and normalized."""
    gathered = creds.gather(
        flags=cred_flags(args),
        env_file=args.env_file,
        use_environment=args.env_var,
        prompter=prompter,
        current=current,
    )
    if gathered.secret_flags:
        ui.warn(
            "secrets given as flags (" + ", ".join(gathered.secret_flags) + ") end up in shell "
            "history, in `ps` and in sudo's log (/var/log/auth.log); prefer --env-file or the "
            "prompts"
        )
    if gathered.ignored:
        ui.info(
            "Ignored keys rbs3 does not use: " + ", ".join(gathered.ignored) + ". "
            "Email reports take " + ", ".join(k.name for k in creds.KEYS if k.smtp) + "."
        )
    if problems := creds.validate(gathered.values):
        raise Rbs3Error(bullet_list("credentials are not valid", problems))
    return creds.normalize(gathered.values)


def check_creds(values: dict[str, str], name: str, prompter: Prompter, *, yes: bool) -> None:
    """Run every check; raise when one failed and the user does not save anyway."""
    ui.info("\nChecking the profile:")
    if not validate.run_all(values, name, prompter, yes=yes) and not ui.decide(
        prompter, "Some checks failed. Save the profile anyway?", default=False, yes=yes
    ):
        raise Rbs3Error("checks failed, nothing saved; fix the problems above and try again")


def ask_config(
    args: argparse.Namespace, prompter: Prompter, current: config.Config | None = None
) -> config.Config:
    """The settings from --config FILE, or asked for (with `current`'s values as defaults)."""
    if args.config is not None:
        cfg = config.load_file(args.config)
    elif prompter.interactive:
        ui.info("Settings for this profile (Enter keeps the value shown):")
        cfg = config.build_interactive(prompter, current)
    else:
        raise Rbs3Error("no settings: give --config FILE (no terminal to ask on)")
    for w in config.warnings(cfg):
        ui.warn(w)
    return cfg


def nothing_saved() -> int:
    ui.info("Nothing saved.")
    return EXIT_CANCELLED


# --- init ----------------------------------------------------------------------------------------


def init(args: argparse.Namespace, prompter: Prompter) -> int:
    name: str = args.profile
    if profile.exists(name):
        raise Rbs3Error(
            f"profile {name!r} already exists; change it with `rbs3 update-profile {name}` "
            f"(secrets) or `rbs3 update-config {name}` (settings)"
        )
    values = gather_creds(args, prompter)
    cfg = ask_config(args, prompter)
    show_rows(f"Profile {name}", creds.summary_rows(values) + config.summary_rows(cfg))
    # Asked before the checks: they may create the repository, which a "no" here must not leave.
    if not go_ahead(prompter, "Check and save this profile?", yes=args.yes):
        return nothing_saved()
    check_creds(values, name, prompter, yes=args.yes)
    p = profile.save(name, profile.render_env(values, creds.KEY_NAMES), config.render(cfg, name))
    ui.ok(f"saved {p.env} (0600) and {p.config} (0644)")
    ui.info(
        "rbs3 now keeps its own copy of these settings and secrets, so you may delete the env "
        "and config files you gave it. Keep RESTIC_PASSWORD in a password manager as well: "
        "without it no backup can be restored."
    )
    return EXIT_OK


# --- update-profile ------------------------------------------------------------------------------


def update_profile(args: argparse.Namespace, prompter: Prompter) -> int:
    """Change the profile's secrets: only the keys given; the rest stay as saved."""
    name: str = args.profile
    profile.require(name)
    if not creds_given(args) and not prompter.interactive:
        raise Rbs3Error(
            "nothing to change: give --env-file FILE, --env-var or flags such as "
            "--aws-access-key-id (no terminal to ask on)"
        )
    current = profile.load_env(name)
    if not creds_given(args):
        ui.info("Credentials of this profile (Enter keeps the value shown):")
    values = gather_creds(args, prompter, current)
    creds.apply_defaults(current)  # a default filled in is no change of the user's
    changed = creds.changed_keys(current, values)
    if not changed:
        ui.info("Nothing changed.")
        return EXIT_OK
    if "RESTIC_PASSWORD" in changed:
        ui.warn(PASSWORD_CHANGED)
    show_rows(f"Profile {name}", creds.summary_rows(values, changed))
    if not go_ahead(prompter, "Check and save these credentials?", yes=args.yes):
        return nothing_saved()
    check_creds(values, name, prompter, yes=args.yes)
    p = profile.save_env(name, profile.render_env(values, creds.KEY_NAMES))
    ui.ok(f"saved {p.env} (0600): {', '.join(changed)} changed")
    return EXIT_OK


# --- update-config -------------------------------------------------------------------------------


def update_config(args: argparse.Namespace, prompter: Prompter) -> int:
    """Replace the profile's settings, from --config FILE or asked with the current ones as
    defaults. A config.toml that no longer loads can be replaced too."""
    name: str = args.profile
    p = profile.require(name)
    current, problem = job.config_or_problem(p)
    if problem:
        ui.warn(f"{problem}; the questions start from the defaults")
    cfg = ask_config(args, prompter, current)
    text = config.render(cfg, name)
    if p.config.exists() and paths.read_text(p.config, "config file") == text:
        ui.info("Nothing changed.")
        return EXIT_OK
    show_rows(f"Settings of {name}", config.summary_rows(cfg))
    if not go_ahead(prompter, "Save these settings?", yes=args.yes):
        return nothing_saved()
    profile.save_config(name, text)
    ui.ok(f"saved {p.config} (0644); the next run uses it")
    return EXIT_OK


# --- doctor --------------------------------------------------------------------------------------


def local_checks(p: paths.ProfilePaths, jobs: dict[str, cron.Entry]) -> list[validate.Outcome]:
    """The checks of the profile's own files: config, sources, state.json and its cron `jobs`."""
    out = []
    cfg, problem = job.config_or_problem(p)
    if cfg is None:
        out.append(validate.Outcome(False, "config.toml cannot be used", problem))
    else:
        out.append(validate.Outcome(True, f"{p.config} is valid"))
        out += [validate.Outcome(False, w) for w in config.warnings(cfg)]
    if problem := job.state_or_problem(p)[1]:
        out.append(validate.Outcome(False, "state.json cannot be read", problem))
    out += [validate.Outcome(False, why) for why in cron.broken(jobs)]
    if jobs:
        out.append(validate.Outcome(True, "cron job(s): " + ", ".join(jobs)))
    return out


def doctor(name: str, prompter: Prompter) -> int:
    """Run every init check again on the saved profile, then check its local files. Never
    changes or sends anything: a missing repository is reported, not created, and the SMTP
    login is checked without a test email."""
    p = profile.require(name)
    values = profile.load_env(name)
    ui.info(f"Checking profile {name}:")
    remote_ok = validate.run_all(values, name, prompter, yes=False, read_only=True)
    jobs = cron.read(name)
    local_ok = all([validate.show(o) for o in local_checks(p, jobs)])
    if not jobs:
        ui.skip(f"no cron job; add one with `{cron.hint(name)}`")
    return EXIT_OK if remote_ok and local_ok else EXIT_FAILED


# --- delete-profile ------------------------------------------------------------------------------


def delete_profile(name: str, prompter: Prompter, *, yes: bool) -> int:
    """Delete the profile's local files (settings, state, logs, cron file), never the
    repository. Holds the profile's lock, so no run of it is cut off halfway."""
    p = paths.profile_paths(name)
    doomed = [x for x in (p.etc, p.state, p.log, cron.cron_file(name)) if x.exists()]
    if not doomed:
        raise Rbs3Error(f"no profile {name!r}")
    try:  # only to name the repository: a damaged .env must not stop its own deletion
        repo = profile.load_env(name).get("RESTIC_REPOSITORY", "")
    except Rbs3Error:
        repo = ""
    ui.info(f"Profile {name}: these will be deleted:")
    for x in doomed:
        ui.info(f"  {x}")
    where = f"The repository {repo}" if repo else "The repository"
    ui.alert(
        f"{where} and its snapshots stay as they are. The profile's .env may hold your only "
        "copy of RESTIC_PASSWORD: without it those snapshots can never be restored."
    )
    # Not ui.decide: its --yes takes the default answer, and here that is no.
    if not (yes or (prompter.interactive and prompter.confirm(f"Delete profile {name}?", False))):
        raise Cancelled
    with lock.hold(p.lock, name):
        for x in doomed:
            if x.is_dir():
                shutil.rmtree(x)
            else:
                x.unlink()
    ui.ok(f"deleted profile {name}")
    return EXIT_OK
