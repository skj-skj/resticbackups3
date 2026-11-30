"""`--mail`: send a run's Report as an email (plain text + HTML), as `report.mail_on` allows.

A mail that cannot be sent is written to the log and to stderr. It never changes the run's
status or exit code: the backup itself went as the report says.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from email.message import EmailMessage

from resticbackups3 import htmlreport, mailer, ui
from resticbackups3.errors import Rbs3Error
from resticbackups3.report import Report, Status, render_text

Note = Callable[[str], None]  # writes one line to the run's log


def no_note(_line: str) -> None:
    """The Note of a run that has no log."""


# report.mail_on -> the least bad status that is mailed
_LEAST = {"always": Status.OK, "warning": Status.WARNING, "failure": Status.FAILED}


def configured(values: Mapping[str, str]) -> bool:
    return bool(values.get("SMTP_SERVER"))


def require_smtp(values: Mapping[str, str], name: str) -> None:
    """Refuse `--mail` before the run starts when the profile has no email settings."""
    if not configured(values):
        raise Rbs3Error(
            f"--mail needs email settings, and profile {name!r} has none (no SMTP_SERVER in "
            "its .env); add the SMTP_* keys there, or leave out --mail"
        )


def wanted(mail_on: str, status: Status) -> bool:
    """Whether a run that ended `status` is mailed under `report.mail_on`."""
    return status.rank >= _LEAST[mail_on].rank


def message(r: Report, values: Mapping[str, str]) -> EmailMessage:
    return mailer.build(values, r.subject(), render_text(r), htmlreport.render_html(r))


def deliver(r: Report, values: Mapping[str, str], note: Note, mail_on: str = "always") -> bool:
    """Mail `r` if `mail_on` allows; True when it was sent. Every outcome goes to `note`."""
    if not wanted(mail_on, r.status):
        note(f"mail not sent: the run is {r.status.name} and report.mail_on is {mail_on!r}")
        return False
    to = values["MAIL_TO"]
    ui.info(f"Mailing the report to {to}…")

    def retrying(e: Exception, wait: float) -> None:
        note(f"mail to {to} failed ({mailer.explain(e, values)}); trying again in {wait:.0f}s")

    try:
        mailer.send_with_retries(values, message(r, values), on_retry=retrying)
    except mailer.ERRORS as e:
        why = f"the report mail to {to} could not be sent: {mailer.explain(e, values)}"
        note(f"MAIL FAILED: {why}")
        ui.error(why)
        return False
    note(f"mail sent to {to}")
    return True
