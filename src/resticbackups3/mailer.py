"""SMTP: connect and log in with a profile's SMTP_* keys, and send a message."""

from __future__ import annotations

import smtplib
import ssl
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from email.message import EmailMessage

from resticbackups3.utils import split_list

TIMEOUT = 30  # seconds


def sender(values: Mapping[str, str]) -> str:
    return values.get("MAIL_FROM") or values["SMTP_USER"]


def recipients(values: Mapping[str, str]) -> list[str]:
    return split_list(values["MAIL_TO"])


def _open(values: Mapping[str, str], timeout: float) -> smtplib.SMTP:
    host, port = values["SMTP_SERVER"], int(values["SMTP_PORT"])
    context = ssl.create_default_context()
    if values.get("SMTP_SECURITY") == "ssl":
        return smtplib.SMTP_SSL(host, port, timeout=timeout, context=context)
    smtp = smtplib.SMTP(host, port, timeout=timeout)
    try:
        smtp.starttls(context=context)
    except BaseException:
        smtp.close()
        raise
    return smtp


@contextmanager
def connect(values: Mapping[str, str], timeout: float = TIMEOUT) -> Iterator[smtplib.SMTP]:
    """An encrypted, logged-in SMTP connection, closed on the way out."""
    smtp = _open(values, timeout)
    try:
        smtp.login(values["SMTP_USER"], values["SMTP_PASSWORD"])
        yield smtp
    finally:
        try:
            smtp.quit()
        except (smtplib.SMTPException, OSError):
            smtp.close()


def build(values: Mapping[str, str], subject: str, text: str) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender(values)
    msg["To"] = ", ".join(recipients(values))
    msg.set_content(text)
    return msg


def send(values: Mapping[str, str], subject: str, text: str) -> None:
    with connect(values) as smtp:
        smtp.send_message(build(values, subject, text))
