"""schedule.open_window_hours: times in which the agent may open a new 5h
window (rules e-h in decide.py)."""

from __future__ import annotations

import io
import json
import math
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from spare_change import dispatcher
from spare_change.config import ConfigError, parse_config
from spare_change.decide import (
    KEEP,
    START,
    STOP,
    RunInfo,
    decide,
    in_open_window_hours,
    open_window_end,
)
from spare_change.usage import parse_usage

CHI = ZoneInfo("America/Chicago")
WEEK = 7 * 24 * 3600
FIVE = 5 * 3600
OPEN = {"schedule": {"timezone": "America/Chicago", "open_window_hours": ["22:00-07:00"]}}


def local(day: int, hh: int, mm: int = 0) -> float:
    """Epoch seconds for 2026-12-DAY HH:MM in America/Chicago."""
    return datetime(2026, 12, day, hh, mm, tzinfo=CHI).timestamp()


def cfg(extra: dict | None = None, open_hours: bool = True):
    data: dict = json.loads(json.dumps(OPEN)) if open_hours else {}
    for k, v in (extra or {}).items():
        data.setdefault(k, {}).update(v)
    return parse_config(data)


def reading(
    now: float,
    *,
    reset: float,
    u5: float = 10.0,
    age: float = 0,
    uw: float = 10.0,
    elw: float = 50.0,
    overage: bool = False,
):
    doc = {
        "now": now,
        "sources": [
            {
                "source": "claude",
                "updated_at": now - age,
                "is_stale": False,
                "five_hour": {
                    "used_percentage": u5,
                    "resets_at": reset,
                    "window_seconds": FIVE,
                    "is_using_overage": overage,
                },
                "seven_day": {
                    "used_percentage": uw,
                    "resets_at": now + WEEK * (1 - elw / 100),
                    "window_seconds": WEEK,
                },
            }
        ],
    }
    return parse_usage(json.dumps(doc))


def stale_reset(now: float, **kw):
    """A reading taken 3 h ago whose 5h window reset an hour ago."""
    return reading(now, reset=now - 3600, age=3 * 3600, **kw)


# --- hours ----------------------------------------------------------------------------


def test_in_open_window_hours():
    c = cfg()
    assert in_open_window_hours(c, local(5, 22, 0))
    assert in_open_window_hours(c, local(6, 3, 0))
    assert in_open_window_hours(c, local(6, 6, 59))
    assert not in_open_window_hours(c, local(6, 7, 0))
    assert not in_open_window_hours(c, local(5, 15, 55))
    assert not in_open_window_hours(cfg(open_hours=False), local(5, 23, 0))


def test_open_window_end():
    c = cfg()
    assert open_window_end(c, local(5, 23, 0)) == local(6, 7, 0)
    assert open_window_end(c, local(6, 2, 0)) == local(6, 7, 0)
    assert open_window_end(c, local(5, 15, 0)) is None
    day = cfg({"schedule": {"open_window_hours": ["01:00-05:00"]}})
    assert open_window_end(day, local(6, 2, 0)) == local(6, 5, 0)
    whole = cfg({"schedule": {"open_window_hours": ["00:00-00:00"]}})
    assert open_window_end(whole, local(6, 12, 0)) == math.inf


def test_open_window_hours_validated():
    with pytest.raises(ConfigError):
        cfg({"schedule": {"open_window_hours": ["22:00"]}})
    with pytest.raises(ConfigError):
        cfg({"schedule": {"open_window_hours": ["25:00-07:00"]}})
    assert parse_config({}).schedule.open_window_hours == []


def test_repo_config_has_open_window_hours():
    from spare_change.config import load_config
    from test_config import ROOT

    c = load_config(ROOT / "config.toml", env={})
    assert c.schedule.open_window_hours == ["22:00-07:00"]
    assert c.budget.max_run_minutes == 30


# --- rule e: unknown window -----------------------------------------------------------


def test_unknown_window_inside_hours_starts():
    now = local(5, 23, 0)
    d = decide(stale_reset(now), cfg(), now, RunInfo())
    assert d.decision == START
    assert d.reasons == ["open_window_hours", "stale_data"]
    assert d.probe is False


