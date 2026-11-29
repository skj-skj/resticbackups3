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
        "restore": {"test_include": ["backups", "profile/x"]},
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
    assert cfg.restore.test_include == ["backups"]
    assert cfg.freshness_check == config.Freshness("/srv/a/backups/*.sql.gz", 24)


def test_build_interactive_dash_means_any_weekday() -> None:
    p = FakePrompter(_interactive_answers(weekday="-"))
    assert config.build_interactive(p).maintenance.prune_weekday == ""


def test_build_interactive_asks_again_after_a_mistake() -> None:
    wrong = _interactive_answers(weekday="someday")
    p = FakePrompter([*wrong, ("again", True), *_interactive_answers()])
    cfg = config.build_interactive(p)
    p.done()
    assert cfg.maintenance.prune_weekday == "sun"
