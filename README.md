# resticbackups3 (`rbs3`)

A command-line tool that turns [restic](https://restic.net/) and S3-compatible storage
(Cloudflare R2 first) into "init once, then back up from cron":

```
rbs3 init <profile>
rbs3 backup <profile> --mail
rbs3 cronjob <profile> "0 4 * * *" --mail --silent
```

**Status: early development.** Every command of the first version is in: `init`, `backup`
(with retention, prune, check and email reports), `restore` (with `--test`), `snapshots`,
`cronjob`, `status`, `list`, `update-profile`, `update-config`, `doctor`, `delete-profile` and
`adopt`.

## Create a profile

```
rbs3 init <profile> --env-file creds.env --config settings.toml
```

Credentials can come from an env file (`--env-file`), this shell's environment (`--env-var`),
flags (`--restic-password=…`) or prompts. They combine, with flags first, then the env file,
then the environment, and anything still missing is asked for. Prefer the env file or the prompts:
secrets given as flags end up in shell history.

| Key | Required |
|---|---|
| `RESTIC_REPOSITORY` | yes, `s3:https://<account>.r2.cloudflarestorage.com/<bucket>[/<prefix>]` |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `RESTIC_PASSWORD` | yes |
| `AWS_DEFAULT_REGION` | no, default `auto` |
| `SMTP_SERVER` | no; empty means no email reports |
| `SMTP_PORT`, `SMTP_SECURITY` (`starttls`/`ssl`) | defaults 587 / starttls |
| `SMTP_USER`, `SMTP_PASSWORD`, `MAIL_TO` | when `SMTP_SERVER` is set |
| `MAIL_FROM` | no, default `SMTP_USER` |

A complete env file, email included (leave out the `SMTP_*` and `MAIL_*` lines for no email):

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

Other keys in the file are ignored, and `init` names them.

Before saving, `init` checks everything it can and prints ✔ or ✖ with a reason for each:

- restic is installed and 0.16 or newer (if not, it prints the install command for your distro);
- the S3 keys can list, write and delete in the bucket (an R2 token with an IP allow-list is
  named as such, with this machine's public IP);
- the repository exists and the password opens it, or, if there is none yet, it offers to create
  one (`--yes` creates it without asking);
- the SMTP login works, if email is configured, and it can send a test email.

If a check fails, nothing is saved unless you answer "save anyway" at the prompt.

Without `--config`, the settings are asked for one by one. The profile is saved as
`/etc/resticbackups3/<profile>/.env` (root only, 0600) and `config.toml` (0644). After that you
may delete your own copies, but keep `RESTIC_PASSWORD` in a password manager: without it no
backup can be restored.

## Back up

```
rbs3 backup <profile> [--mail] [--silent] [--dry-run]
```

All sources go into one snapshot, tagged `rbs3` and `profile:<profile>`. Before it starts, rbs3
removes stale repository locks and opens the repository; afterwards it shows the repository
size, the latest snapshot's restore size and the profile's snapshot count. A relative `exclude`
pattern is rooted at each source (`thumbs` skips `<source>/thumbs`, `**/*.tmp` any `.tmp` file
in it); an absolute one is used as-is. If `[freshness_check]` is set, a stale or missing matching
file is reported as a warning.

After each backup rbs3 maintains the repository:

- `restic forget` with the `[retention]` keep-* values runs every time. It looks at the
  profile's snapshots only (`--tag profile:<profile>`) as one group, so a new hostname or a
  changed source list does not start a separate retention series.
- `restic prune` runs only on a prune day: today is `maintenance.prune_weekday` (`""` = any day)
  **and** at least `prune_interval_days` calendar days have passed since the last successful
  prune (`0` = no minimum). With the defaults (`sun`, 7) that is every Sunday; a missed Sunday
  waits for the next one.
- `restic check --read-data-subset <check_subset>` runs right after each prune.
- backup, forget, prune and check each wait up to 2 minutes for a lock held by another restic
  run (a backup or prune of another profile in the same repository, a manual `restic` command).
- prune and check are stopped after 12 hours, so a hung one cannot hold the profile's lock (and
  block every later run) for ever. restic is stopped as Ctrl+C would, so it removes its lock.
- A failed forget, prune or check makes the run FAILED. A failed prune is retried on the next
  run. A last prune dated after today (a wrong clock) is not counted, with a warning.
- The last backup, prune and check (time and result) are kept in
  `/var/lib/resticbackups3/<profile>/state.json`.

- `--silent` prints nothing but errors; `--dry-run` shows what would be uploaded, and runs no
  maintenance.
- Each run writes `/var/log/resticbackups3/<profile>/backup/<time>.txt`, with secrets replaced
  by `***`. Logs older than `report.log_keep_days` are removed.
- Only one run per profile at a time: a second one exits at once (and sends no mail: the run
  that is still going will).
- Exit codes: `0` OK, `3` warning (snapshot made, but some files could not be read), `1` failed,
  `75` another run of this profile is still going, `130` cancelled.

## Email reports

`--mail` sends the report to `MAIL_TO` with the profile's SMTP settings; a profile without
`SMTP_SERVER` refuses `--mail` before backing up. `report.mail_on` picks which runs are mailed:
`always` (the default), `warning` (warnings and failures) or `failure`.

- The subject reads `[OK] rbs3 <profile> backup · 2026-11-29 · 4m 12s · <host>`, with `WARNING`
  or `FAILED` in place of `OK`.
- The mail has a plain-text part (the console summary) and an HTML part: a green, amber or red
  status banner, then errors and warnings, this run, maintenance and the repository. On a
  warning or failure it adds the log's last 40 lines and the log file's path. Inline styles and
  tables only, so Gmail and Outlook show it as meant, on a phone too.
- A run that fails before it starts (a damaged `config.toml`, say) is still mailed, when the
  SMTP settings can be read.
- Sending is tried 3 times, 5 and 30 seconds apart; a permanent refusal (a wrong login, an
  unknown recipient: any 5xx answer) only once. A mail that cannot be sent is written to the log
  and stderr; the exit code stays the backup's.
- A `--dry-run` report says `(dry run)` after `backup` in the subject and the banner.

## Restore

```
rbs3 snapshots <profile>
rbs3 restore <profile> [--snapshot ID|latest] [--target DIR] [--yes] [--mail] [--silent]
rbs3 restore <profile> --test [--mail] [--silent]
```

`rbs3 snapshots` lists the profile's snapshots, newest first, with the IDs `--snapshot` takes
(the first few characters are enough). It only reads, so it runs beside a backup.

A restore never overwrites anything. It picks the profile's snapshots by their
`profile:<profile>` tag, not by hostname, so it works on a new machine too. Without
`--snapshot`, on a terminal it shows the 10 newest, numbered from 1 (the latest), and asks:

```
  #  ID        Date              Host
  1  e40a6c18  2026-11-30 04:00  myvps
  2  9f3e2b71  2026-11-29 04:00  myvps
Restore latest (e40a6c18, 2026-11-30 04:00, myvps)? y, n, or a # or ID from the list (y):
```

Enter (or `y`) takes the latest, `2` the one numbered 2, `9f3e` the one whose ID starts so
(older ones too). Then, for each source in the snapshot:

| What is at the source's path | rbs3 asks | and restores into |
|---|---|---|
| nothing (parent dirs may be missing too) | create it (and parent dirs) and restore here? | the path |
| an empty dir | restore here? | the path |
| anything else | restore will create `<path>-uiop` and restore there; continue? | `<path>-uiop` (4 random letters; `dump.sql` → `dump-uiop.sql`) |

- A "no" skips that source; the others still run. `--target DIR` restores everything under
  `DIR/<original path>` instead, with the same rules.
- Before writing, rbs3 checks that each destination's filesystem has the restore size plus 2%
  free, then shows every source → destination with its size and asks `Start restore?`.
- Each source is restored on its own (`restic restore <snapshot>:<path> --verify`), so
  `/srv/foo` comes back at `/srv/foo`. The restored dir gets the snapshot's mode, owner and
  time. A source that is a file is restored next to its destination and renamed into place.
- Progress shows as a live line; restic 0.16 reports none, so only the time taken shows.
- When a suffixed copy was made, compare it with the original and `mv`/`rm` it yourself: rbs3
  never deletes data.
- `--yes` accepts every default answer, for scripted restores. Without it, a restore with no
  terminal (or with `--silent`) refuses to start.

`--test` restores `restore.test_include` (paths relative to each source dir; empty means the
whole snapshot), plus the files `[freshness_check] glob` matches, of the latest snapshot into a
scratch dir under `/var/lib/resticbackups3/<profile>/`, with `--verify`, then:

- warns when the latest snapshot is older than `restore.max_age_h` hours (default 30, `0` = no
  check), so a backup job that stopped running shows up;
- fails when a `test_include` path matched nothing, or, with `[freshness_check]`, when the newest
  matching file was not restored, is empty, or (a `.gz`) does not unpack;
- deletes the scratch dir and reports `PASSED` or `FAILED`; the result goes into `state.json`
  as `last_restore_test`.

Restores lock the profile like backups do, write their log to
`/var/log/resticbackups3/<profile>/restore/` (`restore-test/` for tests), and mail with
`--mail`. Exit codes are those of `backup`; a "no" at a prompt exits `130`.

## Run it from cron

```
rbs3 cronjob <profile> "<schedule>" [--mail] [--silent] [--restore-test]
rbs3 cronjob rm <profile> [--restore-test]
rbs3 cronjob list
```

`rbs3 cronjob mycoolimmich "0 4 * * *" --mail --silent` writes
`/etc/cron.d/resticbackups3-mycoolimmich`, which runs
`rbs3 backup mycoolimmich --mail --silent` as root at 04:00. With `--restore-test` the same file
gets a second job that runs `rbs3 restore mycoolimmich --test` instead; give it a time when no
backup runs, or it finds the profile locked. Running `cronjob` again replaces that job;
`cronjob rm` removes both (or, with `--restore-test`, only the test).

- The schedule has the 5 cron fields (minute, hour, day of month, month, day of week), or is
  one of `@hourly`, `@daily`, `@weekly`, `@monthly`, `@yearly`. Fields take `*`, numbers,
  ranges (`1-5`), steps after `*` or a range (`*/15`, `0-30/10`) and lists (`1,15`); a month or weekday name (`sun`, `jan`)
  must stand alone in its field, as some crons take no ranges of names. rbs3 prints the next 3
  runs, so you can see the schedule does what you meant.
- Times are the system's timezone: Debian's and Ubuntu's cron ignore `CRON_TZ`, so rbs3 writes
  none.
- It warns when a backup schedule never runs on `maintenance.prune_weekday` (it would never
  prune), and when `--mail` is left out (then only the log knows of a failed run).
- The job runs the absolute path of the Python that runs rbs3, so it works wherever pipx, uv or
  pip put it. `rbs3 status` and `rbs3 doctor` say when that Python is gone (rbs3 was
  uninstalled, or moved from pipx to uv); running `rbs3 cronjob` again fixes it.

## Look after a profile

```
rbs3 list                                  # every profile: sources, last backup, cron jobs
rbs3 status <profile>                      # settings, last runs, cron jobs, repository size
rbs3 doctor <profile>                      # run init's checks again, plus the local files
rbs3 update-profile <profile> [CRED SOURCE] [--yes]
rbs3 update-config <profile> [--config FILE] [--yes]
rbs3 delete-profile <profile> [--yes]
rbs3 adopt <profile> --tag OLD [--host OLD] [--yes]
```

- `update-profile` changes only the keys you give, in an env file, the environment or flags, as
  with `init` (`--smtp-server ''` turns email off). With nothing given it asks for every key,
  showing secrets masked; Enter keeps a value. The result is checked as `init` checks it before
  it is saved. A new `RESTIC_PASSWORD` must be one the repository already accepts: change the
  repository's own password with `restic key passwd` first.
- `update-config` replaces the settings with `--config FILE`, or asks each question with the
  current value as its default. It also replaces a `config.toml` that no longer loads.
- `doctor` checks restic, S3 access, the repository and password, SMTP, `config.toml` (and that
  the sources exist), `state.json` and the cron jobs. It changes and sends nothing: a missing
  repository is reported, not created, and SMTP is checked by logging in, without a test
  email. Exit code 0 when everything passed, 1 otherwise.
- `status` and `list` only read, so they run beside a backup; `list` needs no sudo.
- `delete-profile` deletes the profile's settings, secrets, state, logs and cron jobs, after
  asking. The repository and its snapshots stay; save `RESTIC_PASSWORD` first if the profile
  holds your only copy.
- `adopt` takes over snapshots in the repository that rbs3 did not make. It lists the
  snapshots that have tag `OLD` (and host `OLD`), asks, and tags them `rbs3` and
  `profile:<profile>`; snapshots that already belong to another rbs3 profile are left alone.
  From then on `restore` and `snapshots` include them, and the next
  backup's `forget` applies the profile's retention to them, which removes those it does not
  keep. It is locked and logged like a backup (`/var/log/resticbackups3/<profile>/adopt/`).

## Example: Immich

rbs3 has no app presets; [`examples/immich.toml`](examples/immich.toml) is a ready config for
an [Immich](https://immich.app/) server run with docker compose. Set `sources` to Immich's
`UPLOAD_LOCATION` (and the paths under it to match), then:

```
rbs3 init mycoolimmich --env-file creds.env --config immich.toml
rbs3 cronjob mycoolimmich "0 4 * * *" --mail --silent
```

`mycoolimmich` is only the profile's name; any name works.

- It backs up the whole `UPLOAD_LOCATION` but `thumbs/` and `encoded-video/`, which Immich
  makes again from the originals.
- rbs3 runs no database dump. Keep Immich's own daily dump on (Administration > Settings >
  Database Dump Settings, 02:00 by default) and back up after it, so the database is saved
  before the files. `[freshness_check]` warns when the newest dump in `backups/` is more than
  30 hours old; don't back up Postgres's data dir itself.
- `rbs3 restore mycoolimmich --test` restores `backups/` and `profile/`, checks that the newest
  dump unpacks, and deletes them again: a cheap weekly job with `cronjob --restore-test`.
- The comments at the end of the file walk through a full restore onto a new machine: restore
  the files, recreate `thumbs/` and `encoded-video/` with their `.immich` marker files, start
  Immich and pick the dump under "Restore from backup", then regenerate thumbnails and videos.

## Install

Needs Linux, Python 3.12 or newer, restic 0.16 or newer, and cron for scheduled runs.

| Tool | Install | Update |
|---|---|---|
| pipx | `pipx install resticbackups3` | `pipx upgrade resticbackups3` |
| uv | `uv tool install resticbackups3` | `uv tool upgrade resticbackups3` |
| pip (in a venv) | `pip install resticbackups3` | `pip install --upgrade resticbackups3` |

Run `rbs3` as your normal user; it asks for sudo itself when it needs it.

## Development

```
python -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]" ruff mypy
git config core.hooksPath .githooks   # blocks commits containing strings from notes/deny-list.txt
ruff check . && ruff format --check . && mypy && pytest -n auto
```

`tests/test_integration.py` runs init, backup and restore against a real restic and S3 endpoint when
`RBS3_IT_ENDPOINT`, `RBS3_IT_BUCKET`, `RBS3_IT_KEY` and `RBS3_IT_SECRET` are set. CI starts
[Versity Gateway](https://github.com/versity/versitygw) for it.

Pull request titles follow [Conventional Commits](https://www.conventionalcommits.org/); a merged
`feat:` or `fix:` publishes a release.

## License

MIT
