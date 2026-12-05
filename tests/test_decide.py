"""Decision rules beyond the original handoff math, including stale data."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from spare_change.config import parse_config
from spare_change.decide import KEEP, NODATA, START, STOP, RunInfo, decide, weekly_pace_line
from spare_change.usage import UsageError, parse_usage

FX = Path(__file__).resolve().parent / "fixtures"
NOW = 1_796_400_000.0
H = 3600


def cfg(**sections):
    return parse_config(sections)


def reading(
    *,
    now=NOW,
    age=0,
    is_stale=False,
    u5=10.0,
    open5=600,
    uw=10.0,
    elw=50.0,
    overage=False,
    week_open=None,
):
    """A claude reading with resets_at set so projection is exercised."""
    five_len, week_len = 5 * H, 7 * 24 * H
    week_open = week_len * (1 - elw / 100) if week_open is None else week_open
    doc = {
        "now": now,
        "sources": [
            {
                "source": "claude",
                "updated_at": now - age,
                "is_stale": is_stale,
                "five_hour": {
                    "used_percentage": u5,
                    "resets_at": now + open5,
                    "window_seconds": five_len,
                    "is_using_overage": overage,
                },
                "seven_day": {
                    "used_percentage": uw,
                    "resets_at": now + week_open,
                    "window_seconds": week_len,
                    "is_using_overage": None,
                },
            }
        ],
    }
    return parse_usage(json.dumps(doc))


def test_fresh_start():
    d = decide(reading(), cfg(), NOW)
    assert d.decision == START
    assert d.reasons == ["start_ok"]
    assert d.metrics["fresh"] is True
    assert d.metrics["src"] == "mngr"


def test_nodata():
    assert decide(None, cfg(), NOW).decision == NODATA
    assert decide(None, cfg(), NOW).reasons == ["nodata"]


def test_projection_from_resets_at():
    d = decide(reading(open5=1800), cfg(), NOW)
    assert d.metrics["el5"] == 90.0
    assert d.metrics["open"] == 1800
    assert "window_not_near_reset" in d.reasons


def test_overage_stops_and_never_starts():
    d = decide(reading(overage=True), cfg(), NOW)
    assert d.decision == STOP
    assert "overage" in d.reasons


def test_window_used_cap_mid_window():
    d = decide(reading(u5=95), cfg(), NOW)
    assert d.decision == STOP
    assert "window_used_cap" in d.reasons
    d = decide(reading(u5=94.9), cfg(), NOW)
    assert d.decision == KEEP
    assert d.reasons == ["window_used_high"]


def test_weekly_ceiling_blocks_start_at_and_stops_above():
    c = cfg(budget={"weekly_pace_margin": 0})
    d = decide(reading(uw=70, elw=90), c, NOW)
    assert d.decision == KEEP
    assert "weekly_ceiling" in d.reasons
    d = decide(reading(uw=70.1, elw=90), c, NOW)
    assert d.decision == STOP
    assert "weekly_ceiling" in d.reasons


def test_weekly_ahead_of_pace():
    d = decide(reading(uw=51, elw=50), cfg(), NOW)
    assert d.decision == STOP
    assert "weekly_ahead_of_pace" in d.reasons


def test_weekly_pace_margin_keep():
    line = weekly_pace_line(50, 0.30)
    d = decide(reading(uw=line, elw=50), cfg(), NOW)
    assert d.decision == KEEP
    assert d.reasons == ["weekly_pace_margin"]


def test_paused_until_date():
    c = cfg(schedule={"pause_until": "2099-01-01"})
    d = decide(reading(), c, NOW)
    assert d.decision == STOP
    assert "paused" in d.reasons
    c = cfg(schedule={"pause_until": "2020-01-01T08:00"})
    assert decide(reading(), c, NOW).decision == START


def _at(hhmm: str, tz="America/Chicago") -> float:
    h, m = map(int, hhmm.split(":"))
    return datetime(2026, 12, 4, h, m, tzinfo=ZoneInfo(tz)).timestamp()


@pytest.mark.parametrize(
    "hours,clock,inside",
    [
        (["09:00-17:00"], "08:59", False),
        (["09:00-17:00"], "09:00", True),
        (["09:00-17:00"], "17:00", False),
        (["22:00-06:00"], "23:30", True),
        (["22:00-06:00"], "05:59", True),
        (["22:00-06:00"], "12:00", False),
        (["01:00-02:00", "20:00-21:00"], "20:30", True),
        ([], "03:00", True),
    ],
)
def test_active_hours(hours, clock, inside):
    c = cfg(schedule={"active_hours": hours})
    now = _at(clock)
    d = decide(reading(now=now), c, now)
    assert ("outside_active_hours" in d.reasons) is (not inside)


def test_run_time_cap_stops_long_run():
    run = RunInfo(running=True, started_at=NOW - 121 * 60)
    d = decide(reading(), cfg(), NOW, run)
    assert d.decision == STOP
    assert "run_time_cap" in d.reasons
    run = RunInfo(running=True, started_at=NOW - 119 * 60)
    assert decide(reading(), cfg(), NOW, run).decision == START


def test_run_time_cap_cooldown_blocks_restart():
    run = RunInfo(running=False, cap_until=NOW + 300)
    d = decide(reading(), cfg(), NOW, run)
    assert d.decision == KEEP
    assert d.reasons == ["run_time_cap"]


# --- stale data ----------------------------------------------------------------


def test_stale_by_age_window_still_open_starts_as_projected_probe():
    d = decide(reading(age=31 * 60, open5=600), cfg(), NOW)
    assert d.decision == START
    assert d.probe is True
    assert d.reasons == ["stale_projected", "stale_data"]


def test_stale_flag_counts_as_stale():
    d = decide(reading(is_stale=True), cfg(), NOW)
    assert "stale_data" in d.reasons
    assert d.probe is True


def test_age_at_limit_is_fresh():
    d = decide(reading(age=30 * 60), cfg(), NOW)
    assert d.reasons == ["start_ok"]


def test_stale_lower_bounds_still_stop():
    # A stale reading that already breaks a rule breaks it now too.
    d = decide(reading(age=2 * H, uw=60, elw=50), cfg(), NOW)
    assert d.decision == STOP
    assert d.reasons == ["weekly_ahead_of_pace", "stale_data"]


def test_stale_not_near_reset_stops():
    d = decide(reading(age=2 * H, open5=2 * H), cfg(), NOW)
    assert d.decision == STOP
    assert d.reasons == ["window_not_near_reset", "stale_data"]


def test_stale_window_reset_keeps_stopped_agent_stopped():
    # The reading's 5h window reset since; the current window is unknown and a
    # start could open a new one at an arbitrary time.
    d = decide(reading(age=3 * H, open5=-600, u5=90), cfg(), NOW, RunInfo(running=False))
    assert d.decision == KEEP
    assert d.probe is False
    assert d.reasons == ["window_unknown", "stale_data"]


def test_stale_window_reset_never_starts_however_long_stopped():
    for age in (3 * H, 30 * H, 200 * H):
        d = decide(reading(age=age, open5=-600, u5=0), cfg(), NOW)
        assert d.decision == KEEP
        assert d.reasons[0] == "window_unknown"


def test_stale_window_reset_still_applies_weekly_rules():
    d = decide(reading(age=3 * H, open5=-600, uw=60, elw=50), cfg(), NOW)
    assert d.decision == STOP
    assert d.reasons == ["weekly_ahead_of_pace", "stale_data"]


def test_probe_running_keeps_until_timeout():
    # A projected probe (5h window still open) on data that is still stale.
    run = RunInfo(running=True, started_at=NOW - 5 * 60, probe=True)
    d = decide(reading(age=31 * 60, open5=600), cfg(), NOW, run)
    assert d.decision == KEEP
    assert d.reasons == ["probe_running", "stale_data"]
    run = RunInfo(running=True, started_at=NOW - 11 * 60, probe=True)
    d = decide(reading(age=31 * 60, open5=600), cfg(), NOW, run)
    assert d.decision == STOP
    assert d.reasons == ["probe_timeout", "stale_data"]


def test_running_probe_with_reset_stale_window_stops():
    run = RunInfo(running=True, started_at=NOW - 5 * 60, probe=True)
    d = decide(reading(age=3 * H, open5=-600), cfg(), NOW, run)
    assert d.decision == STOP
    assert d.reasons == ["window_reset", "stale_data"]


def test_running_non_probe_with_reset_stale_window_stops():
    run = RunInfo(running=True, started_at=NOW - 30 * 60, probe=False)
    d = decide(reading(age=3 * H, open5=-600), cfg(), NOW, run)
    assert d.decision == STOP
    assert "window_reset" in d.reasons


def test_fresh_window_reset_stops():
    d = decide(reading(open5=-10), cfg(), NOW)
    assert d.decision == STOP
    assert d.reasons == ["window_reset"]


def test_stale_weekly_rollover_projects_new_week():
    # Weekly reset passed since the reading: usage restarts from >= 0.
    d = decide(reading(age=3 * H, uw=69, elw=99, week_open=-H, open5=600), cfg(), NOW)
    assert d.metrics["uw"] == 0.0
    assert d.metrics["elw"] < 1.0
    assert "weekly_ceiling" not in d.reasons


def test_stale_projected_probe_respects_paused():
    c = cfg(schedule={"pause_until": "2099-01-01"})
    d = decide(reading(age=3 * H, open5=600), c, NOW)
    assert d.decision == STOP
    assert "paused" in d.reasons


def test_real_snapshot_shape():
    r = parse_usage((FX / "real-snapshot.json").read_text())
    d = decide(r, cfg(), r.now)
    assert d.decision == STOP
    assert d.reasons == ["window_not_near_reset"]
    later = r.now + H
    d = decide(r, cfg(), later)
    assert d.reasons == ["window_not_near_reset", "stale_data"]


def test_malformed_and_missing_sources():
    with pytest.raises(UsageError):
        parse_usage("{")
    with pytest.raises(UsageError):
        parse_usage('{"now": 1}')
    assert parse_usage('{"sources": []}') is None
