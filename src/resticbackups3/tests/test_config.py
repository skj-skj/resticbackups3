from __future__ import annotations

import tomllib
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from resticbackups3 import config
from resticbackups3.errors import Rbs3Error
from resticbackups3.tests.conftest import FakePrompter

MINIMAL: dict[str, Any] = {"backup": {"sources": ["/srv/data"]}}


def test_defaults() -> None:
    cfg = config.parse(MINIMAL)
    assert cfg.backup.exclude_caches is True
    assert cfg.backup.one_file_system is False
    assert (cfg.retention.keep_daily, cfg.retention.keep_yearly) == (7, 0)
    assert cfg.maintenance.prune_weekday == "sun"
    assert cfg.maintenance.check_subset == "5%"
    assert cfg.freshness_check is None
    assert cfg.report.mail_on == "always"


def _full() -> dict[str, Any]:
    return {
        "backup": {
            "sources": ["/srv/immich/library/", "/etc/app.conf"],
            "exclude": ["thumbs", "*.tmp", 'quote"d'],
            "exclude_caches": False,
            "one_file_system": True,
            "extra_args": ["--read-concurrency", "4"],
        },
        "retention": {"keep_daily": 3, "keep_weekly": 0, "keep_monthly": 0, "keep_yearly": 2},
        "maintenance": {"prune_interval_days": 0, "prune_weekday": "", "check_subset": "2.5%"},
        "freshness_check": {"glob": "/srv/backups/*.sql.gz", "max_age_h": 12.5},
        "report": {"timezone": "UTC", "log_keep_days": 9, "mail_on": "failure"},
        "restore": {"test_include": ["backups", "profile/x"], "max_age_h": 36.5},
    }


def test_render_round_trip() -> None:
    cfg = config.parse(_full())
    assert cfg.backup.sources == ["/srv/immich/library", "/etc/app.conf"]  # trailing / dropped
    text = config.render(cfg, "demo")
    assert "# /etc/resticbackups3/demo/config.toml" in text
    assert asdict(config.parse(tomllib.loads(text))) == asdict(cfg)
    assert all(len(line) <= 110 for line in text.splitlines())


def test_render_minimal_keeps_freshness_example_commented() -> None:
    text = config.render(config.parse(MINIMAL), "demo")
    assert "# [freshness_check]" in text
    assert config.parse(tomllib.loads(text)).freshness_check is None


@pytest.mark.parametrize(
    ("patch", "problem"),
    [
        ({"backup": {"sources": []}}, "at least one path"),
        ({"backup": {"sources": ["relative/dir"]}}, "must be an absolute path"),
        ({"backup": {"sources": "/srv"}}, "must be a list"),
        ({"backup": {"sources": ["/srv"], "exclude_caches": "yes"}}, "true or false"),
        ({"backup": {"sources": ["/srv"], "typo": 1}}, "unknown key backup.typo"),
        ({"retention": {"keep_daily": True}}, "whole number"),
        ({"retention": {"keep_daily": -1}}, "0 or more"),
        (
            {"retention": {"keep_daily": 0, "keep_weekly": 0, "keep_monthly": 0}},
            "at least one keep_*",
        ),
        ({"maintenance": {"prune_weekday": "sunday"}}, "prune_weekday"),
        ({"maintenance": {"check_subset": "5"}}, "check_subset"),
        ({"maintenance": {"check_subset": "0%"}}, "check_subset"),
        ({"maintenance": {"check_subset": "101%"}}, "check_subset"),
        ({"freshness_check": {"glob": "rel/*.gz"}}, "absolute path pattern"),
        ({"freshness_check": {"glob": "/a/*", "max_age_h": 0}}, "above 0"),
        ({"report": {"timezone": "Mars/Base"}}, "unknown timezone"),
        ({"report": {"mail_on": "never"}}, "mail_on"),
        ({"report": {"log_keep_days": 0}}, "log_keep_days"),
        ({"restore": {"test_include": ["/abs"]}}, "relative to a source"),
        ({"restore": {"test_include": ["../up"]}}, "relative to a source"),
        ({"restore": {"max_age_h": -1}}, "restore.max_age_h must be 0 or more"),
        ({"restore": {"max_age_h": "1d"}}, "restore.max_age_h must be a number"),
        ({"extra": {}}, "unknown section [extra]"),
    ],
)
def test_validation(patch: dict[str, Any], problem: str) -> None:
    data = {**MINIMAL, **patch}
    with pytest.raises(config.ConfigError) as e:
        config.parse(data)
    assert any(problem in p for p in e.value.problems), e.value.problems


