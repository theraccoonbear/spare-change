from __future__ import annotations

from pathlib import Path

import pytest

from spare_change.config import ConfigError, load_config, parse_config

ROOT = Path(__file__).resolve().parent.parent


def test_committed_config_loads():
    cfg = load_config(ROOT / "config.toml", env={})
    assert cfg.dispatcher.agent_name == "spare-change"
    assert cfg.dispatcher.dry_run is True
    assert cfg.autonomy.mode == "comment"
    assert [r.name for r in cfg.repos_by_priority()] == [
        "theraccoonbear/exprforge",
        "theraccoonbear/FunBunRun",
        "theraccoonbear/Simcockify",
        "theraccoonbear/spare-change",
        "theraccoonbear/Super-Spaceguy-Shooter",
    ]
    ssg = cfg.repo("theraccoonbear/super-spaceguy-shooter")
    assert ssg is not None
    assert ssg.max_mode == "triage"
    assert "BASIC" in ssg.notes
    assert ssg.mode == "triage"
    assert cfg.effective_mode(ssg) == "triage"
    others = [r for r in cfg.repos if r is not ssg]
    assert all(r.mode == "comment" and cfg.effective_mode(r) == "comment" for r in others)


def test_defaults_match_documented_schema():
    cfg = parse_config({})
    b = cfg.budget
    assert (b.start_after_window_elapsed, b.start_below_window_used, b.stop_at_window_used) == (
        90,
        80,
        95,
    )
    assert (b.weekly_pace_margin, b.weekly_ceiling, b.max_run_minutes) == (0.30, 70, 120)
    assert b.max_data_age_minutes == 30
    assert cfg.dispatcher.interval_seconds == 300
    assert cfg.schedule.timezone == "America/Chicago"
    assert cfg.method.model == "sonnet"


def test_repo_mode_exceeds_max_mode():
    with pytest.raises(ConfigError) as exc:
        parse_config({"repos": [{"name": "o/r", "mode": "draft-pr", "max_mode": "comment"}]})
    assert "repo o/r: mode 'draft-pr' exceeds its max_mode 'comment'" in str(exc.value)


def test_global_mode_is_a_ceiling_not_capped_by_max_mode():
    cfg = parse_config(
        {
            "autonomy": {"mode": "draft-pr"},
            "repos": [
                {"name": "o/r", "max_mode": "triage"},
                {"name": "o/c", "mode": "comment", "max_mode": "comment"},
            ],
        }
    )
    assert cfg.effective_mode("o/r") == "triage"
    assert cfg.effective_mode("o/c") == "comment"


def test_effective_mode_is_minimum():
    cfg = parse_config(
        {
            "autonomy": {"mode": "draft-pr"},
            "repos": [
                {"name": "o/a", "mode": "comment"},
                {"name": "o/b", "mode": "draft-pr"},
            ],
        }
    )
    assert cfg.effective_mode("o/a") == "comment"
    assert cfg.effective_mode("o/b") == "draft-pr"
    assert cfg.effective_mode("o/unknown") == "triage"
    cfg = parse_config(
        {"autonomy": {"mode": "triage"}, "repos": [{"name": "o/b", "mode": "draft-pr"}]}
    )
    assert cfg.effective_mode("o/b") == "triage"


@pytest.mark.parametrize(
    "data,fragment",
    [
        ({"schedule": {"timezone": "Mars/Base"}}, "unknown timezone"),
        ({"schedule": {"active_hours": ["9-17"]}}, "HH:MM"),
        ({"schedule": {"active_hours": ["25:00-26:00"]}}, "HH:MM"),
        ({"schedule": {"pause_until": "next tuesday"}}, "pause_until"),
        ({"budget": {"start_below_window_used": 96}}, "must not exceed"),
        ({"budget": {"weekly_pace_margin": 1.5}}, "budget.weekly_pace_margin"),
        ({"budget": {"start_after_window_elapsed": "abc"}}, "budget.start_after_window_elapsed"),
        ({"dispatcher": {"agent_name": ""}}, "agent_name"),
        ({"dispatcher": {"interval_seconds": 0}}, "interval_seconds"),
        ({"autonomy": {"mode": "yolo"}}, "autonomy.mode"),
        ({"bogus": {}}, "bogus"),
        ({"budget": {"typo_key": 1}}, "typo_key"),
        ({"repos": [{"name": "noslash"}]}, "owner/repo"),
        ({"repos": [{"name": "o/r"}, {"name": "O/R"}]}, "more than once"),
    ],
)
def test_invalid(data, fragment):
    with pytest.raises(ConfigError) as exc:
        parse_config(data)
    assert fragment in str(exc.value)


def test_pause_until_forms():
    cfg = parse_config({"schedule": {"pause_until": "2026-12-24", "timezone": "UTC"}})
    assert cfg.schedule.pause_until_ts() == 1798070400.0
    cfg = parse_config({"schedule": {"pause_until": "2026-12-24T08:00", "timezone": "UTC"}})
    assert cfg.schedule.pause_until_ts() == 1798070400.0 + 8 * 3600
    assert parse_config({}).schedule.pause_until_ts() is None


def test_dry_run_env_override(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("[dispatcher]\ndry_run = true\n")
    assert load_config(p, env={"DRY_RUN": "false"}).dispatcher.dry_run is False
    assert load_config(p, env={"DRY_RUN": ""}).dispatcher.dry_run is True
    with pytest.raises(ConfigError, match="DRY_RUN must be true or false"):
        load_config(p, env={"DRY_RUN": "maybe"})


def test_missing_and_unparsable(tmp_path):
    with pytest.raises(ConfigError, match="cannot read config"):
        load_config(tmp_path / "nope.toml", env={})
    p = tmp_path / "bad.toml"
    p.write_text("[dispatcher\n")
    with pytest.raises(ConfigError, match="cannot parse config"):
        load_config(p, env={})


def test_env_path_override(tmp_path, monkeypatch):
    p = tmp_path / "x.toml"
    p.write_text('[dispatcher]\nagent_name = "other"\n')
    monkeypatch.setenv("SPARE_CHANGE_CONFIG", str(p))
    assert load_config(env={}).dispatcher.agent_name == "other"
