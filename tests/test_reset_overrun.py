"""No run may continue past a 5h reset: the reset_imminent STOP, the
reset_too_close START block and the adaptive tick sleep.

The first live run started at el5=91.2 before the 17:30:00Z reset. The
dispatcher ticked every 300 s: 17:24:42, 17:29:42 (agent left running, 18 s
before the reset), then 17:35:02, which stopped it on run_time_cap. The agent
had run about five minutes into the new window and opened it.
"""

from __future__ import annotations

import io
import json
from datetime import UTC, datetime

from spare_change import dispatcher
from spare_change.config import parse_config
from spare_change.decide import KEEP, START, STOP, RunInfo, decide
from spare_change.usage import parse_usage

WEEK = 7 * 24 * 3600
RESET = datetime(2026, 12, 5, 17, 30, 0, tzinfo=UTC).timestamp()


def ts(hh: int, mm: int, ss: int = 0) -> float:
    return datetime(2026, 12, 5, hh, mm, ss, tzinfo=UTC).timestamp()


def usage_text(now: float, reset: float = RESET, u5: float = 10.0, age: float = 0) -> str:
    return json.dumps(
        {
            "now": now,
            "sources": [
                {
                    "source": "claude",
                    "updated_at": now - age,
                    "is_stale": False,
                    "five_hour": {
                        "used_percentage": u5,
                        "resets_at": reset,
                        "window_seconds": 18000,
                    },
                    "seven_day": {
                        "used_percentage": 10.0,
                        "resets_at": now + WEEK / 2,
                        "window_seconds": WEEK,
                    },
                }
            ],
        }
    )


def reading(now: float, reset: float = RESET, **kw):
    return parse_usage(usage_text(now, reset, **kw))


def running(started: float) -> RunInfo:
    return RunInfo(running=True, started_at=started)


# --- decide ---------------------------------------------------------------------------


def test_reset_imminent_stops_running_agent():
    cfg = parse_config({})
    now = RESET - 360  # interval 300 + margin 60
    d = decide(reading(now), cfg, now, running(now - 600))
    assert d.decision == STOP
    assert d.reasons == ["reset_imminent"]


def test_reset_imminent_boundary():
    cfg = parse_config({})
    now = RESET - 361
    d = decide(reading(now), cfg, now, running(now - 600))
    assert d.decision == START  # still running is fine; action is none
    assert "reset_imminent" not in d.reasons


def test_reset_imminent_follows_interval_and_margin():
    cfg = parse_config(
        {"dispatcher": {"interval_seconds": 120}, "budget": {"reset_margin_seconds": 30}}
    )
    assert (
        "reset_imminent"
        in decide(reading(RESET - 150), cfg, RESET - 150, running(RESET - 900)).reasons
    )
    assert (
        "reset_imminent"
        not in decide(reading(RESET - 151), cfg, RESET - 151, running(RESET - 900)).reasons
    )


def test_reset_imminent_not_for_stopped_agent():
    cfg = parse_config({})
    now = RESET - 330
    d = decide(reading(now), cfg, now, RunInfo())
    assert "reset_imminent" not in d.reasons
    assert d.decision == START  # 330 s >= min_run_seconds 300


def test_no_start_within_min_run_seconds():
    cfg = parse_config({})
    now = RESET - 299
    d = decide(reading(now), cfg, now, RunInfo())
    assert d.decision == KEEP
    assert d.reasons == ["reset_too_close"]
    now = RESET - 300
    assert decide(reading(now), cfg, now, RunInfo()).decision == START


def test_min_run_seconds_configurable():
    cfg = parse_config({"budget": {"min_run_seconds": 900}})
    now = RESET - 899
    assert decide(reading(now), cfg, now, RunInfo()).reasons == ["reset_too_close"]


def test_budget_defaults():
    b = parse_config({}).budget
    assert b.reset_margin_seconds == 60
    assert b.min_run_seconds == 300


# --- next_sleep -----------------------------------------------------------------------


def test_next_sleep_default_interval():
    cfg = parse_config({})
    assert dispatcher.next_sleep(cfg, 3600) == 300
    assert dispatcher.next_sleep(cfg, None) == 300
    assert dispatcher.next_sleep(None, None) == 300


def test_next_sleep_lands_before_reset():
    cfg = parse_config({})
    # 18 s + 300 s would cross the reset: land 60 s before it instead.
    assert dispatcher.next_sleep(cfg, 318) == 258
    assert dispatcher.next_sleep(cfg, 200) == 140


def test_next_sleep_floor_and_after_reset():
    cfg = parse_config({})
    assert dispatcher.next_sleep(cfg, 70) == 15
    assert dispatcher.next_sleep(cfg, 5) == 15
    # A reading whose window has reset gives no reset to aim at.
    assert dispatcher.next_sleep(cfg, 0) == 300
    assert dispatcher.next_sleep(cfg, -500) == 300


# --- timeline -------------------------------------------------------------------------


class FakeAgent:
    """mngr stand-in whose state follows start and stop."""

    def __init__(self, state: str = "STOPPED"):
        self.state = state
        self.calls: list[tuple[str, float]] = []
        self.clock = 0.0

    def start(self, name, msg):
        self.state = "RUNNING"
        self.calls.append(("start", self.clock))

    def stop(self, name):
        self.state = "STOPPED"
        self.calls.append(("stop", self.clock))


