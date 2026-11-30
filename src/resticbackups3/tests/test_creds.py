from __future__ import annotations

from pathlib import Path

import pytest

from resticbackups3 import creds
from resticbackups3.errors import Rbs3Error
from resticbackups3.tests.conftest import FakePrompter

REPO = "s3:https://acct.r2.cloudflarestorage.com/bucket/prefix"
BASE = {
    "RESTIC_REPOSITORY": REPO,
    "AWS_ACCESS_KEY_ID": "AKIAEXAMPLE7Q",
    "AWS_SECRET_ACCESS_KEY": "secretkeyvalue",
    "RESTIC_PASSWORD": "pw",
}


def _flags(**kw: str) -> dict[str, str | None]:
    out: dict[str, str | None] = dict.fromkeys(creds.KEY_NAMES)
    out.update(kw)
    return out


def _env_file(tmp_path: Path, values: dict[str, str]) -> Path:
    f = tmp_path / "in.env"
    f.write_text("".join(f"{k}={v}\n" for k, v in values.items()))
    return f


def test_precedence_flags_over_file_over_environment(tmp_path: Path) -> None:
    environ = {**BASE, "RESTIC_PASSWORD": "from-env", "AWS_ACCESS_KEY_ID": "env-id"}
    f = _env_file(tmp_path, {"RESTIC_PASSWORD": "from-file", "AWS_ACCESS_KEY_ID": "file-id"})
    g = creds.gather(
        flags=_flags(RESTIC_PASSWORD="from-flag"),
        env_file=f,
        use_environment=True,
        prompter=FakePrompter([], interactive=False),
        environ=environ,
    )
    assert g.values["RESTIC_PASSWORD"] == "from-flag"
    assert g.values["AWS_ACCESS_KEY_ID"] == "file-id"
    assert g.values["RESTIC_REPOSITORY"] == REPO
    assert g.secret_flags == ["--restic-password"]


def test_environment_is_read_only_with_env_var(tmp_path: Path) -> None:
    f = _env_file(tmp_path, {k: v for k, v in BASE.items() if k != "RESTIC_PASSWORD"})
    with pytest.raises(Rbs3Error, match="missing RESTIC_PASSWORD"):
        creds.gather(
            flags=_flags(),
            env_file=f,
            use_environment=False,
            prompter=FakePrompter([], interactive=False),
            environ=BASE,
        )


def test_missing_key_prompted_on_tty(tmp_path: Path) -> None:
    f = _env_file(tmp_path, {k: v for k, v in BASE.items() if k != "RESTIC_PASSWORD"})
    p = FakePrompter([("password", "typed")])
    g = creds.gather(flags=_flags(), env_file=f, use_environment=False, prompter=p)
    p.done()
    assert g.values["RESTIC_PASSWORD"] == "typed"
    assert g.values["AWS_DEFAULT_REGION"] == "auto"
    assert "SMTP_SERVER" not in g.values  # not asked: mail is only offered in full interactive


def test_empty_answer_to_required_is_asked_again(tmp_path: Path) -> None:
    f = _env_file(tmp_path, {k: v for k, v in BASE.items() if k != "RESTIC_PASSWORD"})
    p = FakePrompter([("password", ""), ("password", "x")])
    g = creds.gather(flags=_flags(), env_file=f, use_environment=False, prompter=p)
    assert g.values["RESTIC_PASSWORD"] == "x"


