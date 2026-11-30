"""The HTML part of the report email.

Mail clients keep little of HTML and less of CSS: Gmail drops <style> blocks in many cases and
Outlook lays out only tables. So the page is nested tables with inline styles, one column at
most 600px wide that narrows on a phone, and no images, scripts or web fonts.
"""

from __future__ import annotations

import html
from collections.abc import Iterable

from resticbackups3 import __version__
from resticbackups3.report import Report, Rows, Status, human_duration

FONT = "-apple-system,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"
MONO = "ui-monospace,Menlo,Consolas,'Liberation Mono',monospace"
TEXT = "#202124"
MUTED = "#5f6368"
PAGE_BG = "#f1f3f4"
CARD_BG = "#ffffff"
LINE = "#dadce0"

# Banner background per status: white text on each passes WCAG AA (4.5:1).
BANNER = {Status.OK: "#137333", Status.WARNING: "#b05a00", Status.FAILED: "#c5221f"}


def esc(text: str) -> str:
    return html.escape(text, quote=True)


def _table(inner: str, style: str = "") -> str:
    """A layout table: no spacing, no borders, full width."""
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
        f'style="border-collapse:collapse;{style}">{inner}</table>'
    )


def _row(cell: str, style: str) -> str:
    return f'<tr><td style="{style}">{cell}</td></tr>'


# --- blocks --------------------------------------------------------------------------------------


def banner(r: Report) -> str:
    """The status in large type on its colour, then what ran, where and how long it took."""
    color = BANNER[r.status]
    lines = (
        f'<div style="font-size:22px;font-weight:bold;letter-spacing:.5px">{r.status.name}</div>'
        f'<div style="font-size:15px;margin-top:4px">{esc(r.title)} on {esc(r.host)}</div>'
        f'<div style="font-size:13px;margin-top:2px;opacity:.9">'
        f"{r.started:%Y-%m-%d %H:%M %Z} · took {human_duration(r.duration)}</div>"
    )
    return _row(lines, f"background:{color};color:#ffffff;padding:18px 20px;font-family:{FONT}")


def card(title: str, body: str, accent: str = LINE) -> str:
    """A titled block of the report, with a coloured left edge."""
    head = (
        f'<div style="font-size:13px;font-weight:bold;text-transform:uppercase;'
        f'letter-spacing:.6px;color:{MUTED};margin-bottom:8px">{esc(title)}</div>'
    )
    inner = _row(head + body, f"padding:12px 14px;border-left:4px solid {accent}")
    return _row(
        _table(inner, f"background:{CARD_BG}"),
        f"padding:12px 20px 0 20px;font-family:{FONT};color:{TEXT}",
    )


def rows_table(rows: Rows) -> str:
    """Key/value lines; a long value (a path, a list of numbers) wraps instead of widening."""
    cells = "".join(
        "<tr>"
        f'<td width="38%" style="padding:3px 12px 3px 0;color:{MUTED};vertical-align:top;'
        f'font-size:14px">{esc(k)}</td>'
        f'<td style="padding:3px 0;vertical-align:top;font-size:14px;word-break:break-word">'
        f"{esc(v)}</td>"
        "</tr>"
        for k, v in rows
    )
    return _table(cells)


def messages(items: Iterable[str]) -> str:
    """One paragraph per warning or error. A message may hold its own indented list (a
    `bullet_list`), so line breaks and indents are kept."""
    return "".join(
        f'<div style="font-size:14px;margin:0 0 6px 0;white-space:pre-wrap;'
        f'word-break:break-word">{esc(m)}</div>'
        for m in items
    )


def preformatted(lines: Iterable[str]) -> str:
    return (
        f'<pre style="margin:0;padding:10px;background:{PAGE_BG};font-family:{MONO};'
        f"font-size:12px;line-height:1.45;white-space:pre-wrap;word-break:break-all;"
        f'color:{TEXT}">{esc(chr(10).join(lines))}</pre>'
    )


def log_block(r: Report) -> str:
    """The log's last lines and where the whole log is. Only when something went wrong: an
    OK run's mail stays short. Clients without <details> (Gmail) show the lines open."""
    if r.status is Status.OK or not (r.log_tail or r.log_path):
        return ""
    body = ""
    if r.log_tail:
        body += (
            f'<details><summary style="cursor:pointer;font-size:14px;margin-bottom:6px">'
            f"Last {len(r.log_tail)} log lines</summary>{preformatted(r.log_tail)}</details>"
        )
    if r.log_path is not None:
        body += (
            f'<div style="font-size:13px;color:{MUTED};margin-top:8px">Full log on {esc(r.host)}:'
            f' <span style="font-family:{MONO};word-break:break-all">{esc(str(r.log_path))}'
            "</span></div>"
        )
    return card("Log", body)


def footer() -> str:
    return _row(
        f"Sent by rbs3 {esc(__version__)}",
        f"padding:16px 20px 20px 20px;font-family:{FONT};font-size:12px;color:{MUTED}",
    )


# --- the page ------------------------------------------------------------------------------------


def _cards(r: Report) -> str:
    """Errors and warnings first: they are what the reader must act on."""
    out = ""
    if r.errors:
        out += card("Errors", messages(r.errors), BANNER[Status.FAILED])
    if r.warnings:
        out += card("Warnings", messages(r.warnings), BANNER[Status.WARNING])
    for title, rows in (
        ("This run", r.this_run),
        ("Maintenance", r.maintenance),
        ("Repository", r.repository),
    ):
        if rows:
            out += card(title, rows_table(rows))
    return out + log_block(r)


def render_html(r: Report) -> str:
    column = _table(
        banner(r) + _cards(r) + footer(),
        f"max-width:600px;background:{PAGE_BG};border:1px solid {LINE}",
    )
    # Outlook on Windows (Word's engine) ignores max-width; only it reads the [if mso] table.
    ghost_open = (
        '<!--[if mso]><table role="presentation" width="600" align="center"><tr><td><![endif]-->'
    )
    ghost_close = "<!--[if mso]></td></tr></table><![endif]-->"
    centred = _table(
        f'<tr><td align="center" style="padding:12px 6px">{ghost_open}{column}{ghost_close}'
        "</td></tr>"
    )
    return (
        "<!doctype html>\n"
        '<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{esc(r.subject())}</title></head>"
        f'<body style="margin:0;padding:0;background:{PAGE_BG}">{centred}</body></html>\n'
    )