def test_problems_are_all_reported_at_once() -> None:
    with pytest.raises(config.ConfigError) as e:
        config.parse({"backup": {"sources": []}, "report": {"mail_on": "x"}})
    assert len(e.value.problems) == 2


def test_weekday_is_case_insensitive() -> None:
    cfg = config.parse({**MINIMAL, "maintenance": {"prune_weekday": "Mon"}})
    assert cfg.maintenance.prune_weekday == "mon"


def test_load_file_errors(tmp_path: Path) -> None:
    with pytest.raises(Rbs3Error, match="does not exist"):
        config.load_file(tmp_path / "nope.toml")
    bad = tmp_path / "bad.toml"
    bad.write_text("[backup\n")
    with pytest.raises(Rbs3Error, match="not valid TOML"):
        config.load_file(bad)


def test_warns_about_missing_sources(tmp_path: Path) -> None:
    cfg = config.parse({"backup": {"sources": [str(tmp_path), "/no/such/dir"]}})
    assert config.warnings(cfg) == [
        "backup source /no/such/dir does not exist on this machine (yet)"
    ]


def _interactive_answers(weekday: str = "") -> list[tuple[str, str | bool]]:
    return [
        ("Path to back up", "/srv/a"),
        ("Path to back up", "/srv/b"),
        ("Path to back up", ""),
        ("Exclude pattern", "thumbs"),
        ("Exclude pattern", ""),
        ("CACHEDIR.TAG", True),
        ("one filesystem", False),
        ("daily", ""),
        ("weekly", ""),
        ("monthly", "12"),
        ("yearly", ""),
        ("every N days", ""),
        ("weekday", weekday),
        ("read back", ""),
        ("Timezone", "America/Port-au-Prince"),
        ("log files", ""),
        ("mail on", ""),
        ("restore --test", "backups"),
        ("restore --test", ""),
        ("latest snapshot", "48"),
        ("too old", True),
        ("File pattern", "/srv/a/backups/*.sql.gz"),
        ("hours", "24"),
    ]


def test_build_interactive() -> None:
    p = FakePrompter(_interactive_answers())
    cfg = config.build_interactive(p)
    p.done()
    assert cfg.backup.sources == ["/srv/a", "/srv/b"]
    assert cfg.backup.exclude == ["thumbs"]
    assert cfg.retention.keep_monthly == 12
    assert cfg.maintenance.prune_weekday == "sun"
    assert cfg.report.timezone == "America/Port-au-Prince"  # dashes inside a name are kept
    assert cfg.restore == config.Restore(["backups"], max_age_h=48)
    assert cfg.freshness_check == config.Freshness("/srv/a/backups/*.sql.gz", 24)


def test_build_interactive_dash_means_any_weekday() -> None:
    p = FakePrompter(_interactive_answers(weekday="-"))
    assert config.build_interactive(p).maintenance.prune_weekday == ""


def _with_retry(question: str, wrong: str) -> list[tuple[str, str | bool]]:
    """The normal answers, with a wrong answer to `question` first and then the normal one."""
    answers = _interactive_answers()
    i = next(n for n, (q, _) in enumerate(answers) if q == question)
    return [*answers[:i], (question, wrong), *answers[i:]]


@pytest.mark.parametrize(
    ("question", "wrong"),
    [
        ("weekday", "someday"),
        ("daily", "²"),  # str.isdigit() is true for it, int() is not
        ("daily", "\u0665"),  # an Arabic-Indic 5
        ("read back", "\u0665%"),
        ("Timezone", "Mars/Base"),
        ("Exclude pattern", "[unclosed"),
        ("Path to back up", "relative/path"),
        ("hours", "-1"),
        ("latest snapshot", "-1"),
    ],
)
def test_build_interactive_asks_only_the_wrong_answer_again(question: str, wrong: str) -> None:
    p = FakePrompter(_with_retry(question, wrong))
    cfg = config.build_interactive(p)
    p.done()  # the other questions were asked once
    assert cfg == config.build_interactive(FakePrompter(_interactive_answers()))


def test_build_interactive_needs_one_retention_above_zero() -> None:
    answers = _interactive_answers()
    i = next(n for n, (q, _) in enumerate(answers) if q == "daily")
    zeros = [("daily", "0"), ("weekly", "0"), ("monthly", "0"), ("yearly", "0"), ("yearly", "1")]
    p = FakePrompter([*answers[:i], *zeros, *answers[i + 4 :]])
    cfg = config.build_interactive(p)
    p.done()
    assert (cfg.retention.keep_daily, cfg.retention.keep_yearly) == (0, 1)


