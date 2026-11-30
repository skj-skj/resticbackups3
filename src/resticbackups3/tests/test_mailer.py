from __future__ import annotations

from email.message import EmailMessage

import pytest

from resticbackups3 import mailer

VALUES = {
    "SMTP_SERVER": "smtp.example.com",
    "SMTP_PORT": "587",
    "SMTP_SECURITY": "starttls",
    "SMTP_USER": "me@example.com",
    "SMTP_PASSWORD": "pw",
    "MAIL_TO": "a@example.com,b@example.com",
}


class FakeSMTP:
    """Stands in for smtplib.SMTP and SMTP_SSL, recording what was done."""

    log: list[str]

    def __init__(self, host: str, port: int, **kw: object) -> None:
        self.log.append(f"{type(self).__name__} {host}:{port} context={'context' in kw}")

    def starttls(self, **kw: object) -> None:
        self.log.append("starttls")

    def login(self, user: str, password: str) -> None:
        self.log.append(f"login {user}")

    def send_message(self, msg: EmailMessage) -> None:
        self.log.append(f"send {msg['To']}")

    def quit(self) -> None:
        self.log.append("quit")

    def close(self) -> None:
        self.log.append("close")


@pytest.fixture
def smtp_log(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    log: list[str] = []
    plain = type("SMTP", (FakeSMTP,), {"log": log})
    tls = type("SMTP_SSL", (FakeSMTP,), {"log": log})
    monkeypatch.setattr(mailer.smtplib, "SMTP", plain)
    monkeypatch.setattr(mailer.smtplib, "SMTP_SSL", tls)
    return log


def test_starttls_then_login_then_send(smtp_log: list[str]) -> None:
    mailer.send(VALUES, "subject", "body")
    assert smtp_log == [
        "SMTP smtp.example.com:587 context=False",
        "starttls",
        "login me@example.com",
        "send a@example.com, b@example.com",
        "quit",
    ]


def test_ssl_connects_with_tls_from_the_start(smtp_log: list[str]) -> None:
    with mailer.connect(VALUES | {"SMTP_PORT": "465", "SMTP_SECURITY": "ssl"}):
        pass
    assert smtp_log[0] == "SMTP_SSL smtp.example.com:465 context=True"
    assert "starttls" not in smtp_log


def test_build_uses_mail_from_or_the_user() -> None:
    assert mailer.build(VALUES, "s", "t")["From"] == "me@example.com"
    assert mailer.build(VALUES | {"MAIL_FROM": "x@y.z"}, "s", "t")["From"] == "x@y.z"