def simulate(first_tick: float, until: float, cfg_dict=None, agent: FakeAgent | None = None):
    """Run dispatcher ticks from first_tick, sleeping next_sleep between them,
    with the 17:30:00Z window and then the following one. Returns the agent and
    a list of (time, decision, state before the tick, action)."""
    cfg = parse_config({"dispatcher": {"dry_run": False}, **(cfg_dict or {})})
    agent = agent or FakeAgent()
    t = first_tick
    log = []
    while t < until:
        reset = RESET if t < RESET else RESET + 18000
        agent.clock = t
        before = agent.state
        res = dispatcher.tick(
            cfg,
            agent,
            usage_text=usage_text(t, reset),
            agent_state=agent.state,
            now=t,
            out=io.StringIO(),
        )
        assert res.ok
        log.append((t, res.decision, before, res.action))
        t += dispatcher.next_sleep(cfg, res.open5)
    return agent, log


def test_live_run_timeline_stops_before_reset():
    # The ticks of the first live run: 17:04:42 (el5 91.6, START) every 300 s.
    agent, log = simulate(ts(17, 4, 42), ts(17, 40))
    assert agent.calls[0] == ("start", ts(17, 4, 42))
    stops = [c for c in agent.calls if c[0] == "stop"]
    # Stopped at the 17:24:42 tick (318 s before the reset), not left running
    # through 17:29:42 into the new window.
    assert stops[0] == ("stop", ts(17, 24, 42))
    for t, _decision, before, _action in log:
        if t >= RESET:
            assert before == "STOPPED", f"agent running at {t - RESET:+.0f} s after reset"
    # After the reset the new window is not near its end: no START.
    assert [c for c in agent.calls if c[1] >= RESET] == []


def test_adaptive_tick_lands_before_reset_for_external_run():
    # An agent that is already running (started outside the dispatcher) and
    # first seen 361 s before the reset: no stop yet, but the next tick is
    # pulled in so it lands before the reset, where it is stopped.
    agent = FakeAgent("RUNNING")
    agent, _log = simulate(RESET - 361, RESET + 600, agent=agent)
    stops = [c[1] for c in agent.calls if c[0] == "stop"]
    assert stops and stops[0] < RESET
    assert RESET - stops[0] >= 60


def test_long_interval_stops_before_reset():
    # With a 900 s interval the stop threshold is 960 s: the -1700 s tick
    # leaves the agent running, the next one (-800 s) stops it.
    agent = FakeAgent("RUNNING")
    agent, log = simulate(
        RESET - 1700,
        RESET + 900,
        {"dispatcher": {"dry_run": False, "interval_seconds": 900}},
        agent,
    )
    stops = [c[1] for c in agent.calls if c[0] == "stop"]
    assert stops[0] == RESET - 800
    assert all(before == "STOPPED" for t, _d, before, _a in log if t >= RESET)


def test_slow_tick_still_lands_before_reset():
    # Real ticks take time (17:29:42 to 17:35:02 was 320 s). Even if every
    # tick runs 20 s late, the pulled-in tick stays before the reset.
    cfg = parse_config({})
    t = RESET - 361
    t += dispatcher.next_sleep(cfg, RESET - t) + 20
    assert t < RESET
    assert RESET - t <= 360


# --- the evening after the first live run, with the repo's config.toml -----------------


def test_evening_timeline_with_repo_config(capsys):
    """Dry evaluation of 2026-12-05 21:40-22:45Z: the 5h window resets at
    22:30:00Z (host reading of 17:46:51Z: 2% used; weekly 14%, resets
    2026-12-09T09:00Z). Ticks keep the phase of the 17:40:13Z tick. The agent
    reports fresh usage while it runs. 22:00Z is 16:00 in America/Chicago, so
    open_window_hours does not apply."""
    from spare_change.config import load_config
    from test_config import ROOT

    cfg = load_config(ROOT / "config.toml", env={"DRY_RUN": "false"})
    assert cfg.budget.max_run_minutes == 30
    reset = ts(22, 30)
    host = (datetime(2026, 12, 5, 17, 46, 51, tzinfo=UTC).timestamp(), 2.0)
    agent = FakeAgent()
    last = host
    t = ts(21, 40, 13)
    log = []
    while t < ts(22, 45):
        if agent.state == "RUNNING":
            last = (t, last[1] + 1.0)
        updated, u5 = last
        win_reset = reset if t < reset or updated < reset else reset + 18000
        text = json.dumps(
            {
                "now": t,
                "sources": [
                    {
                        "source": "claude",
                        "updated_at": updated,
                        "is_stale": False,
                        "five_hour": {
                            "used_percentage": u5,
                            "resets_at": win_reset,
                            "window_seconds": 18000,
                        },
                        "seven_day": {
                            "used_percentage": 14.0,
                            "resets_at": datetime(2026, 12, 9, 9, tzinfo=UTC).timestamp(),
                            "window_seconds": WEEK,
                        },
                    }
                ],
            }
        )
        agent.clock = t
        res = dispatcher.tick(
            cfg, agent, usage_text=text, agent_state=agent.state, now=t, out=io.StringIO()
        )
        assert res.ok
        stamp = datetime.fromtimestamp(t, UTC).strftime("%H:%M:%S")
        log.append(f"{stamp}Z {res.line.split(' ', 1)[1]}")
        t += dispatcher.next_sleep(cfg, res.open5)
    with capsys.disabled():
        print("\n" + "\n".join(log))
    starts = [c[1] for c in agent.calls if c[0] == "start"]
    stops = [c[1] for c in agent.calls if c[0] == "stop"]
    assert starts == [ts(22, 0, 13)]
    assert stops == [ts(22, 25, 13)]
    assert stops[0] < reset