def test_unknown_window_outside_hours_unchanged():
    now = local(5, 15, 0)
    d = decide(stale_reset(now), cfg(), now, RunInfo())
    assert d.decision == KEEP
    assert d.reasons == ["window_unknown", "outside_open_window_hours", "stale_data"]
    d = decide(stale_reset(now), cfg(open_hours=False), now, RunInfo())
    assert d.reasons == ["window_unknown", "stale_data"]
    # A running agent outside the hours is still stopped by window_reset.
    d = decide(stale_reset(now), cfg(), now, RunInfo(running=True, started_at=now - 60))
    assert d.decision == STOP and d.reasons[0] == "window_reset"


def test_fresh_reading_of_reset_window_inside_hours_starts():
    # Fresh (10 min old) but its window reset 5 min ago: still unknown.
    now = local(5, 23, 0)
    r = reading(now, reset=now - 300, age=600)
    d = decide(r, cfg(), now, RunInfo())
    assert d.decision == START
    assert d.reasons == ["open_window_hours"]
    # Outside the hours this is the unchanged window_reset STOP.
    now = local(5, 15, 0)
    d = decide(reading(now, reset=now - 300, age=600), cfg(), now, RunInfo())
    assert d.decision == STOP and d.reasons == ["window_reset"]


def test_unknown_window_running_keeps_running_until_cap():
    now = local(5, 23, 0)
    d = decide(stale_reset(now), cfg(), now, RunInfo(running=True, started_at=now - 600))
    assert d.decision == START  # running: action none
    assert "window_reset" not in d.reasons
    c = cfg({"budget": {"max_run_minutes": 30}})
    d = decide(stale_reset(now), c, now, RunInfo(running=True, started_at=now - 31 * 60))
    assert d.decision == STOP and d.reasons[0] == "run_time_cap"


def test_unknown_window_running_stopped_when_hours_end():
    now = local(6, 7, 5)
    d = decide(stale_reset(now), cfg(), now, RunInfo(running=True, started_at=now - 600))
    assert d.decision == STOP and d.reasons[0] == "window_reset"


def test_unknown_window_respects_weekly_and_overage():
    now = local(5, 23, 0)
    d = decide(stale_reset(now, uw=60, elw=50), cfg(), now, RunInfo())
    assert d.decision == STOP and "weekly_ahead_of_pace" in d.reasons
    d = decide(stale_reset(now, uw=45, elw=50), cfg(), now, RunInfo())
    assert d.decision == KEEP
    assert d.reasons == ["weekly_pace_margin", "open_window_hours", "stale_data"]
    d = decide(stale_reset(now, overage=True), cfg(), now, RunInfo())
    assert d.decision == STOP and d.reasons[0] == "overage"
    d = decide(stale_reset(now), cfg(), now, RunInfo(cap_until=now + 60))
    assert d.decision == KEEP and d.reasons[0] == "run_time_cap"


# --- rule f: known window that resets by the end of the open period -------------------


def test_fresh_new_window_inside_hours_is_used():
    now = local(5, 22, 15)
    r = reading(now, reset=local(6, 3, 5), u5=3)  # opened 22:05, el5 3.3
    d = decide(r, cfg(), now, RunInfo())
    assert d.decision == START
    assert d.reasons == ["start_ok", "open_window_hours"]
    d = decide(r, cfg(), now, RunInfo(running=True, started_at=now - 600))
    assert d.decision == START


def test_fresh_new_window_usage_limits():
    now = local(5, 23, 0)
    reset = local(6, 3, 5)
    d = decide(reading(now, reset=reset, u5=85), cfg(), now, RunInfo())
    assert d.decision == KEEP
    assert d.reasons == ["window_used_high", "open_window_hours"]
    d = decide(reading(now, reset=reset, u5=95), cfg(), now, RunInfo())
    assert d.decision == STOP and d.reasons == ["window_used_cap"]


def test_same_window_outside_hours_keeps_gate():
    # Without open_window_hours the same early-window reading is a STOP.
    now = local(5, 22, 15)
    r = reading(now, reset=local(6, 3, 5), u5=3)
    d = decide(r, cfg(open_hours=False), now, RunInfo())
    assert d.decision == STOP and d.reasons == ["window_not_near_reset"]


