"""Pinned values and exact boundaries of the decision maths (decide.py).

Each test fixes a number or a boundary that a looser assertion would let
drift: the weekly-rollover projection, the rounding of the metrics, the
open_window_hours end, and every threshold at exactly its configured value.
Readings are built from Window directly so no parsing rounds the inputs."""

from __future__ import annotations

import math
from datetime import UTC, datetime

import pytest

from spare_change.config import parse_config
from spare_change.decide import (
    KEEP,
    START,
    STOP,
    RunInfo,
    decide,
    decide_schedule_only,
    effective_cap,
    in_active_hours,
    is_paused,
    open_window_end,
    run_cap_until,
    weekly_pace_line,
)
from spare_change.usage import Reading, Window

H = 3600
FIVE = 5 * H
WEEK = 7 * 24 * H


def at(day: int, hh: int, mm: int = 0, ss: int = 0) -> float:
    """Epoch seconds for 2026-12-DAY HH:MM:SS UTC."""
    return datetime(2026, 12, day, hh, mm, ss, tzinfo=UTC).timestamp()


NOW = at(5, 12)


def cfg(**sections):
    sections.setdefault("schedule", {}).setdefault("timezone", "UTC")
    return parse_config(sections)


def rd(
    now: float = NOW,
    *,
    u5: float = 10.0,
    open5: float = 600.0,
    uw: float = 10.0,
    week_open: float = WEEK / 2,
    age: float | None = 0.0,
    stale: bool = False,
    overage: bool = False,
) -> Reading:
    """A reading at `now`: the 5h window resets in open5 seconds, the weekly
    one in week_open seconds (default: half the week elapsed). With the
    defaults decide() returns START start_ok."""
    return Reading(
        now=None,
        updated_at=None if age is None else now - age,
        is_stale=stale,
        five_hour=Window(u5, 0.0, 0.0, now + open5, FIVE, overage),
        seven_day=Window(uw, 0.0, 0.0, now + week_open, WEEK, False),
    )


def test_defaults_start():
    d = decide(rd(), cfg(), NOW)
    assert (d.decision, d.reasons) == (START, ["start_ok"])


# --- metrics ---------------------------------------------------------------------------


def test_metrics_pinned():
    d = decide(rd(u5=10.44, uw=10.44, age=125.7), cfg(), NOW)
    assert d.metrics == {
        "el5": 96.7,  # 100 * (18000 - 600) / 18000 = 96.666...
        "u5": 10.4,
        "open": 600,
        "elw": 50.0,
        "uw": 10.4,
        "age": 125,
        "fresh": True,
        "src": "mngr",
    }


def test_metrics_without_updated_at():
    d = decide(rd(age=None), cfg(), NOW)
    assert d.metrics["age"] is None
    assert d.metrics["fresh"] is False
    assert "stale_data" in d.reasons


def test_age_one_second_over_the_limit_is_stale():
    d = decide(rd(age=30 * 60 + 1), cfg(), NOW)
    assert d.metrics["fresh"] is False
    assert d.reasons == ["stale_projected", "stale_data"]


# --- weekly rollover --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("week_open", "elw"),
    [
        (-WEEK / 2, 50.0),  # rolled over once, half a week ago
        (-2 * H, 1.2),  # 100 * 2h / week = 1.19
        (-2 * WEEK - 2 * H, 1.2),  # rolled over three times
        (0.0, 0.0),  # the reset is exactly now: a new week starts now
    ],
)
def test_stale_weekly_rollover_elw(week_open, elw):
    d = decide(rd(age=3 * H, uw=69.0, week_open=week_open), cfg(), NOW)
    assert d.metrics["elw"] == elw
    assert d.metrics["uw"] == 0.0


def test_fresh_reading_does_not_roll_the_week_over():
    # A fresh reading's weekly values are taken as they are.
    d = decide(rd(uw=69.0, week_open=0.0), cfg(), NOW)
    assert (d.metrics["elw"], d.metrics["uw"]) == (100.0, 69.0)


# --- thresholds at exactly their value ----------------------------------------------------


def test_window_elapsed_exactly_at_start_after_is_not_near_reset():
    # open5 = 1800 s of 18000: el5 is exactly 90.
    d = decide(rd(open5=1800), cfg(), NOW)
    assert d.metrics["el5"] == 90.0
    assert (d.decision, d.reasons) == (STOP, ["window_not_near_reset"])
    d = decide(rd(open5=1799), cfg(), NOW)
    assert (d.decision, d.reasons) == (START, ["start_ok"])


