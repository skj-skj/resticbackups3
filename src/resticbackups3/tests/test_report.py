from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from resticbackups3 import report
from resticbackups3.report import Report, Status

START = datetime(2026, 11, 29, 4, 0, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("n", "text"),
    [
        (0, "0 B"),
        (1023, "1023 B"),
        (1536, "1.5 KiB"),
        (74 * 1024**3, "74.0 GiB"),
        (2**50, "1024.0 TiB"),
    ],
)
def test_human_bytes(n: int, text: str) -> None:
    assert report.human_bytes(n) == text


@pytest.mark.parametrize(
    ("s", "text"),
    [(9, "9s"), (252, "4m 12s"), (360, "6m"), (3725, "1h 2m"), (3600, "1h"), (-1, "0s")],
)
def test_human_duration(s: float, text: str) -> None:
    assert report.human_duration(s) == text


def test_status_only_gets_worse() -> None:
    r = Report("demo", "backup", START)
    assert r.status is Status.OK
    r.fail("boom")
    r.warn("meh")
    assert r.status is Status.FAILED and r.status.exit_code == 1
    assert Status.WARNING.exit_code == 3 and Status.OK.exit_code == 0


def test_subject_and_text() -> None:
    r = Report("demo", "backup", START, host="vps")
    r.finished = START + timedelta(minutes=4, seconds=12)
    r.this_run = [("Snapshot", "abcd1234"), ("Uploaded", "1.0 KiB")]
    r.warn("2 item(s) could not be read:\n  - /a\n  - /b")
    assert r.subject() == "[WARNING] rbs3 demo backup · 2026-11-29 · 4m 12s · vps"
    text = report.render_text(r)
    assert "This run:\n  Snapshot  abcd1234\n  Uploaded  1.0 KiB\n" in text
    assert "Warnings:\n  - 2 item(s) could not be read:\n      - /a\n" in text
    assert "Repository" not in text  # empty sections are left out


def test_zone() -> None:
    assert str(report.zone("Asia/Kolkata")) == "Asia/Kolkata"


def test_progress_text_shows_what_it_knows() -> None:
    assert report.progress_text("Restoring", {}, "f", "b") == "Restoring…"
    msg = {"percent_done": 0.25, "total_files": 8, "f": 2, "total_bytes": 4096, "b": 1024}
    assert report.progress_text("Restoring", msg, "f", "b") == (
        "Restoring… 25% · 2/8 files · 1.0 KiB/4.0 KiB"
    )


def test_report_tz() -> None:
    tz = timezone(timedelta(hours=5, minutes=30))
    assert Report("p", "restore", datetime(2026, 11, 29, tzinfo=tz)).tz is tz