def test_reset_imminent_still_applies_inside_hours():
    reset = local(6, 3, 5)
    now = reset - 200
    d = decide(reading(now, reset=reset), cfg(), now, RunInfo(running=True, started_at=now - 60))
    assert d.decision == STOP and d.reasons == ["reset_imminent"]


# --- rule g: known window that reaches past the open period ---------------------------


def test_window_past_open_end_keeps_gate():
    now = local(6, 3, 10)
    r = reading(now, reset=local(6, 8, 5), u5=2)  # resets after 07:00
    d = decide(r, cfg(), now, RunInfo(running=True, started_at=now - 300))
    assert d.decision == STOP and d.reasons == ["window_not_near_reset"]
    # Near its end, the normal rule starts it as by day.
    now = local(6, 7, 40)
    d = decide(reading(now, reset=local(6, 8, 5), u5=20), cfg(), now, RunInfo())
    assert d.decision == START and d.reasons == ["start_ok"]


# --- a night, tick by tick ------------------------------------------------------------


class Model:
    """Quota model: a 5h window opens at the first agent use after a reset;
    mngr reports fresh data only while the agent runs."""

    def __init__(self, reset: float, u5: float):
        self.reset = reset
        self.u5 = u5
        self.last = None  # (updated_at, reset, u5)
        self.state = "STOPPED"
        self.opened: list[float] = []
        self.calls: list[tuple[str, float]] = []
        self.clock = 0.0

    def start(self, name, msg):
        self.state = "RUNNING"
        self.calls.append(("start", self.clock))

    def stop(self, name):
        self.state = "STOPPED"
        self.calls.append(("stop", self.clock))

    def advance(self, t: float) -> None:
        if self.state == "RUNNING":
            if t >= self.reset:
                self.reset, self.u5 = t + FIVE, 0.0
                self.opened.append(t)
            self.u5 += 1.0
            self.last = (t, self.reset, self.u5)

    def usage(self, t: float) -> str:
        updated, reset, u5 = self.last
        doc = {
            "now": t,
            "sources": [
                {
                    "source": "claude",
                    "updated_at": updated,
                    "is_stale": False,
                    "five_hour": {
                        "used_percentage": u5,
                        "resets_at": reset,
                        "window_seconds": FIVE,
                    },
                    "seven_day": {
                        "used_percentage": 14.0,
                        "resets_at": local(9, 3, 0),
                        "window_seconds": WEEK,
                    },
                }
            ],
        }
        return json.dumps(doc)


def test_night_timeline():
    c = cfg({"dispatcher": {"dry_run": False}, "budget": {"max_run_minutes": 30}})
    # The last owner reading: 5h window resetting at 16:30 local, 2% used.
    model = Model(reset=local(5, 16, 30), u5=2.0)
    model.last = (local(5, 11, 47), model.reset, model.u5)
    t = local(5, 15, 40)
    log = []
    while t < local(6, 9, 0):
        model.clock = t
        before = model.state
        res = dispatcher.tick(
            c, model, usage_text=model.usage(t), agent_state=model.state, now=t, out=io.StringIO()
        )
        assert res.ok
        log.append((t, before, res.decision, res.line))
        t += dispatcher.next_sleep(c, res.open5)
        model.advance(t)
    starts = [s for k, s in model.calls if k == "start"]
    # Day: the normal near-reset START before 16:30 and a stop before the reset.
    assert local(5, 16, 3) <= starts[0] < local(5, 16, 30)
    # No window is opened by the agent outside open window hours.
    for opened in model.opened:
        assert in_open_window_hours(c, opened), datetime.fromtimestamp(opened, CHI)
    assert model.opened, "the agent should open a window overnight"
    assert any(local(5, 22, 0) <= s < local(5, 22, 10) for s in starts)
    # Between 16:30 and 22:00 the window is unknown: nothing starts.
    assert not [s for s in starts if local(5, 16, 30) <= s < local(5, 22, 0)]
    # Never running at a tick after a reset outside open window hours.
    for tick_t, before, _d, line in log:
        if not in_open_window_hours(c, tick_t) and "reasons=window_reset" in line:
            assert before == "STOPPED", line
