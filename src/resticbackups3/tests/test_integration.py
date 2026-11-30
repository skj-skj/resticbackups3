"""The init checks against a real restic and a real S3 endpoint.

Skipped unless RBS3_IT_ENDPOINT is set. CI runs them against Versity Gateway (versitygw); point
them at an R2 test bucket to check R2 by hand (never at a bucket that holds real backups):

    RBS3_IT_ENDPOINT=https://<account>.r2.cloudflarestorage.com RBS3_IT_BUCKET=<bucket> \\
    RBS3_IT_KEY=<key id> RBS3_IT_SECRET=<secret> RBS3_IT_REGION=auto pytest -k integration

Each test works under its own random prefix.
"""

from __future__ import annotations

import os
import secrets
import shutil
from pathlib import Path

import pytest

from resticbackups3 import cli, profile, restic, s3probe, validate
from resticbackups3.tests.conftest import FakePrompter

IT = {k: os.environ.get(f"RBS3_IT_{k}", "") for k in ("ENDPOINT", "BUCKET", "KEY", "SECRET")}
REGION = os.environ.get("RBS3_IT_REGION", "us-east-1")

pytestmark = [
    pytest.mark.skipif(not IT["ENDPOINT"], reason="RBS3_IT_ENDPOINT is not set"),
    pytest.mark.skipif(shutil.which("restic") is None, reason="restic is not installed"),
]
NO_IP = lambda: None  # noqa: E731


@pytest.fixture
def values() -> dict[str, str]:
    return {
        "RESTIC_REPOSITORY": f"s3:{IT['ENDPOINT']}/{IT['BUCKET']}/it-{secrets.token_hex(4)}",
        "AWS_ACCESS_KEY_ID": IT["KEY"],
        "AWS_SECRET_ACCESS_KEY": IT["SECRET"],
        "RESTIC_PASSWORD": secrets.token_hex(8),
        "AWS_DEFAULT_REGION": REGION,
    }


def _s3_detail(values: dict[str, str]) -> str:
    o = validate.check_s3_read(s3probe.Client.from_values(values), NO_IP)
    assert not o.ok
    return o.detail


def test_real_restic_is_new_enough() -> None:
    assert validate.check_restic().ok


def test_s3_read_and_write(values: dict[str, str]) -> None:
    client = s3probe.Client.from_values(values)
    assert validate.check_s3_read(client, NO_IP).ok
    assert validate.check_s3_write(client, NO_IP).ok


def test_bad_key_id(values: dict[str, str]) -> None:
    assert "invalid or expired" in _s3_detail(values | {"AWS_ACCESS_KEY_ID": "rbs3-no-such-key"})


def test_bad_secret(values: dict[str, str]) -> None:
    assert "invalid or expired" in _s3_detail(values | {"AWS_SECRET_ACCESS_KEY": "wrong"})


def test_missing_bucket(values: dict[str, str]) -> None:
    repo = f"s3:{IT['ENDPOINT']}/rbs3-missing-{secrets.token_hex(4)}"
    assert "does not exist" in _s3_detail(values | {"RESTIC_REPOSITORY": repo})


def test_create_repo_then_wrong_password(values: dict[str, str]) -> None:
    no_tty = FakePrompter([], interactive=False)
    assert not validate.check_repo(values, no_tty, yes=False).ok  # missing, and nobody to ask
    assert validate.check_repo(values, no_tty, yes=True).title.startswith("created")
    assert validate.check_repo(values, no_tty, yes=False).ok
    wrong = values | {"RESTIC_PASSWORD": "not-it"}
    assert restic.open_repo(wrong)[0] is restic.RepoState.WRONG_PASSWORD


def test_init_end_to_end(values: dict[str, str], tmp_path: Path) -> None:
    env = tmp_path / "in.env"
    env.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
    toml = tmp_path / "in.toml"
    toml.write_text('[backup]\nsources = ["/srv/data"]\n')
    args = ["init", "it", "--yes", "--env-file", str(env), "--config", str(toml)]
    assert cli.main(args, prompter=FakePrompter([], interactive=False)) == 0
    assert profile.exists("it")
