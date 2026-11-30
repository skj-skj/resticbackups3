from __future__ import annotations

from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path

from resticbackups3 import htmlreport
from resticbackups3.report import Report, Status

START = datetime(2026, 11, 29, 4, 0, 0, tzinfo=UTC)


def _report(status: Status = Status.OK) -> Report:
    r = Report("demo", "backup", START, host="vps", log_path=Path("/var/log/x.txt"))
    r.finished = START + timedelta(minutes=4, seconds=12)
    r.this_run = [("Snapshot", "abcd1234"), ("Uploaded", "1.5 KiB")]
    r.maintenance = [("Forget", "kept 3, removed 1")]
    r.repository = [("Size", "4.0 KiB")]
    r.log_tail = ["04:00:01 $ restic backup", "04:00:09 exit 3"]
    if status is Status.WARNING:
        r.warn("2 item(s) could not be read:\n  - /a <b>\n  - /b")
    if status is Status.FAILED:
        r.fail("restic forget failed (exit 1: locked)")
    return r


class _Tags(HTMLParser):
    """Collects start tags and checks that every non-void tag is closed in order."""

    VOID = frozenset({"meta", "br"})

    def __init__(self) -> None:
        super().__init__()
        self.open: list[str] = []
        self.seen: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.seen.add(tag)
        if tag not in self.VOID:
            self.open.append(tag)

    def handle_endtag(self, tag: str) -> None:
        assert self.open.pop() == tag


def _parse(html: str) -> _Tags:
    p = _Tags()
    p.feed(html)
    assert p.open == []
    return p


def test_ok_report() -> None:
    html = htmlreport.render_html(_report())
    tags = _parse(html)
    assert htmlreport.BANNER[Status.OK] in html
    assert ">OK</div>" in html and "rbs3 demo backup on vps" in html
    assert "2026-11-29 04:00 UTC · took 4m 12s" in html
    for text in ("This run", "abcd1234", "Maintenance", "kept 3, removed 1", "Repository"):
        assert text in html
    assert "pre" not in tags.seen and "Errors" not in html  # an OK mail stays short
    assert "<style" not in html and "<script" not in html and "<img" not in html
    # Narrows on a phone; the fixed 600px table is only for Outlook, inside [if mso] comments.
    assert 'name="viewport"' in html and "max-width:600px" in html
    assert '<!--[if mso]><table role="presentation" width="600"' in html


def test_warning_report_escapes_and_shows_the_log() -> None:
    html = htmlreport.render_html(_report(Status.WARNING))
    _parse(html)
    assert htmlreport.BANNER[Status.WARNING] in html and ">WARNING</div>" in html
    assert "/a &lt;b&gt;" in html and "<b>" not in html
    assert "Last 2 log lines" in html and "04:00:09 exit 3" in html
    assert "/var/log/x.txt" in html


def test_failed_report_lists_errors_before_the_rest() -> None:
    html = htmlreport.render_html(_report(Status.FAILED))
    _parse(html)
    assert html.index("restic forget failed") < html.index("This run")
    assert htmlreport.BANNER[Status.FAILED] in html


def test_a_dry_run_says_so() -> None:
    r = _report()
    r.dry_run = True
    assert "rbs3 demo backup (dry run) on vps" in htmlreport.render_html(r)
