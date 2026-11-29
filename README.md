# resticbackups3 (`rbs3`)

A command-line tool that turns [restic](https://restic.net/) and S3-compatible storage
(Cloudflare R2 first) into "init once, then back up from cron":

```
rbs3 init <profile>
rbs3 backup <profile> --mail
rbs3 cronjob <profile> "0 4 * * *" --mail --silent
```

**Status: early development.** Nothing works yet beyond `rbs3 --version`.

## Install

Needs Linux, Python 3.12 or newer, and restic 0.16 or newer.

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

Pull request titles follow [Conventional Commits](https://www.conventionalcommits.org/); a merged
`feat:` or `fix:` publishes a release.

## License

MIT