def test_full_interactive_with_mail() -> None:
    p = FakePrompter(
        [
            ("repository", REPO),
            ("access key id", "AKIA1"),
            ("secret access key", "sk"),
            ("password", "pw"),
            ("region", ""),
            ("Configure email", True),
            ("SMTP server", "smtp.example.com"),
            ("SMTP port", "465"),
            ("security", ""),
            ("SMTP user", "me@example.com"),
            ("SMTP password", "abcd efgh ijkl mnop"),
            ("reports to", ""),
            ("reports from", ""),
        ]
    )
    g = creds.gather(flags=_flags(), env_file=None, use_environment=False, prompter=p)
    p.done()
    assert p.confirmed_secrets == ["Restic repository password"]  # only it is typed twice
    v = creds.normalize(g.values)
    assert v["AWS_DEFAULT_REGION"] == "auto"
    assert v["SMTP_SECURITY"] == "ssl"
    assert v["SMTP_PASSWORD"] == "abcd efgh ijkl mnop"  # spaces inside are kept
    assert v["MAIL_TO"] == "me@example.com"
    assert "MAIL_FROM" not in v
    assert creds.validate(v) == []


def test_full_interactive_without_mail() -> None:
    p = FakePrompter(
        [
            ("repository", REPO),
            ("access key id", "AKIA1"),
            ("secret access key", "sk"),
            ("password", "pw"),
            ("region", ""),
            ("Configure email", False),
        ]
    )
    g = creds.gather(flags=_flags(), env_file=None, use_environment=False, prompter=p)
    p.done()
    assert not any(k.startswith(("SMTP_", "MAIL_")) for k in g.values)


def test_smtp_server_makes_smtp_keys_required(tmp_path: Path) -> None:
    f = _env_file(tmp_path, {**BASE, "SMTP_SERVER": "smtp.example.com"})
    with pytest.raises(Rbs3Error, match="missing SMTP_USER, SMTP_PASSWORD, MAIL_TO"):
        creds.gather(
            flags=_flags(),
            env_file=f,
            use_environment=False,
            prompter=FakePrompter([], interactive=False),
        )


def test_smtp_defaults_port_and_security(tmp_path: Path) -> None:
    smtp = {"SMTP_SERVER": "s", "SMTP_USER": "u@x.y", "SMTP_PASSWORD": "p", "MAIL_TO": "a@b.c"}
    f = _env_file(tmp_path, {**BASE, **smtp})
    g = creds.gather(
        flags=_flags(), env_file=f, use_environment=False, prompter=FakePrompter([], False)
    )
    assert (g.values["SMTP_PORT"], g.values["SMTP_SECURITY"]) == ("587", "starttls")


def test_legacy_gmail_keys_and_unknown_keys(tmp_path: Path) -> None:
    f = _env_file(
        tmp_path,
        {**BASE, "GMAIL_USER": "me@gmail.com", "GMAIL_APP_PASSWORD": "a b", "HOST_TAG": "x"},
    )
    g = creds.gather(
        flags=_flags(MAIL_TO="me@gmail.com"),
        env_file=f,
        use_environment=False,
        prompter=FakePrompter([], interactive=False),
    )
    v = creds.normalize(g.values)
    assert v["SMTP_SERVER"] == "smtp.gmail.com"
    assert v["SMTP_USER"] == "me@gmail.com"
    assert v["SMTP_PASSWORD"] == "a b"  # not rewritten: give a Gmail app password unspaced
    assert g.ignored == ["HOST_TAG"]


@pytest.mark.parametrize(
    ("values", "problem"),
    [
        ({"RESTIC_REPOSITORY": "/srv/repo"}, "must be an S3 repository"),
        ({"RESTIC_REPOSITORY": "s3:https://host"}, "needs a host and a bucket"),
        ({"SMTP_SERVER": "s", "SMTP_PORT": "99999"}, "SMTP_PORT"),
        ({"SMTP_SERVER": "s", "SMTP_PORT": "²"}, "SMTP_PORT"),  # isdigit() but int() fails
        ({"SMTP_SERVER": "s", "SMTP_PORT": "\u0665\u0668\u0667"}, "SMTP_PORT"),  # Arabic-Indic 587
        ({"SMTP_SERVER": "s", "SMTP_SECURITY": "tls"}, "SMTP_SECURITY"),
        ({"SMTP_SERVER": "s", "MAIL_TO": "a@b.c, nope"}, "'nope' is not an email"),
        ({"SMTP_SERVER": "s", "MAIL_FROM": "a@b.c,d@e.f"}, "MAIL_FROM must be one address"),
    ],
)
def test_validate_problems(values: dict[str, str], problem: str) -> None:
    smtp = {"SMTP_PORT": "587", "SMTP_SECURITY": "starttls", "SMTP_USER": "u"}
    smtp |= {"SMTP_PASSWORD": "p", "MAIL_TO": "a@b.c"}
    merged = {**BASE, **(smtp if "SMTP_SERVER" in values else {}), **values}
    assert any(problem in p for p in creds.validate(merged)), creds.validate(merged)


