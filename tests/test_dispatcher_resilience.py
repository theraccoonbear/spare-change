"""Dispatcher resilience: the last good config (issue #11) and the tick
after a failed tick (issue #16). Every time is a parameter."""

from __future__ import annotations

import io
import itertools
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from spare_change import cli, dispatcher, status
from spare_change.config import ConfigError, parse_config
from spare_change.decide import NODATA
from spare_change.errors import HarnessError
from spare_change.usage import FIVE_HOUR_SECONDS, SEVEN_DAY_SECONDS, Reading, Window

LIVE_CONFIG = Path(__file__).resolve().parent / "fixtures" / "live-2026-12-05" / "config.toml"
RESET = datetime(2026, 12, 5, 17, 30, tzinfo=UTC).timestamp()
T1755 = datetime(2026, 12, 5, 17, 55, 33, tzinfo=UTC).timestamp()


def config_events(events_lines) -> list[dict]:
    return [
        e
        for e in events_lines()
        if e["type"] == "config.reloaded"
        or (e["type"] == "error" and e["data"].get("where") == "config")
    ]


# --- #11: last good config ------------------------------------------------------------


@pytest.fixture
def cfg_file(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(LIVE_CONFIG.read_text())
    monkeypatch.setenv("SPARE_CHANGE_CONFIG", str(path))
    monkeypatch.setenv("DRY_RUN", "false")
    return path


def unknown_key(text: str) -> str:
    """The 2026-12-05 17:55Z failure: [budget] keys the running schema did
    not know. Today's schema knows those two, so an unknown one stands in."""
    return text.replace("[budget]\n", "[budget]\nreset_margin_secs = 60\n")


def test_startup_with_a_bad_config_still_fails(cfg_file):
    cfg_file.write_text("[dispatcher\n")
    keeper = dispatcher.ConfigKeeper(out=io.StringIO())
    with pytest.raises(ConfigError):
        keeper.load(T1755)
    state = dispatcher.read_config_state()
    assert state["good"] is None and "cannot parse config" in state["error"]["message"]


def test_run_loop_exits_2_at_startup_with_a_bad_config(cfg_file, monkeypatch, capsys):
    cfg_file.write_text(unknown_key(cfg_file.read_text()))
    monkeypatch.setattr(dispatcher.signal, "signal", lambda *a: None)
    assert dispatcher.run_loop(lambda: T1755) == 2
    assert "Extra inputs are not permitted" in capsys.readouterr().out


def test_schema_error_keeps_the_last_good_config(cfg_file, events_lines):
    # The 2026-12-05 17:55:33Z case: an edit with an unknown [budget] key.
    out = io.StringIO()
    keeper = dispatcher.ConfigKeeper(out=out)
    good = keeper.load(T1755 - 60)
    cfg_file.write_text(unknown_key(cfg_file.read_text()))
    assert keeper.load(T1755) is good
    assert keeper.load(T1755 + 300) is good
    evs = config_events(events_lines)
    assert len(evs) == 1
    data = evs[0]["data"]
    assert "budget.reset_margin_secs: Extra inputs are not permitted" in data["message"]
    assert data["using_config_loaded_at"] == "2026-12-05T17:54:33Z"
    assert len(data["sha256"]) == 16
    assert "level=ERROR" in out.getvalue()
    state = dispatcher.read_config_state()
    assert state["error"]["since"] == "2026-12-05T17:55:33Z"
    assert dispatcher.last_good_config(state) == good


def test_bad_toml_keeps_the_last_good_config(cfg_file, events_lines):
    keeper = dispatcher.ConfigKeeper(out=io.StringIO())
    good = keeper.load(T1755)
    cfg_file.write_text(cfg_file.read_text() + "\n[budget\n")
    assert keeper.load(T1755 + 1) is good
    (ev,) = config_events(events_lines)
    assert ev["type"] == "error" and "cannot parse config" in ev["data"]["message"]


def test_missing_file_keeps_the_last_good_config(cfg_file, events_lines):
    keeper = dispatcher.ConfigKeeper(out=io.StringIO())
    good = keeper.load(T1755)
    cfg_file.unlink()
    assert keeper.load(T1755 + 1) is good
    assert keeper.load(T1755 + 2) is good
    (ev,) = config_events(events_lines)
    assert "cannot read config" in ev["data"]["message"]


def test_one_error_event_per_distinct_bad_content(cfg_file, events_lines):
    keeper = dispatcher.ConfigKeeper(out=io.StringIO())
    keeper.load(T1755)
    text = cfg_file.read_text()
    bad_a = unknown_key(text)
    bad_b = text + "\n[budget\n"
    for i, content in enumerate([bad_a, bad_a, bad_b, bad_b, bad_a, bad_b]):
        cfg_file.write_text(content)
        keeper.load(T1755 + 10 * (i + 1))
    evs = config_events(events_lines)
    assert [e["type"] for e in evs] == ["error", "error"]
    assert evs[0]["data"]["sha256"] != evs[1]["data"]["sha256"]
    # The status shows the problem the file has now.
    assert "cannot parse" in dispatcher.read_config_state()["error"]["message"]


def test_recovery_uses_the_new_config_and_emits_config_reloaded(cfg_file, events_lines):
    keeper = dispatcher.ConfigKeeper(out=io.StringIO())
    keeper.load(T1755)
    text = cfg_file.read_text()
    cfg_file.write_text(unknown_key(text))
    keeper.load(T1755 + 60)
    fixed = text.replace("interval_seconds = 300", "interval_seconds = 120")
    cfg_file.write_text(fixed)
    cfg = keeper.load(T1755 + 120)
    assert cfg.dispatcher.interval_seconds == 120
    evs = config_events(events_lines)
    assert [e["type"] for e in evs] == ["error", "config.reloaded"]
    assert evs[1]["data"]["invalid_since"] == "2026-12-05T17:56:33Z"
    assert "Extra inputs" in evs[1]["data"]["previous_error"]
    state = dispatcher.read_config_state()
    assert state["error"] is None
    assert state["good"]["dispatcher"]["interval_seconds"] == 120
    # The same bad content after a recovery is a new problem: reported again.
    cfg_file.write_text(unknown_key(text))
    keeper.load(T1755 + 180)
    keeper.load(T1755 + 240)
    assert [e["type"] for e in config_events(events_lines)][2:] == ["error"]


def test_no_secret_in_the_config_state(cfg_file, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-secretvalue")
    keeper = dispatcher.ConfigKeeper(out=io.StringIO())
    keeper.load(T1755)
    cfg_file.write_text('[dispatcher]\nagent_name = "sk-ant-oat01-secretvalue x"\n')
    keeper.load(T1755 + 1)
    text = dispatcher.config_state_path().read_text()
    assert "secretvalue" not in text


class Agent:
    def __init__(self, state="STOPPED"):
        self._state = state
        self.calls: list[tuple[str, float]] = []
        self.clock = 0.0
        self.fail_state = False
        self.fail_stop = False

    def state(self, name):
        if self.fail_state:
            raise HarnessError("mngr list failed")
        return self._state

    def start(self, name, msg):
        self._state = "RUNNING"
        self.calls.append(("start", self.clock))

    def stop(self, name):
        if self.fail_stop:
            raise HarnessError("mngr stop failed")
        self._state = "STOPPED"
        self.calls.append(("stop", self.clock))


class Source:
    name = "test"
    provides_quota = True

    def __init__(self, reset=RESET):
        self.reset = reset
        self.fail = False
        self.none = False
        self.now = 0.0

    def read(self):
        if self.fail:
            raise HarnessError("mngr usage failed")
        if self.none:
            return None
        return Reading(
            now=None,
            updated_at=self.now - 1,
            is_stale=False,
            five_hour=Window(10.0, 0.0, 0.0, self.reset, FIVE_HOUR_SECONDS, False),
            seven_day=Window(
                10.0, 0.0, 0.0, self.now + SEVEN_DAY_SECONDS / 2, SEVEN_DAY_SECONDS, False
            ),
        )


def test_loop_keeps_ticking_on_the_last_good_config(cfg_file, events_lines):
    source = Source()
    agent = Agent()
    loop = dispatcher.Loop(
        dispatcher.ConfigKeeper(out=io.StringIO()),
        runner=agent,
        sources=lambda now: [source],
        out=io.StringIO(),
    )
    source.now = RESET - 1500
    loop.step(source.now)
    assert loop.last.ok and agent.calls == [("start", 0.0)]
    cfg_file.write_text(unknown_key(cfg_file.read_text()))
    source.now = RESET - 1200
    loop.step(source.now)
    assert loop.last.ok and loop.last.decision != "ERROR"


def test_status_shows_the_config_problem(cfg_file):
    keeper = dispatcher.ConfigKeeper(out=io.StringIO())
    keeper.load(T1755 - 60)
    cfg_file.write_text(unknown_key(cfg_file.read_text()))
    keeper.load(T1755)
    lines = status.config_problem_lines(dispatcher.read_config_state(), True)
    assert lines[0].startswith("config: INVALID; showing the dispatcher's last good config")
    assert "config error since 2026-12-05T17:55:33Z" in lines[1]
    assert "keeps the last good config (loaded at 2026-12-05T17:54:33Z)" in lines[1]
    assert "Extra inputs are not permitted" in lines[2]
    out = io.StringIO()
    good = dispatcher.last_good_config(dispatcher.read_config_state())
    status.render(
        good,
        out,
        usage_text=json.dumps({"sources": []}),
        agent_state="STOPPED",
        broker_info=lambda: {"name": "x", "role": "dispatcher"},
        now=T1755,
        config_invalid=True,
    )
    assert "config: INVALID" in out.getvalue()
    assert "budget.reset_margin_secs" in out.getvalue()


def test_status_cli_falls_back_to_the_last_good_config(cfg_file, monkeypatch, capsys):
    keeper = dispatcher.ConfigKeeper(out=io.StringIO())
    good = keeper.load(T1755 - 60)
    cfg_file.write_text(unknown_key(cfg_file.read_text()))
    keeper.load(T1755)
    seen = {}

    def fake_render(cfg, out, **kw):
        seen.update(cfg=cfg, **kw)
        return 0

    monkeypatch.setattr(status, "render", fake_render)
    assert cli.main(["status"]) == 1
    assert seen == {"cfg": good, "config_invalid": True}
    assert "Extra inputs are not permitted" in capsys.readouterr().err


def test_status_cli_without_a_good_config_fails_as_before(cfg_file, monkeypatch):
    cfg_file.write_text("[dispatcher\n")
    assert cli.main(["status"]) == 2


# --- #16: the tick after a failed tick ---------------------------------------------


def test_error_backoff_grows_to_the_interval():
    cfg = parse_config({})
    assert [dispatcher.error_backoff(cfg, n) for n in range(1, 7)] == [
        60,
        120,
        240,
        300,
        300,
        300,
    ]
    short = parse_config({"dispatcher": {"interval_seconds": 30}})
    assert dispatcher.error_backoff(short, 1) == 30
    assert dispatcher.error_backoff(cfg, 10_000) == 300


def test_plan_sleep_ok_tick_is_next_sleep():
    cfg = parse_config({})
    for open5 in (None, -5, 0, 70, 318, 3600):
        loop = dispatcher.LoopState()
        res = dispatcher.TickResult(True, "", "START", open5=open5)
        assert dispatcher.plan_sleep(cfg, res, 1000.0, loop) == dispatcher.next_sleep(cfg, open5)


def test_plan_sleep_error_without_a_known_reset_backs_off():
    cfg = parse_config({})
    loop = dispatcher.LoopState()
    err = dispatcher.TickResult(False, "")
    sleeps = [dispatcher.plan_sleep(cfg, err, 1000.0 + i, loop) for i in range(5)]
    assert sleeps == [60, 120, 240, 300, 300]
    ok = dispatcher.TickResult(True, "", "START", open5=3600)
    assert dispatcher.plan_sleep(cfg, ok, 2000.0, loop) == 300
    assert loop.failures == 0
    assert dispatcher.plan_sleep(cfg, err, 2300.0, loop) == 60


def test_plan_sleep_error_aims_at_the_last_known_reset():
    cfg = parse_config({})
    loop = dispatcher.LoopState()
    ok = dispatcher.TickResult(True, "", "START", open5=1000)
    dispatcher.plan_sleep(cfg, ok, RESET - 1000, loop)
    err = dispatcher.TickResult(False, "")
    # 4th error: backoff 300, but the reset is 200 s away: land 60 s before it.
    loop.failures = 3
    assert dispatcher.plan_sleep(cfg, err, RESET - 200, loop) == 140
    assert dispatcher.plan_sleep(cfg, err, RESET - 70, loop) == 15
    # Past the reset only the backoff applies.
    assert dispatcher.plan_sleep(cfg, err, RESET + 10, loop) == 300


def run_loop_sim(
    first: float,
    fail_from: float,
    until: float,
    *,
    mode: str = "usage",
    cfg_dict: dict | None = None,
    agent: Agent | None = None,
    drift: float = 0.0,
):
    """Loop.step from `first` to `until` with an agent RUNNING; every tick at
    or after `fail_from` fails (mode usage: the quota source; state: the
    agent's state; both). Returns the agent and (t, state before, line)."""
    cfg = parse_config({"dispatcher": {"dry_run": False}, **(cfg_dict or {})})
    agent = agent or Agent("RUNNING")
    source = Source()

    class Keeper:
        def load(self, now):
            return cfg

    loop = dispatcher.Loop(Keeper(), runner=agent, sources=lambda now: [source], out=io.StringIO())
    log = []
    t = first
    while t < until:
        fail = t >= fail_from
        source.now = t
        source.reset = RESET if t < RESET else RESET + FIVE_HOUR_SECONDS
        source.fail = fail and mode in ("usage", "both")
        agent.fail_state = fail and mode in ("state", "both")
        agent.clock = t
        before = agent._state
        t_next = t + loop.step(t) + drift
        log.append((t, before, loop.last.line))
        t = t_next
    return agent, log


OFFSETS = [1400, 1000, 700, 400, 361, 330, 200, 100, 61]


@pytest.mark.parametrize("mode", ["usage", "state", "both"])
@pytest.mark.parametrize("phase", [0, 37, 170])
@pytest.mark.parametrize("offset", OFFSETS)
def test_errors_before_a_reset_never_leave_a_running_agent_past_it(offset, phase, mode):
    first = RESET - 1500 - phase
    agent, log = run_loop_sim(first, RESET - offset, RESET + 900, mode=mode, drift=7)
    stops = [c[1] for c in agent.calls if c[0] == "stop"]
    assert stops and stops[0] < RESET, log
    for t, before, line in log:
        if t >= RESET:
            assert before != "RUNNING", f"running {t - RESET:+.0f}s after the reset: {line}"
    assert any("decision=ERROR" in line for _t, _b, line in log)


def test_failsafe_stop_records_the_stop(events_lines):
    run_loop_sim(RESET - 1500, RESET - 1400, RESET + 60)
    (ev,) = [e for e in events_lines() if e["type"] == "agent.stopped"]
    assert ev["data"]["reasons"] == ["reset_imminent", "tick_error"]
    assert ev["data"]["failsafe"] is True and ev["data"]["state"] == "RUNNING"
    run = json.loads((dispatcher.paths.state_dir() / "run.json").read_text())
    assert run["started_at"] is None


def test_failsafe_stop_with_unknown_state(events_lines):
    run_loop_sim(RESET - 1500, RESET - 1400, RESET + 60, mode="both")
    (ev,) = [e for e in events_lines() if e["type"] == "agent.stopped"]
    assert ev["data"]["state"] == "unknown"


def test_failsafe_leaves_a_stopped_agent_alone():
    agent, _log = run_loop_sim(
        RESET - 1500,
        RESET - 1400,
        RESET + 60,
        agent=Agent("STOPPED"),
        cfg_dict={"budget": {"min_run_seconds": 100_000}},
    )
    assert agent.calls == []


def test_failsafe_respects_dry_run():
    cfg = parse_config({"dispatcher": {"dry_run": True}})
    agent = Agent("RUNNING")
    loop = dispatcher.LoopState(last_reset=RESET)
    out = io.StringIO()
    res = dispatcher.TickResult(False, "")
    assert dispatcher.failsafe_stop(cfg, agent, res, RESET - 100, loop, out) == "dry_run"
    assert agent.calls == []
    assert "dry_run: not stopped" in out.getvalue()


def test_failsafe_outside_the_threshold_does_nothing():
    cfg = parse_config({"dispatcher": {"dry_run": False}})
    agent = Agent("RUNNING")
    res = dispatcher.TickResult(False, "")
    out = io.StringIO()
    for now in (RESET - 361, RESET, RESET + 5):
        loop = dispatcher.LoopState(last_reset=RESET)
        assert dispatcher.failsafe_stop(cfg, agent, res, now, loop, out) == "none"
    assert dispatcher.failsafe_stop(cfg, agent, res, 0.0, dispatcher.LoopState(), out) == "none"
    ok = dispatcher.TickResult(True, "", "START")
    loop = dispatcher.LoopState(last_reset=RESET)
    assert dispatcher.failsafe_stop(cfg, agent, ok, RESET - 100, loop, out) == "none"
    assert agent.calls == []


def test_failsafe_on_nodata(events_lines):
    cfg = parse_config({"dispatcher": {"dry_run": False}})
    agent = Agent("RUNNING")
    loop = dispatcher.LoopState(last_reset=RESET)
    res = dispatcher.TickResult(True, "", NODATA)
    assert dispatcher.failsafe_stop(cfg, agent, res, RESET - 100, loop, io.StringIO()) == "stopped"
    (ev,) = [e for e in events_lines() if e["type"] == "agent.stopped"]
    assert ev["data"]["reasons"] == ["reset_imminent", "nodata"]


def test_failed_failsafe_stop_is_retried_until_the_reset():
    agent = Agent("RUNNING")
    agent.fail_stop = True
    _agent, log = run_loop_sim(RESET - 1500, RESET - 1400, RESET + 30, agent=agent)
    near = [t for t, _b, _l in log if RESET - 360 <= t < RESET]
    # Every tick inside the threshold retried, the last within 15 s of the margin.
    assert len(near) >= 3
    assert max(near) >= RESET - 60
    assert all(b - a <= 300 for a, b in itertools.pairwise(near))
    assert agent.calls == []


def test_unexpected_exception_counts_as_an_error_tick(monkeypatch):
    cfg = parse_config({"dispatcher": {"dry_run": False}})

    class Keeper:
        def load(self, now):
            return cfg

    agent = Agent("RUNNING")
    loop = dispatcher.Loop(Keeper(), runner=agent, sources=lambda now: [], out=io.StringIO())
    loop.state.last_reset = RESET

    def boom(*a, **kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(dispatcher, "tick", boom)
    assert loop.step(RESET - 300) == 60
    assert not loop.last.ok
    assert agent.calls == [("stop", 0.0)]


# --- fail safe while config.toml is invalid ----------------------------------------


def invalid_loop(cfg_file, agent, source, out=None):
    """A Loop on a real ConfigKeeper whose first load is good."""
    keeper = dispatcher.ConfigKeeper(out=io.StringIO())
    loop = dispatcher.Loop(
        keeper, runner=agent, sources=lambda now: [source], out=out or io.StringIO()
    )
    return keeper, loop


def step_at(loop, agent, source, t):
    source.now = agent.clock = t
    return loop.step(t)


def break_config(cfg_file):
    good = cfg_file.read_text()
    cfg_file.write_text(unknown_key(good))
    return good


@pytest.mark.parametrize("decision", ["START", "KEEP", "STOP", "NODATA"])
@pytest.mark.parametrize("running", [False, True])
@pytest.mark.parametrize("probe", [False, True])
def test_apply_config_invalid(decision, running, probe):
    from spare_change.decide import Decision, apply_config_invalid

    before = Decision(decision, ["x", "run_time_cap"], {"open": 5}, probe=probe)
    after = apply_config_invalid(before, running)
    if decision == "NODATA":
        assert after is before
        return
    assert after.decision != "START"
    assert not after.probe
    assert after.reasons == ["config_invalid", "x", "run_time_cap"]
    assert after.metrics == {"open": 5}
    if decision == "STOP" or running:
        assert after.decision == "STOP"
    else:
        assert after.decision == "KEEP"


STATES = ["STOPPED", "RUNNING", "WAITING", "RUNNING_BACKGROUND", "MISSING", "STARTING"]


@pytest.mark.parametrize("state", STATES)
def test_invalid_config_never_starts_in_any_state(cfg_file, state, events_lines):
    agent = Agent(state)
    source = Source()
    keeper, loop = invalid_loop(cfg_file, agent, source)
    keeper.load(RESET - 1600)  # the last good config
    break_config(cfg_file)
    # Every tick from 25 minutes before the reset (a START window for this
    # config) to past it: nothing is started.
    for t in range(int(RESET - 1500), int(RESET + 600), 60):
        if agent._state == "STOPPED" and state != "STOPPED":
            agent._state = state  # whatever it is, it shows up again
        step_at(loop, agent, source, t)
        assert " action=start " not in loop.last.line
    assert all(c[0] != "start" for c in agent.calls)
    assert not [e for e in events_lines() if e["type"] == "agent.started"]


def test_the_same_ticks_start_with_a_valid_config(cfg_file):
    # The control for the test above: this timeline starts the agent.
    agent = Agent("STOPPED")
    source = Source()
    _keeper, loop = invalid_loop(cfg_file, agent, source)
    step_at(loop, agent, source, RESET - 1500)
    assert agent.calls == [("start", RESET - 1500)]


def test_invalid_config_blocks_a_probe_start(cfg_file):
    agent = Agent("STOPPED")
    source = Source()
    keeper, loop = invalid_loop(cfg_file, agent, source)
    keeper.load(RESET - 1600)
    break_config(cfg_file)
    real_read = source.read

    def stale():
        r = real_read()
        return Reading(
            now=None,
            updated_at=source.now - 3600,
            is_stale=False,
            five_hour=r.five_hour,
            seven_day=r.seven_day,
        )

    source.read = stale
    step_at(loop, agent, source, RESET - 1500)
    assert "decision=KEEP" in loop.last.line
    assert "reasons=config_invalid,stale_projected" in loop.last.line
    assert agent.calls == []


def test_invalid_config_blocks_a_schedule_only_start():
    from spare_change.quota import NullQuota

    cfg = parse_config(
        {"dispatcher": {"dry_run": False}, "schedule": {"open_window_hours": ["00:00-00:00"]}}
    )
    agent = Agent("STOPPED")
    res = dispatcher.tick(cfg, now=RESET, out=io.StringIO(), runner=agent, sources=[NullQuota()])
    assert res.decision == "START" and agent.calls == [("start", 0.0)]
    agent = Agent("STOPPED")
    res = dispatcher.tick(
        cfg,
        now=RESET,
        out=io.StringIO(),
        runner=agent,
        sources=[NullQuota()],
        config_invalid=True,
    )
    assert res.decision == "KEEP" and agent.calls == []


def test_a_running_agent_is_stopped_with_config_invalid(cfg_file, events_lines):
    agent = Agent("STOPPED")
    source = Source()
    _keeper, loop = invalid_loop(cfg_file, agent, source)
    step_at(loop, agent, source, RESET - 1500)
    assert agent._state == "RUNNING"
    break_config(cfg_file)
    step_at(loop, agent, source, RESET - 1200)
    assert agent.calls[-1] == ("stop", RESET - 1200)
    assert "decision=STOP" in loop.last.line and "reasons=config_invalid" in loop.last.line
    (ev,) = [e for e in events_lines() if e["type"] == "agent.stopped"]
    assert ev["data"]["reasons"][0] == "config_invalid"
    run = json.loads((dispatcher.paths.state_dir() / "run.json").read_text())
    assert run["started_at"] is None and run.get("cap_until") is None


def test_stops_of_the_last_good_config_still_apply(cfg_file, events_lines):
    # run_time_cap: the stop keeps its reason and its cooldown.
    agent = Agent("STOPPED")
    source = Source(reset=RESET + 3 * 3600)
    _keeper, loop = invalid_loop(cfg_file, agent, source)
    step_at(loop, agent, source, RESET - 1500)
    agent._state = "RUNNING"
    run = dispatcher.RunState()
    run.data.update(started_at=RESET - 1500 - 40 * 60, probe=False, observed=False)
    run.save()
    break_config(cfg_file)
    step_at(loop, agent, source, RESET - 1500 + 60)
    assert "decision=STOP" in loop.last.line and " reasons=config_invalid," in loop.last.line
    assert "run_time_cap" in loop.last.line
    assert json.loads(run.path.read_text())["cap_until"] is not None


def test_reset_imminent_and_failsafe_still_stop_while_invalid(cfg_file, events_lines):
    agent = Agent("RUNNING")
    source = Source()
    keeper, loop = invalid_loop(cfg_file, agent, source)
    keeper.load(RESET - 1600)
    break_config(cfg_file)
    # A deciding tick near the reset: STOP with reset_imminent kept.
    step_at(loop, agent, source, RESET - 120)
    assert "reasons=config_invalid" in loop.last.line and "reset_imminent" in loop.last.line
    # An error tick near the reset: the fail-safe stop of #16.
    agent._state = "RUNNING"
    source.fail = True
    step_at(loop, agent, source, RESET - 100)
    stops = [e for e in events_lines() if e["type"] == "agent.stopped"]
    assert stops[-1]["data"]["reasons"] == ["reset_imminent", "tick_error"]


def test_error_tick_while_invalid_stops_a_running_agent(cfg_file, events_lines):
    agent = Agent("RUNNING")
    source = Source()
    source.fail = True
    keeper, loop = invalid_loop(cfg_file, agent, source)
    keeper.load(RESET - 7200)
    break_config(cfg_file)
    step_at(loop, agent, source, RESET - 3600)  # far from any reset
    assert not loop.last.ok
    assert agent.calls == [("stop", RESET - 3600)]
    (ev,) = [e for e in events_lines() if e["type"] == "agent.stopped"]
    assert ev["data"]["reasons"] == ["config_invalid", "tick_error"]
    assert ev["data"]["failsafe"] is True


def test_nodata_tick_while_invalid_stops_a_running_agent(cfg_file, events_lines):
    agent = Agent("RUNNING")
    source = Source()
    source.none = True
    keeper, loop = invalid_loop(cfg_file, agent, source)
    keeper.load(RESET - 7200)
    break_config(cfg_file)
    step_at(loop, agent, source, RESET - 3600)
    assert loop.last.decision == NODATA
    (ev,) = [e for e in events_lines() if e["type"] == "agent.stopped"]
    assert ev["data"]["reasons"] == ["config_invalid", "nodata"]


def test_unknown_state_while_invalid_is_stopped_once(cfg_file):
    agent = Agent("RUNNING")
    agent.fail_state = True
    source = Source()
    keeper, loop = invalid_loop(cfg_file, agent, source)
    keeper.load(RESET - 7200)
    break_config(cfg_file)
    for t in (RESET - 3600, RESET - 3300, RESET - 3000):
        step_at(loop, agent, source, t)
    assert agent.calls == [("stop", RESET - 3600)]


def test_invalid_config_in_dry_run_only_logs(cfg_file, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "true")
    agent = Agent("RUNNING")
    source = Source()
    source.fail = True
    out = io.StringIO()
    keeper, loop = invalid_loop(cfg_file, agent, source, out)
    keeper.load(RESET - 7200)
    break_config(cfg_file)
    step_at(loop, agent, source, RESET - 3600)
    assert agent.calls == []
    assert "config.toml is invalid, agent state RUNNING (dry_run: not stopped)" in out.getvalue()


def test_recovery_allows_a_start_again(cfg_file, events_lines):
    agent = Agent("STOPPED")
    source = Source()
    keeper, loop = invalid_loop(cfg_file, agent, source)
    keeper.load(RESET - 1700)
    good = break_config(cfg_file)
    step_at(loop, agent, source, RESET - 1600)
    assert agent.calls == []
    cfg_file.write_text(good)
    step_at(loop, agent, source, RESET - 1500)
    assert agent.calls == [("start", RESET - 1500)]
    assert "config_invalid" not in loop.last.line


def test_hourly_reminder_while_invalid(cfg_file, events_lines):
    out = io.StringIO()
    keeper = dispatcher.ConfigKeeper(out=out)
    t0 = T1755
    keeper.load(t0)
    good = cfg_file.read_text()
    cfg_file.write_text(unknown_key(good))
    for k in range(1, 50):  # every 300 s for about 4 hours
        keeper.load(t0 + 300 * k)
    errs = [e for e in config_events(events_lines) if e["type"] == "error"]
    assert [e["ts"] for e in errs] == [
        clock_iso(t0 + 300),
        clock_iso(t0 + 300 + 3600),
        clock_iso(t0 + 300 + 7200),
        clock_iso(t0 + 300 + 10800),
        clock_iso(t0 + 300 + 14400),
    ]
    assert [e["data"]["reminder"] for e in errs] == [False, True, True, True, True]
    assert all(e["data"]["invalid_since"] == clock_iso(t0 + 300) for e in errs)
    errors = [line for line in out.getvalue().splitlines() if "level=ERROR" in line]
    assert len(errors) == 5
    assert "config still invalid since 2026-12-05T18:00:33Z" in errors[1]
    # A new bad content is reported at once and restarts the hour.
    cfg_file.write_text(good + "\n[budget\n")
    keeper.load(t0 + 300 * 50)
    keeper.load(t0 + 300 * 50 + 3599)
    keeper.load(t0 + 300 * 50 + 3600)
    later = [e for e in config_events(events_lines) if e["type"] == "error"][5:]
    assert [(e["ts"], e["data"]["reminder"]) for e in later] == [
        (clock_iso(t0 + 300 * 50), False),
        (clock_iso(t0 + 300 * 50 + 3600), True),
    ]
    # Recovery ends the reminders.
    cfg_file.write_text(good)
    keeper.load(t0 + 300 * 70)
    cfg_file.write_text(unknown_key(good))
    keeper.load(t0 + 300 * 71)
    keeper.load(t0 + 300 * 71 + 3599)
    assert len([e for e in config_events(events_lines) if e["type"] == "error"]) == 8


def test_reminder_with_alternating_bad_contents(cfg_file, events_lines):
    keeper = dispatcher.ConfigKeeper(out=io.StringIO())
    keeper.load(T1755)
    good = cfg_file.read_text()
    bad = [unknown_key(good), good + "\n[budget\n"]
    for k in range(1, 30):
        cfg_file.write_text(bad[k % 2])
        keeper.load(T1755 + 300 * k)
    ts = [e["ts"] for e in config_events(events_lines) if e["type"] == "error"]
    # Each content once, then hourly from the last report.
    assert ts == [
        clock_iso(T1755 + 300),
        clock_iso(T1755 + 600),
        clock_iso(T1755 + 600 + 3600),
        clock_iso(T1755 + 600 + 7200),
    ]


def clock_iso(t: float) -> str:
    return dispatcher.clock.iso(t)


@pytest.fixture
def status_file(tmp_path, monkeypatch):
    path = tmp_path / "host-dispatcher" / "dispatcher-status.json"
    monkeypatch.setenv("SPARE_CHANGE_DISPATCHER_STATUS", str(path))
    return path


def test_status_file_contents(cfg_file, status_file):
    keeper = dispatcher.ConfigKeeper(out=io.StringIO())
    keeper.load(T1755)
    assert json.loads(status_file.read_text()) == {
        "config_ok": True,
        "error_hash": None,
        "since": None,
        "updated_at": int(T1755),
    }
    assert status_file.stat().st_mode & 0o777 == 0o644
    good = break_config(cfg_file)
    keeper.load(T1755 + 60)
    keeper.load(T1755 + 360)
    data = json.loads(status_file.read_text())
    assert data == {
        "config_ok": False,
        "error_hash": keeper.error["sha256"],
        "since": "2026-12-05T17:56:33Z",
        "updated_at": int(T1755 + 360),
    }
    assert data["error_hash"] == dispatcher.config_digest(unknown_key(good).encode())
    text = status_file.read_text()
    assert "Extra inputs" not in text and "budget" not in text
    cfg_file.write_text(good)
    keeper.load(T1755 + 660)
    assert json.loads(status_file.read_text())["config_ok"] is True


def test_status_file_at_startup_with_a_bad_config(cfg_file, status_file):
    cfg_file.write_text("[dispatcher\n")
    with pytest.raises(ConfigError):
        dispatcher.ConfigKeeper(out=io.StringIO()).load(T1755)
    data = json.loads(status_file.read_text())
    assert data["config_ok"] is False and data["since"] == "2026-12-05T17:55:33Z"


def test_status_file_unwritable_warns_once(cfg_file, tmp_path, monkeypatch):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("")
    monkeypatch.setenv("SPARE_CHANGE_DISPATCHER_STATUS", str(blocker / "s.json"))
    out = io.StringIO()
    keeper = dispatcher.ConfigKeeper(out=out)
    keeper.load(T1755)
    keeper.load(T1755 + 300)
    assert out.getvalue().count("level=WARN") == 1


def test_no_status_file_without_the_env(cfg_file, tmp_path):
    dispatcher.ConfigKeeper(out=io.StringIO()).load(T1755)
    assert not list(tmp_path.rglob("dispatcher-status.json"))


def test_status_decision_shows_config_invalid(cfg_file):
    keeper = dispatcher.ConfigKeeper(out=io.StringIO())
    good = keeper.load(T1755 - 60)
    break_config(cfg_file)
    keeper.load(T1755)
    from spare_change.quota import NullQuota

    out = io.StringIO()
    status.render(
        good,
        out,
        sources=[NullQuota()],
        runner=Agent("RUNNING"),
        agent_state="RUNNING",
        broker_info=lambda: {"name": "x", "role": "dispatcher"},
        now=RESET - 1500,
        config_invalid=True,
    )
    text = out.getvalue()
    assert "decision: STOP  action: stop" in text
    assert "reasons: config_invalid" in text


# --- spare-change config --check ----------------------------------------------------


def test_config_check_ok(cfg_file, run_cli):
    rc, out, _err = run_cli("config", "--check", str(cfg_file))
    digest = dispatcher.config_digest(cfg_file.read_bytes())
    assert rc == 0
    assert out == f"OK: {cfg_file} (sha256 {digest})\n"


def test_config_check_invalid(cfg_file, run_cli, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-secretvalue")
    cfg_file.write_text(
        unknown_key(cfg_file.read_text()).replace(
            'agent_name = "spare-change"', 'agent_name = "sk-ant-oat01-secretvalue x"'
        )
    )
    rc, out, _err = run_cli("config", "--check", str(cfg_file))
    assert rc == 1
    assert out.startswith("INVALID: invalid config")
    assert "budget.reset_margin_secs: Extra inputs are not permitted" in out
    assert "secretvalue" not in out


def test_config_check_missing_file(tmp_path, run_cli):
    rc, out, _err = run_cli("config", "--check", str(tmp_path / "nope.toml"))
    assert rc == 1 and out.startswith("INVALID: cannot read config")


def test_config_check_stdin(cfg_file, run_cli, monkeypatch):
    class Stdin:
        def __init__(self, data):
            self.buffer = io.BytesIO(data)

    monkeypatch.setattr(cli.sys, "stdin", Stdin(cfg_file.read_bytes()))
    rc, out, _err = run_cli("config", "--check", "-")
    assert rc == 0 and out.startswith("OK: <stdin> (sha256 ")
    monkeypatch.setattr(cli.sys, "stdin", Stdin(b"[dispatcher\n"))
    rc, out, _err = run_cli("config", "--check", "-")
    assert rc == 1 and out.startswith("INVALID: cannot parse config <stdin>")
