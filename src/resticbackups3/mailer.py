"""SMTP: connect and log in with a profile's SMTP_* keys, build a message, send it (with retries),
and explain what went wrong when it fails."""

from __future__ import annotations

import smtplib
import ssl
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from email.message import EmailMessage

from resticbackups3.utils import split_list

TIMEOUT = 30  # seconds
ERRORS = (smtplib.SMTPException, OSError)  # what a failed connect, login or send raises
RETRY_DELAYS = (5.0, 30.0)  # seconds before the 2nd and the 3rd try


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
        except ERRORS:
            smtp.close()


def build(values: Mapping[str, str], subject: str, text: str, html: str = "") -> EmailMessage:
    """A plain-text message; with `html`, multipart/alternative with the HTML as the 2nd part."""
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender(values)
    msg["To"] = ", ".join(recipients(values))
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    return msg


def send(values: Mapping[str, str], msg: EmailMessage) -> None:
    with connect(values) as smtp:
        smtp.send_message(msg)


def _permanent(e: BaseException) -> bool:
    """A 5xx answer (a refused login, sender or recipient) comes back the same on the next try;
    a 4xx one, a timeout or a dropped connection may not."""
    if isinstance(e, smtplib.SMTPRecipientsRefused):
        return all(code >= 500 for code, _msg in e.recipients.values())
    return isinstance(e, smtplib.SMTPResponseException) and e.smtp_code >= 500


def send_with_retries(
    values: Mapping[str, str],
    msg: EmailMessage,
    *,
    delays: Sequence[float] = RETRY_DELAYS,
    on_retry: Callable[[Exception, float], None] = lambda _e, _s: None,
    sleep: Callable[[float], None] | None = None,
) -> None:
    """`send`, tried again after each of `delays` while it fails; raises the last error.

    `on_retry(error, seconds)` is told about each failure that is followed by another try.
    `sleep` waits; time.sleep when None.
    """
    pause = sleep or time.sleep
    for wait in (*delays, None):
        try:
            send(values, msg)
            return
        except ERRORS as e:
            if wait is None or _permanent(e):
                raise
            on_retry(e, wait)
            pause(wait)


# --- explaining failures -------------------------------------------------------------------------


def _tls_hint(values: Mapping[str, str]) -> str:
    """A hint when the port and SMTP_SECURITY look swapped (465 is ssl, 587 is starttls)."""
    port, security = values.get("SMTP_PORT"), values.get("SMTP_SECURITY")
    if port == "465" and security != "ssl":
        return "; port 465 usually needs SMTP_SECURITY=ssl"
    if port == "587" and security == "ssl":
        return "; port 587 usually needs SMTP_SECURITY=starttls"
    return ""


def _reply(code: int, msg: bytes | str) -> str:
    """An SMTP reply as the server wrote it: `550 no such user`."""
    text = msg.decode(errors="replace") if isinstance(msg, bytes) else msg
    return f"{code} {text}".strip()


def explain(e: Exception, values: Mapping[str, str]) -> str:
    """What a failed connect, login or send means, and what to check."""
    where = f"{values['SMTP_SERVER']}:{values['SMTP_PORT']}"
    if isinstance(e, smtplib.SMTPAuthenticationError):
        return (
            "login refused: check SMTP_USER and SMTP_PASSWORD (Gmail needs an app password, "
            "given without the spaces Google shows)"
        )
    if isinstance(e, smtplib.SMTPNotSupportedError):
        # smtplib raises it for a missing STARTTLS and for a missing AUTH alike.
        if "AUTH" in str(e):
            return (
                f"{where} does not accept a login (no SMTP AUTH); check SMTP_SERVER and SMTP_PORT"
            )
        return f"{where} does not offer STARTTLS" + (_tls_hint(values) or "; try SMTP_SECURITY=ssl")
    if isinstance(e, smtplib.SMTPRecipientsRefused):
        refused = ", ".join(f"{to} ({_reply(*reply)})" for to, reply in e.recipients.items())
        return f"{where} refused the recipient(s) {refused}; check MAIL_TO"
    if isinstance(e, smtplib.SMTPSenderRefused):
        return (
            f"{where} refused the sender {e.sender} ({_reply(e.smtp_code, e.smtp_error)}); "
            "check MAIL_FROM (many servers only accept SMTP_USER's own address)"
        )
    if isinstance(e, ssl.SSLError):
        return f"TLS with {where} failed ({e})" + _tls_hint(values)
    if isinstance(e, smtplib.SMTPServerDisconnected):
        # On connect it is often TLS spoken to a plain port (or the reverse); later, the server
        # dropping the session.
        return f"{where} closed the connection ({e})" + _tls_hint(values)
    if isinstance(e, smtplib.SMTPResponseException):
        return f"{where} refused: {_reply(e.smtp_code, e.smtp_error)}"
    if isinstance(e, smtplib.SMTPException):
        return f"{where} refused: {e}"
    return f"cannot reach {where} ({str(e) or type(e).__name__})" + _tls_hint(values)