def _problems(data: dict[str, Any]) -> list[str]:
    with pytest.raises(config.ConfigError) as exc:
        config.parse(data)
    return exc.value.problems


def test_a_section_that_is_not_a_table_is_reported_once() -> None:
    assert _problems({"backup": 1}).count("[backup] must be a table") == 1
    assert _problems({**MINIMAL, "freshness_check": 5}) == ["[freshness_check] must be a table"]


def test_check_subset_needs_ascii_digits() -> None:
    problems = _problems({**MINIMAL, "maintenance": {"check_subset": "\u0665%"}})
    assert any("check_subset" in p for p in problems)


# What Go's filepath.Match (used by restic) says, checked with go 1.x on 2026-11-29.
@pytest.mark.parametrize(
    ("pattern", "bad"),
    [
        ("[", True),
        ("a[b", True),
        ("[]a]", True),
        ("[^]", True),
        ("[]", True),
        ("[a-]", True),
        ("[a-", True),
        ("[-a]", True),
        ("a\\", True),
        ("ok/[x", True),  # restic matches each / part on its own
        ("*.tmp", False),
        ("[abc]", False),
        ("[z-a]", False),
        ("\\[", False),
        ("[\\]]", False),
        ("**/x", False),
        ("[!a]", False),
        ("a]b", False),
    ],
)
def test_exclude_patterns_like_restic(pattern: str, bad: bool) -> None:
    data = {"backup": {"sources": ["/srv"], "exclude": [pattern]}}
    if bad:
        assert any("not a valid pattern" in p for p in _problems(data))
    else:
        assert config.parse(data).backup.exclude == [pattern]


def test_sources_are_cleaned_and_deduplicated() -> None:
    cfg = config.parse({"backup": {"sources": ["/a", "/a/", "//b", "/c//d/"]}})
    assert cfg.backup.sources == ["/a", "/b", "/c/d"]


def test_load_file_accepts_a_bom(tmp_path: Path) -> None:
    f = tmp_path / "c.toml"
    f.write_bytes(b'\xef\xbb\xbf[backup]\nsources = ["/srv"]\n')
    assert config.load_file(f).backup.sources == ["/srv"]


def test_build_interactive_from_current_can_replace_a_list() -> None:
    current = config.build_interactive(FakePrompter(_interactive_answers()))
    p = FakePrompter(
        [
            ("Keep the paths to back up: /srv/a, /srv/b?", False),
            ("Path to back up", "/srv/c"),
            ("Path to back up", ""),
            ("Keep the exclude patterns: thumbs?", True),
            *_rest_with_enter(current),
        ]
    )
    cfg = config.build_interactive(p, current)
    p.done()
    assert cfg.backup.sources == ["/srv/c"]
    cfg.backup.sources = current.backup.sources
    assert cfg == current


def _rest_with_enter(current: config.Config) -> list[tuple[str, str | bool]]:
    """Enter for every question after the exclude patterns; yes/no as `current` has it."""
    return [
        ("CACHEDIR", current.backup.exclude_caches),
        ("one filesystem", current.backup.one_file_system),
        *[(k, "") for k in ("daily", "weekly", "monthly", "yearly")],
        *[(k, "") for k in ("every N days", "weekday", "read back", "Timezone", "log files")],
        ("Send mail on", ""),
        ("Keep the restore test paths", True),
        ("latest snapshot", ""),
        ("too old", True),
        ("File pattern", ""),
        ("hours", ""),
    ]


@pytest.mark.parametrize(
    ("interval", "weekday", "text"),
    [
        (7, "sun", "on sun, at least 7 day(s) apart"),
        (3, "", "on any day, at least 3 day(s) apart"),
        (0, "sun", "every run on sun"),
        (0, "", "every run"),
    ],
)
def test_prune_rule(interval: int, weekday: str, text: str) -> None:
    assert config.prune_rule(config.Maintenance(interval, weekday)) == text


EXAMPLES = Path(__file__).resolve().parents[3] / "examples"


@pytest.mark.skipif(not EXAMPLES.is_dir(), reason="examples/ is only in a source checkout")
@pytest.mark.parametrize("name", ["immich.toml"])
def test_examples_load(name: str) -> None:
    cfg = config.load_file(EXAMPLES / name)
    assert config.parse(tomllib.loads(config.render(cfg, "p"))) == cfg
