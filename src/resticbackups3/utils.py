"""Small text helpers shared by several modules. No rbs3 imports, so anything can use them."""

from __future__ import annotations

import re
from collections.abc import Iterable

_INT_RE = re.compile(r"-?[0-9]+")


def parse_int(text: str) -> int | None:
    """`text` as a whole number, or None. ASCII digits only, with an optional leading `-`.

    `str.isdigit()` is not enough: it accepts '²', which int() rejects, and Arabic-Indic
    digits, which int() accepts but restic and SMTP servers would not.
    """
    return int(text) if _INT_RE.fullmatch(text) else None


def split_list(text: str) -> list[str]:
    """Split a comma-separated list, dropping spaces around items and empty items."""
    return [item for item in (part.strip() for part in text.split(",")) if item]


def bullet_list(title: str, items: Iterable[str]) -> str:
    """`title:` followed by one indented `- item` line per item."""
    return title + ":" + "".join(f"\n  - {item}" for item in items)


def join_under(base: str, rel: str) -> str:
    """`rel` (a path or pattern) under `base`: `/srv/a/` + `x` -> `/srv/a/x`."""
    return f"{base.rstrip('/')}/{rel}"


def columns(cells: list[list[str]]) -> list[str]:
    """Rows of cells as lines, each column as wide as its widest cell."""
    widths = [max(len(row[i]) for row in cells) for i in range(len(cells[0]))]
    return [
        "  ".join(c.ljust(w) for c, w in zip(row, widths, strict=True)).rstrip() for row in cells
    ]
