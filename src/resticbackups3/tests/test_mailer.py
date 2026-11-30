from __future__ import annotations

import smtplib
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
    mailer.send(VALUES, mailer.build(VALUES, "subject", "body"))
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


def test_build_with_html_is_multipart_alternative() -> None:
    msg = mailer.build(VALUES, "s", "plain", "<p>rich</p>")
    assert msg.get_content_type() == "multipart/alternative"
    parts = [(p.get_content_type(), p.get_content().strip()) for p in msg.iter_parts()]
    assert parts == [("text/plain", "plain"), ("text/html", "<p>rich</p>")]
    assert mailer.build(VALUES, "s", "plain").get_content_type() == "text/plain"


def _flaky(monkeypatch: pytest.MonkeyPatch, errors: list[Exception]) -> list[str]:
    """`send` raises each of `errors` in turn, then succeeds."""
    calls: list[str] = []

    def send(values: object, msg: EmailMessage) -> None:
        calls.append("send")
        if errors:
            raise errors.pop(0)

    monkeypatch.setattr(mailer, "send", send)
    return calls


def test_retries_with_backoff_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _flaky(monkeypatch, [TimeoutError(), ConnectionRefusedError()])
    slept: list[float] = []
    retried: list[float] = []
    mailer.send_with_retries(
        VALUES,
        mailer.build(VALUES, "s", "t"),
        on_retry=lambda e, wait: retried.append(wait),
        sleep=slept.append,
    )
    assert calls == ["send"] * 3
    assert slept == retried == list(mailer.RETRY_DELAYS)


def test_gives_up_after_three_tries(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _flaky(monkeypatch, [TimeoutError()] * 5)
    with pytest.raises(TimeoutError):
        mailer.send_with_retries(VALUES, mailer.build(VALUES, "s", "t"), sleep=lambda _s: None)
    assert len(calls) == 3


@pytest.mark.parametrize(
    "error",
    [
        smtplib.SMTPAuthenticationError(535, b"no"),
        smtplib.SMTPRecipientsRefused({"a@example.com": (550, b"no such user")}),
        smtplib.SMTPSenderRefused(553, b"not yours", "x@y.z"),
        smtplib.SMTPDataError(554, b"spam"),
    ],
)
def test_a_5xx_answer_is_not_retried(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    calls = _flaky(monkeypatch, [error])
    with pytest.raises(type(error)):
        mailer.send_with_retries(VALUES, mailer.build(VALUES, "s", "t"), sleep=lambda _s: None)
    assert calls == ["send"]


def test_a_4xx_answer_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _flaky(
        monkeypatch,
        [
            smtplib.SMTPDataError(451, b"try later"),
            smtplib.SMTPRecipientsRefused({"a@example.com": (450, b"greylisted")}),
        ],
    )
    mailer.send_with_retries(VALUES, mailer.build(VALUES, "s", "t"), sleep=lambda _s: None)
    assert calls == ["send"] * 3