def test_parse_repository() -> None:
    r = creds.parse_repository(REPO)
    assert (r.endpoint, r.bucket, r.prefix) == (
        "https://acct.r2.cloudflarestorage.com",
        "bucket",
        "prefix",
    )
    r = creds.parse_repository("s3:minio:9000/b")
    assert (r.endpoint, r.bucket, r.prefix) == ("https://minio:9000", "b", "")
    assert creds.parse_repository("s3:http://h/b/").endpoint == "http://h"


def test_normalize_drops_smtp_when_mail_off() -> None:
    v = creds.normalize({**BASE, "SMTP_SERVER": "", "SMTP_PORT": "587", "UNKNOWN": "x"})
    assert set(v) == set(BASE)


def test_mask() -> None:
    assert creds.mask("AWS_ACCESS_KEY_ID", "AKIAEXAMPLE7Q") == "AKIA…7Q"
    assert creds.mask("RESTIC_PASSWORD", "hunter2") == "********"
    assert creds.mask("AWS_SECRET_ACCESS_KEY", "short") == "****"
    assert creds.mask("RESTIC_REPOSITORY", REPO) == REPO


def test_missing_restic_password_is_asked_twice(tmp_path: Path) -> None:
    f = _env_file(tmp_path, {k: v for k, v in BASE.items() if k != "RESTIC_PASSWORD"})
    p = FakePrompter([("Restic repository password", "pw")])
    g = creds.gather(flags=_flags(), env_file=f, use_environment=False, prompter=p)
    p.done()
    assert p.confirmed_secrets == ["Restic repository password"]
    assert g.values["RESTIC_PASSWORD"] == "pw"


def test_required_lists_follow_the_keys() -> None:
    assert creds.REQUIRED == [
        "RESTIC_REPOSITORY",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "RESTIC_PASSWORD",
    ]
    assert creds.SMTP_REQUIRED == [
        "SMTP_PORT",
        "SMTP_SECURITY",
        "SMTP_USER",
        "SMTP_PASSWORD",
        "MAIL_TO",
    ]
    assert creds.mask("SMTP_PASSWORD", "anything") == "********"


def test_given_values_go_over_the_current_ones(tmp_path: Path) -> None:
    f = _env_file(tmp_path, {"AWS_SECRET_ACCESS_KEY": "rotated"})
    g = creds.gather(
        flags=_flags(MAIL_TO=""),
        env_file=f,
        use_environment=False,
        prompter=FakePrompter([], interactive=False),
        current=BASE | {"MAIL_TO": "a@example.com"},
    )
    assert g.values == BASE | {"AWS_SECRET_ACCESS_KEY": "rotated", "AWS_DEFAULT_REGION": "auto"}


def test_changed_keys_and_summary_rows() -> None:
    new = BASE | {"AWS_ACCESS_KEY_ID": "AKIANEWKEY99"}
    old = BASE | {"SMTP_SERVER": "smtp.example.com"}
    changed = creds.changed_keys(old, new)
    assert changed == ["AWS_ACCESS_KEY_ID", "SMTP_SERVER"]
    rows = dict(creds.summary_rows(new, changed))
    assert rows["AWS_ACCESS_KEY_ID"] == "AKIA…99 (changed)"
    assert rows["RESTIC_PASSWORD"] == "********"
    assert rows["SMTP_SERVER"] == "(removed)" and rows["Email reports"] == "off"