def test_used_exactly_at_start_below_blocks():
    assert decide(rd(u5=80.0), cfg(), NOW).reasons == ["window_used_high"]
    assert decide(rd(u5=79.9), cfg(), NOW).decision == START


def test_used_exactly_at_stop_at_stops():
    d = decide(rd(u5=95.0), cfg(), NOW)
    assert (d.decision, d.reasons) == (STOP, ["window_used_cap"])
    d = decide(rd(u5=94.9), cfg(), NOW, RunInfo(running=True, started_at=NOW - 60))
    assert (d.decision, d.reasons) == (KEEP, ["window_used_high"])


def test_weekly_ceiling_exactly():
    # elw 100 so the pace rules cannot fire: uw = 70 blocks, above 70 stops.
    d = decide(rd(uw=70.0, week_open=1.0), cfg(), NOW)
    assert (d.decision, d.reasons) == (KEEP, ["weekly_ceiling"])
    d = decide(rd(uw=70.1, week_open=1.0), cfg(), NOW)
    assert (d.decision, d.reasons) == (STOP, ["weekly_ceiling"])


def test_weekly_pace_line_pinned():
    assert weekly_pace_line(50.0, 0.3) == 42.5
    assert weekly_pace_line(100.0, 0.3) == 100.0
    # uw exactly on the line is not under it.
    assert decide(rd(uw=42.5), cfg(), NOW).reasons == ["weekly_pace_margin"]
    assert decide(rd(uw=42.4), cfg(), NOW).decision == START


def test_reset_imminent_threshold_seconds():
    # interval 300 + margin 60: a running agent stops at 360 s, not at 361 s.
    run = RunInfo(running=True, started_at=NOW - 60)
    assert decide(rd(open5=360), cfg(), NOW, run).reasons == ["reset_imminent"]
    assert decide(rd(open5=361), cfg(), NOW, run).decision == START
    assert decide(rd(open5=0.5), cfg(), NOW, run).reasons == ["reset_imminent"]
    # At the reset itself only window_reset applies.
    assert decide(rd(open5=0), cfg(), NOW, run).reasons == ["window_reset"]


def test_reset_too_close_threshold_seconds():
    assert decide(rd(open5=300), cfg(), NOW).decision == START
    assert decide(rd(open5=299.5), cfg(), NOW).reasons == ["reset_too_close"]
    # Half a second before the reset the window is still open.
    assert decide(rd(open5=0.5), cfg(), NOW).reasons == ["reset_too_close"]


def test_window_reset_exactly_at_zero():
    d = decide(rd(open5=0, u5=96.0), cfg(), NOW)
    assert (d.decision, d.reasons) == (STOP, ["window_reset"])
    d = decide(rd(open5=0.5, u5=96.0), cfg(), NOW)
    assert (d.decision, d.reasons) == (STOP, ["window_used_cap"])


def test_stale_window_unknown_exactly_at_zero():
    # Outside open window hours a stale reading whose window resets exactly
    # now says nothing about the current window.
    d = decide(rd(open5=0, age=3 * H), cfg(), NOW)
    assert (d.decision, d.reasons) == (KEEP, ["window_unknown", "stale_data"])
    d = decide(rd(open5=0.5, age=3 * H), cfg(), NOW)
    assert (d.decision, d.reasons) == (KEEP, ["reset_too_close", "stale_data"])


def test_run_time_cap_exactly_at_max_run_minutes():
    c = cfg(budget={"max_run_minutes": 30})
    young = RunInfo(running=True, started_at=NOW - 30 * 60)
    assert decide(rd(), c, NOW, young).decision == START
    old = RunInfo(running=True, started_at=NOW - 30 * 60 - 1)
    assert decide(rd(), c, NOW, old).reasons == ["run_time_cap"]


def test_probe_timeout_exactly_at_probe_minutes():
    stale = rd(age=3 * H)
    run = RunInfo(running=True, started_at=NOW - 600, probe=True)
    d = decide(stale, cfg(), NOW, run)
    assert (d.decision, d.reasons, d.probe) == (KEEP, ["probe_running", "stale_data"], True)
    assert d.metrics["open"] == 600
    run = RunInfo(running=True, started_at=NOW - 601, probe=True)
    d = decide(stale, cfg(), NOW, run)
    assert (d.decision, d.reasons) == (STOP, ["probe_timeout", "stale_data"])


