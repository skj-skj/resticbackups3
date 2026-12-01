# resticbackups3 (`rbs3`)

Back up a Linux server to S3-compatible storage (Cloudflare R2 first) with
[restic](https://restic.net/). Set it up once, then let cron run it:

```
rbs3 init <profile>
rbs3 backup <profile> --mail
rbs3 cronjob <profile> "0 4 * * *" --mail --silent
```

**Status:** early development, but every command of the first version is in.

## Table of contents

- [Install](#install)
- [Update](#update)
- [Create a profile](#create-a-profile)
- [Back up](#back-up)
- [Email reports](#email-reports)
- [Restore](#restore)
- [Run it from cron](#run-it-from-cron)
- [Manage profiles](#manage-profiles)
- [Adopt existing snapshots](#adopt-existing-snapshots)
- [Example: Immich](#example-immich)
- [Development](#development)
- [License](#license)

## Install

You need Linux, Python 3.12+, restic 0.16+, and cron if you want scheduled runs.

With pipx:

```
pipx install resticbackups3
```

With uv:

```
uv tool install resticbackups3
```

With pip (inside a venv):

```
pip install resticbackups3
```

Run `rbs3` as your normal user. It asks for sudo when it needs it.

## Update

With pipx:

```
pipx upgrade resticbackups3
```

With uv:

```
uv tool upgrade resticbackups3
```

With pip:

```
pip install --upgrade resticbackups3
```

## Create a profile

A profile is one backup job: its credentials, its settings and its repository.

```
rbs3 init <profile> --env-file creds.env --config settings.toml
```

Credentials can come from an env file (`--env-file`), your shell's environment (`--env-var`),
flags (`--restic-password=…`) or prompts. Anything missing is asked for. Prefer the env file or
the prompts, since flags end up in your shell history.

An example env file (drop the `SMTP_*` and `MAIL_*` lines if you don't want email):

```
RESTIC_REPOSITORY=s3:https://<account>.r2.cloudflarestorage.com/<bucket>/<prefix>
AWS_ACCESS_KEY_ID=...
AWS_SECRET_ACCESS_KEY=...
RESTIC_PASSWORD=...
AWS_DEFAULT_REGION=auto
SMTP_SERVER=smtp.example.com
SMTP_PORT=587
SMTP_SECURITY=starttls
SMTP_USER=backups@example.com
SMTP_PASSWORD=...
MAIL_TO=me@example.com,other@example.com
MAIL_FROM=backups@example.com
```

| Key | Needed? |
|---|---|
| `RESTIC_REPOSITORY`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `RESTIC_PASSWORD` | yes |
| `AWS_DEFAULT_REGION` | no (default `auto`) |
| `SMTP_SERVER` | no; leave empty for no email |
| `SMTP_USER`, `SMTP_PASSWORD`, `MAIL_TO` | only with `SMTP_SERVER` |
| `SMTP_PORT`, `SMTP_SECURITY` (`starttls`/`ssl`) | no (default 587 / `starttls`) |
| `MAIL_FROM` | no (default `SMTP_USER`) |

Unknown keys are ignored, and `init` tells you which ones.

Before saving, `init` checks:

- restic is installed and new enough (if not, it shows the install command for your distro);
- the S3 keys can list, write and delete in the bucket;
- the password opens the repository, or offers to create one if there is none (`--yes` skips the
  question);
- the SMTP login works, and it can send a test email.

Each check prints ✔ or ✖ with a reason. If one fails, nothing is saved unless you choose
"save anyway".

Without `--config`, `init` asks for the settings one by one. The profile is saved in
`/etc/resticbackups3/<profile>/` (`.env` readable by root only, plus `config.toml`).

> **Keep `RESTIC_PASSWORD` in a password manager.** Without it, no backup can be restored.

## Back up

```
rbs3 backup <profile> [--mail] [--silent] [--dry-run]
```

- All sources go into one snapshot, tagged `rbs3` and `profile:<profile>`.
- A relative `exclude` pattern applies inside each source (`thumbs` skips `<source>/thumbs`); an
  absolute one is used as is.
- `[freshness_check]` warns if a file you expect (say, a database dump) is missing or too old.
- `--silent` prints only errors. `--dry-run` shows what would be uploaded and does nothing else.

After each backup, rbs3 looks after the repository:

- **forget** runs every time, using the `[retention]` settings on this profile's snapshots only.
- **prune** runs once a week by default (`maintenance.prune_weekday`, `prune_interval_days`). A
  failed prune is retried on the next run.
- **check** (`restic check --read-data-subset`) runs after each prune.

Other details:

- Only one run per profile at a time; a second one exits right away.
- If another restic run holds the repository lock, rbs3 waits up to 2 minutes. Prune and check
  are stopped after 12 hours so a stuck run can't block everything.
- Logs go to `/var/log/resticbackups3/<profile>/backup/`, with secrets hidden. Old logs are
  removed after `report.log_keep_days`.
- The last backup, prune and check are recorded in `/var/lib/resticbackups3/<profile>/state.json`.

| Exit code | Meaning |
|---|---|
| `0` | OK |
| `3` | warning: snapshot made, but some files couldn't be read |
| `1` | failed |
| `75` | another run of this profile is still going |
| `130` | cancelled |

## Email reports

Add `--mail` to email the report to `MAIL_TO`. Set `report.mail_on` to choose when:
`always` (default), `warning` (warnings and failures) or `failure`.

- Subject: `[OK] rbs3 <profile> backup · 2026-11-29 · 4m 12s · <host>` (or `WARNING` / `FAILED`).
- The email has a colored status banner, the errors and warnings, run details and repository
  stats. On a problem it also includes the last 40 log lines. It looks right in Gmail and Outlook,
  on a phone too.
- Sending is retried 3 times. If it still fails, the error goes to the log and the exit code
  stays the backup's.

## Restore

```
rbs3 snapshots <profile>
rbs3 restore <profile> [--snapshot ID|latest] [--target DIR] [--yes] [--mail] [--silent]
rbs3 restore <profile> --test [--mail] [--silent]
```

`rbs3 snapshots` lists the profile's snapshots, newest first. The first few characters of an ID
are enough for `--snapshot`.

**A restore never overwrites anything.** It finds snapshots by profile tag, not hostname, so it
works on a new machine too. Without `--snapshot` it shows the 10 newest and asks:

```
  #  ID        Date              Host
  1  e40a6c18  2026-11-30 04:00  myvps
  2  9f3e2b71  2026-11-29 04:00  myvps
Restore latest (e40a6c18, 2026-11-30 04:00, myvps)? y, n, or a # or ID from the list (y):
```

Then, for each backed-up path:

| What's there now | What rbs3 does (after asking) |
|---|---|
| nothing | creates it and restores into it |
| an empty dir | restores into it |
| anything else | restores next to it, as `<path>-uiop` (4 random letters) |

- Answer "no" to skip a path. `--target DIR` restores everything under `DIR` instead.
- It checks there's enough free disk space, then shows the full plan and asks before starting.
- If a copy like `<path>-uiop` was made, compare it with the original and move or delete it
  yourself. rbs3 never deletes your data.
- `--yes` accepts all defaults, for scripts. Without a terminal and without `--yes`, it won't
  start.

### Test restores

`--test` restores a few files from the latest snapshot into a scratch dir, verifies them, then
deletes them. It restores the paths in `restore.test_include` plus files matched by
`[freshness_check]`. It:

- warns if the latest snapshot is older than `restore.max_age_h` hours (default 30), which
  catches a backup job that stopped running;
- fails if a test path matched nothing, or the newest dump is missing, empty or (for `.gz`)
  won't unpack;
- reports `PASSED` or `FAILED` and saves the result in `state.json`.

Restores use the same locking, logs (`/var/log/resticbackups3/<profile>/restore/`), `--mail`
and exit codes as backups.

## Run it from cron

```
rbs3 cronjob <profile> "<schedule>" [--mail] [--silent] [--restore-test]
rbs3 cronjob rm <profile> [--restore-test]
rbs3 cronjob list
```

For example:

```
rbs3 cronjob mycoolimmich "0 4 * * *" --mail --silent
```

This writes `/etc/cron.d/resticbackups3-mycoolimmich`, which runs the backup as root at 04:00.
Add `--restore-test` to schedule a test restore instead (pick a time when no backup runs). Run
`cronjob` again to change the time; `cronjob rm` removes the jobs.

- Schedules use the 5 standard cron fields, or `@hourly`, `@daily`, `@weekly`, `@monthly`,
  `@yearly`. rbs3 prints the next 3 run times so you can check it's right.
- Times are in the system's timezone.
- It warns if the schedule never hits the prune day, or if you left out `--mail`.
- If you reinstall rbs3 a different way (say, pipx to uv), `rbs3 doctor` will tell you; run
  `rbs3 cronjob` again to fix the job.

## Manage profiles

```
rbs3 list                                  # all profiles: sources, last backup, cron jobs
rbs3 status <profile>                      # settings, last runs, cron jobs, repository size
rbs3 doctor <profile>                      # rerun init's checks, plus local files
rbs3 update-profile <profile> [CRED SOURCE] [--yes]
rbs3 update-config <profile> [--config FILE] [--yes]
rbs3 delete-profile <profile> [--yes]
rbs3 adopt <profile> --tag OLD [--host OLD] [--yes]
```

- **update-profile** changes only the credentials you give (`--smtp-server ''` turns email off).
  With nothing given, it asks for each one; Enter keeps the current value. To change the
  repository password, run `restic key passwd` first.
- **update-config** replaces the settings from a file, or asks each question again.
- **doctor** checks everything without changing anything or sending email. Exits 0 if all is
  well, 1 otherwise.
- **status** and **list** are read-only, so they're safe to run during a backup.
- **delete-profile** removes the profile's settings, secrets, state, logs and cron jobs. The
  repository and its snapshots are kept.
- **adopt** takes over snapshots rbs3 didn't make. See
  [Adopt existing snapshots](#adopt-existing-snapshots).

## Adopt existing snapshots

Already backing up to this repository with plain restic or another tool? `adopt` lets an rbs3
profile take over those old snapshots, so you can restore from them and they age out under the
profile's retention.

```
rbs3 adopt <profile> --tag OLD [--host OLD] [--yes]
```

For example, to take over the snapshots tagged `nightly` from the host `oldserver`:

```
rbs3 adopt myprofile --tag nightly --host oldserver
```

1. It lists the snapshots that have the tag `OLD` (and the host `OLD`, if given), newest first.
2. It asks before changing anything (`--yes` skips the question).
3. It adds the tags `rbs3` and `profile:<profile>` to them. Nothing is deleted.

After that:

- `rbs3 snapshots` and `rbs3 restore` include them.
- **The next backup's forget applies the profile's `[retention]` to them**, and removes the ones
  it doesn't keep. Check your retention settings first if you want to keep old snapshots.
- Snapshots that already belong to another rbs3 profile are left alone, as are ones that
  already belong to this profile.

Create the profile with `rbs3 init` first, using the same repository and password. Like a
backup, `adopt` locks the profile and writes a log to `/var/log/resticbackups3/<profile>/adopt/`.
It exits `0` when done (including when there was nothing to adopt), `1` on failure, and `130`
if you answer no.

## Example: Immich

[`examples/immich.toml`](examples/immich.toml)
is a ready config for an [Immich](https://immich.app/) server run with docker compose. Set
`sources` to Immich's `UPLOAD_LOCATION`, then:

```
rbs3 init mycoolimmich --env-file creds.env --config immich.toml
rbs3 cronjob mycoolimmich "0 4 * * *" --mail --silent
```

(`mycoolimmich` is just the profile name.)

- It backs up all of `UPLOAD_LOCATION` except `thumbs/` and `encoded-video/`, which Immich can
  rebuild.
- rbs3 doesn't dump the database. Keep Immich's own daily dump on (Administration > Settings >
  Database Dump Settings) and back up after it runs. rbs3 warns if the newest dump is over 30
  hours old.
- `rbs3 restore mycoolimmich --test` checks that the newest dump unpacks. It's a good weekly job
  with `cronjob --restore-test`.
- Comments at the end of the file walk through a full restore onto a new machine.

## Development

```
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]" ruff mypy
git config core.hooksPath .githooks   # blocks commits containing strings from notes/deny-list.txt
ruff check . && ruff format --check . && mypy && pytest -n auto
```

`tests/test_integration.py` runs against a real restic and S3 endpoint when `RBS3_IT_ENDPOINT`,
`RBS3_IT_BUCKET`, `RBS3_IT_KEY` and `RBS3_IT_SECRET` are set. CI uses
[Versity Gateway](https://github.com/versity/versitygw) for this.

PR titles follow [Conventional Commits](https://www.conventionalcommits.org/); merging a `feat:`
or `fix:` publishes a release.

## License

MIT
