from __future__ import annotations

import pytest

from resticbackups3.utils import bullet_list, parse_int, split_list


@pytest.mark.parametrize(
    ("text", "number"),
    [
        ("0", 0),
        ("587", 587),
        ("-3", -3),
        ("007", 7),
        ("", None),
        ("-", None),
        ("+5", None),
        (" 5", None),
        ("5.0", None),
        ("abc", None),
        ("²", None),  # isdigit() is true for it, int() fails
        ("٥٨٧", None),  # Arabic-Indic 587: int() accepts it, restic would not
    ],
)
def test_parse_int(text: str, number: int | None) -> None:
    assert parse_int(text) == number


@pytest.mark.parametrize(
    ("text", "items"),
    [
        ("", []),
        ("a@b.c", ["a@b.c"]),
        (" a@b.c , d@e.f ", ["a@b.c", "d@e.f"]),
        ("a,,b,", ["a", "b"]),
        (" , ", []),
    ],
)
def test_split_list(text: str, items: list[str]) -> None:
    assert split_list(text) == items


def test_bullet_list() -> None:
    assert bullet_list("not valid", ["one", "two"]) == "not valid:\n  - one\n  - two"
    assert bullet_list("not valid", []) == "not valid:"