def test_probe_flag_of_a_stopped_run_starts_a_new_probe():
    # run.json can still say probe after the agent stopped on its own.
    d = decide(rd(age=3 * H), cfg(), NOW, RunInfo(running=False, probe=True))
    assert (d.decision, d.reasons, d.probe) == (START, ["stale_projected", "stale_data"], True)


def test_cooldown_ends_exactly_at_cap_until():
    run = RunInfo(cap_until=NOW, cap_run_started_at=NOW - FIVE + 600)
    assert decide(rd(), cfg(), NOW, run).decision == START
    assert decide(rd(), cfg(), NOW - 1, run).reasons == ["run_time_cap"]


def test_paused_until_exactly():
    c = cfg(schedule={"pause_until": "2026-12-05T12:00:00"})
    assert not is_paused(c, NOW)
    assert is_paused(c, NOW - 1)


def test_whole_day_active_hours():
    c = cfg(schedule={"active_hours": ["06:00-06:00"]})
    assert in_active_hours(c, at(5, 3))
    assert in_active_hours(c, at(5, 18))


# --- run_cap_until boundaries -----------------------------------------------------------------


def test_run_cap_until_ignores_a_reset_at_the_start():
    # A window that resets exactly when the run starts is not the run's.
    assert run_cap_until(NOW, FIVE, [NOW]) == NOW + FIVE


def test_run_cap_until_slack_boundary():
    # A window that opened exactly WINDOW_OPEN_SLACK_SECONDS after the start
    # is the run's own; one second later it is a later window.
    assert run_cap_until(NOW, FIVE, [NOW + 120 + FIVE]) == NOW + FIVE
    assert run_cap_until(NOW, FIVE, [NOW + 121 + FIVE]) == NOW + 121


# --- effective_cap: a later reading of the run's window -------------------------------------


def test_cooldown_ends_at_the_reset_a_later_reading_reveals():
    # The window known before the run reset at 21:00 (last reading 20:31). A
    # window was then opened at 21:30 by use the dispatcher does not see.
    # Inside open window hours the agent started at 22:00 on that unknown
    # window and was capped at 22:31 while the newest reading was still the
    # 20:31 one, so the stop could only record the nominal bound, start + 5h
    # (03:00). A reading recorded at 02:00 shows the run's window resetting
    # at 02:30: from then on the agent may start again instead of waiting
    # until 03:00.
    c = cfg(schedule={"open_window_hours": ["22:00-07:00"]}, budget={"max_run_minutes": 30})
    started = at(5, 22)
    old_reset = at(5, 21)
    stop_at = at(5, 22, 31)
    at_stop = rd(stop_at, open5=old_reset - stop_at, age=2 * H)
    cap_until = run_cap_until(started, FIVE, [old_reset, at_stop.five_hour.resets_at])
    assert cap_until == at(6, 3)
    run = RunInfo(cap_until=cap_until, cap_run_started_at=started)

    t = at(6, 2, 45)
    later = rd(t, open5=at(6, 2, 30) - t, age=45 * 60)
    assert effective_cap(run, later) == at(6, 2, 30)
    d = decide(later, c, t, run)
    assert (d.decision, d.reasons) == (START, ["open_window_hours", "stale_data"])
    # Without that reading the nominal bound still holds.
    d = decide(rd(t, open5=old_reset - t, age=6 * H + 14 * 60), c, t, run)
    assert (d.decision, d.reasons) == (KEEP, ["run_time_cap", "open_window_hours", "stale_data"])


def test_effective_cap_without_a_reading_or_a_start():
    run = RunInfo(cap_until=NOW + H, cap_run_started_at=NOW - H)
    assert effective_cap(run, None) == NOW + H
    assert effective_cap(RunInfo(cap_until=NOW + H), rd()) == NOW + H
    assert effective_cap(RunInfo(cap_run_started_at=NOW - H), rd()) is None


# --- open window hours ---------------------------------------------------------------------------


def ow(*ranges: str):
    return cfg(schedule={"open_window_hours": list(ranges)})


