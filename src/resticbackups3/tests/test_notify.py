from __future__ import annotations

from datetime import UTC, datetime
from email.message import EmailMessage

import pytest

from resticbackups3 import mailer, notify
from resticbackups3.report import Report, Status
from resticbackups3.tests.test_mailer import VALUES


@pytest.mark.parametrize(
    ("mail_on", "mailed"),
    [
        ("always", {Status.OK, Status.WARNING, Status.FAILED}),
        ("warning", {Status.WARNING, Status.FAILED}),
        ("failure", {Status.FAILED}),
    ],
)
def test_wanted(mail_on: str, mailed: set[Status]) -> None:
    assert {s for s in Status if notify.wanted(mail_on, s)} == mailed


def test_deliver_notes_each_retry_and_the_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(values: object, msg: EmailMessage) -> None:
        raise ConnectionRefusedError(111, "refused")

    monkeypatch.setattr(mailer, "send", refuse)
    sleeps: list[float] = []
    monkeypatch.setattr(mailer.time, "sleep", sleeps.append)
    notes: list[str] = []
    report = Report("demo", "backup", datetime(2026, 11, 29, 4, tzinfo=UTC), host="vps")
    assert not notify.deliver(report, VALUES, notes.append)
    retries, last = notes[:-1], notes[-1]
    assert sleeps == list(mailer.RETRY_DELAYS)
    assert [n.rsplit(" ", 1)[-1] for n in retries] == ["5s", "30s"]
    assert all(n.startswith("mail to a@example.com,b@example.com failed (") for n in retries)
    assert last.startswith("MAIL FAILED: ") and "cannot reach smtp.example.com:587" in last