@pytest.mark.parametrize(
    ("ranges", "now", "end"),
    [
        (["01:00-05:00"], at(6, 1), at(6, 5)),  # at the start of a same-day range
        (["01:00-05:00"], at(6, 5), None),  # at its end
        (["22:00-07:00"], at(5, 22), at(6, 7)),  # at the start of an overnight range
        (["22:00-07:00"], at(6, 7), None),  # at its end
        (["01:00-02:00", "03:00-05:00"], at(6, 4), at(6, 5)),  # the second range holds now
        (["22:00-02:00", "03:00-05:00"], at(6, 4), at(6, 5)),  # after an overnight miss
        # Overlapping ranges: the latest end, whatever the order.
        (["23:00-05:00", "22:00-03:00"], at(5, 23, 30), at(6, 5)),
        (["22:00-03:00", "23:00-05:00"], at(5, 23, 30), at(6, 5)),
        (["01:00-06:00", "02:00-04:00"], at(6, 3), at(6, 6)),
        # A whole-day range wins over any other.
        (["22:00-07:00", "12:00-12:00"], at(5, 23), math.inf),
        (["12:00-12:00"], at(5, 9), math.inf),
    ],
)
def test_open_window_end_cases(ranges, now, end):
    assert open_window_end(ow(*ranges), now) == end


def test_unknown_window_at_exactly_zero_inside_open_hours():
    c = ow("22:00-07:00")
    t = at(6, 2)
    d = decide(rd(t, open5=0), c, t)
    assert (d.decision, d.reasons) == (START, ["open_window_hours"])
    assert d.metrics["open"] == 0 and d.metrics["fresh"] is True


def test_known_window_just_open_inside_open_hours():
    # Half a second before the reset the window is known: too close to
    # start, with the near-reset gate waived (it resets inside the hours).
    c = ow("22:00-07:00")
    t = at(6, 2)
    d = decide(rd(t, open5=0.5), c, t)
    assert (d.decision, d.reasons) == (KEEP, ["reset_too_close", "open_window_hours"])


def test_gate_waived_for_a_window_resetting_exactly_at_the_open_end():
    c = ow("22:00-07:00")
    t = at(6, 3)
    d = decide(rd(t, open5=4 * H), c, t)  # resets at 07:00, the end of the hours
    assert (d.decision, d.reasons) == (START, ["start_ok", "open_window_hours"])
    d = decide(rd(t, open5=4 * H + 1), c, t)
    assert (d.decision, d.reasons) == (STOP, ["window_not_near_reset"])


# --- schedule only ------------------------------------------------------------------------------


SCHED = {"active_hours": ["08:00-20:00"]}
SCHED_METRICS = {"src": "none", "fresh": False}


def test_schedule_only_young_run_stays_up():
    c = cfg(schedule=SCHED, budget={"max_run_minutes": 30})
    d = decide_schedule_only(c, NOW, RunInfo(running=True, started_at=NOW - 600))
    assert (d.decision, d.reasons, d.metrics) == (START, ["schedule_only"], SCHED_METRICS)


def test_schedule_only_run_time_cap_exactly():
    c = cfg(schedule=SCHED, budget={"max_run_minutes": 30})
    d = decide_schedule_only(c, NOW, RunInfo(running=True, started_at=NOW - 1800))
    assert d.decision == START
    d = decide_schedule_only(c, NOW, RunInfo(running=True, started_at=NOW - 1801))
    assert (d.decision, d.reasons, d.metrics) == (
        STOP,
        ["run_time_cap", "schedule_only"],
        SCHED_METRICS,
    )


def test_schedule_only_old_start_of_a_stopped_run_is_ignored():
    # run.json still holding an old started_at does not cap a stopped agent.
    c = cfg(schedule=SCHED, budget={"max_run_minutes": 30})
    d = decide_schedule_only(c, NOW, RunInfo(running=False, started_at=NOW - 10 * H))
    assert d.decision == START


def test_schedule_only_no_schedule_metrics():
    d = decide_schedule_only(cfg(), NOW)
    assert (d.decision, d.reasons, d.metrics) == (
        KEEP,
        ["no_schedule", "schedule_only"],
        SCHED_METRICS,
    )


def test_schedule_only_cooldown_exactly():
    c = cfg(schedule=SCHED)
    run = RunInfo(cap_until=NOW, cap_run_started_at=NOW - FIVE)
    assert decide_schedule_only(c, NOW, run).decision == START
    d = decide_schedule_only(c, NOW - 1, run)
    assert (d.decision, d.reasons, d.metrics) == (
        KEEP,
        ["run_time_cap", "schedule_only"],
        SCHED_METRICS,
    )
