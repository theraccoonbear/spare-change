"""The dispatcher loop (run_loop), the tick's harness-error paths and its
critical section, and what run.json holds after each kind of start and stop.

run_loop runs here on a simulated clock: threading.Event is replaced by one
whose wait() advances that clock, and signal handlers are captured and called
by the fakes at the moment under test (inside mngr state, start, stop, or the
sleep). No real sleep or wall clock is used."""

from __future__ import annotations

import io
import json
import signal
import types
from datetime import UTC, datetime

import pytest

from spare_change import dispatcher, paths
from spare_change.config import parse_config
from spare_change.decide import Decision, RunInfo
from spare_change.errors import HarnessError
from spare_change.usage import FIVE_HOUR_SECONDS, SEVEN_DAY_SECONDS, Reading, Window

T0 = datetime(2026, 12, 5, 15, 0, tzinfo=UTC).timestamp()
NAME = "spare-change"


def run_json() -> dict:
    return json.loads((paths.state_dir() / "run.json").read_text())


def types_of(events_lines) -> list[str]:
    return [e["type"] for e in events_lines()]


class Clock:
    def __init__(self, t: float = T0):
        self.t = t

    def __call__(self) -> float:
        return self.t


class Source:
    """A fresh reading at the clock's time; the 5h window resets at `reset`."""

    name = "test"
    provides_quota = True

    def __init__(self, clock: Clock, reset: float, u5: float = 10.0):
        self.clock = clock
        self.reset = reset
        self.u5 = u5
        self.fail = False

    def read(self):
        if self.fail:
            raise HarnessError("mngr usage failed")
        now = self.clock()
        return Reading(
            now=None,
            updated_at=now - 1,
            is_stale=False,
            five_hour=Window(self.u5, 0.0, 0.0, self.reset, FIVE_HOUR_SECONDS, False),
            seven_day=Window(10.0, 0.0, 0.0, now + SEVEN_DAY_SECONDS / 2, SEVEN_DAY_SECONDS, False),
        )


class Agent:
    """A fake runner. on_state, on_start and on_stop run inside the call
    (after the state change for start and stop), where a test delivers a
    signal."""

    def __init__(self, state: str = "STOPPED"):
        self._state = state
        self.calls: list[tuple[str, str]] = []
        self.on_state = None
        self.on_start = None
        self.on_stop = None
        self.fail_state = False
        self.fail_start = False
        self.fail_stop = False

    def state(self, name):
        self.calls.append(("state", name))
        if self.on_state:
            self.on_state()
        if self.fail_state:
            raise HarnessError("mngr list failed")
        return self._state

    def start(self, name, msg):
        if self.fail_start:
            raise HarnessError("mngr start failed")
        self._state = "RUNNING"
        self.calls.append(("start", name))
        if self.on_start:
            self.on_start()

    def stop(self, name):
        if self.fail_stop:
            raise HarnessError("mngr stop failed")
        self._state = "STOPPED"
        self.calls.append(("stop", name))
        if self.on_stop:
            self.on_stop()


class Event:
    """threading.Event for run_loop: wait() advances the clock by the
    timeout, calls on_wait, and refuses to run a loop that never stops."""

    def __init__(self, clock: Clock):
        self.clock = clock
        self.flag = False
        self.waits: list[float] = []
        self.on_wait = None

    def set(self):
        self.flag = True

    def is_set(self):
        return self.flag

    def wait(self, timeout):
        self.waits.append(timeout)
        assert len(self.waits) <= 20, "run_loop did not stop"
        self.clock.t += timeout
        if self.on_wait:
            self.on_wait(len(self.waits))
        return self.flag


class Harness:
    """run_loop wired to fakes: the clock, the event, the signal handlers,
    and a Loop that uses `agent` and `source`."""

    def __init__(self, monkeypatch, agent: Agent, reset: float):
        self.clock = Clock()
        self.agent = agent
        self.source = Source(self.clock, reset)
        self.event = Event(self.clock)
        self.handlers: dict[int, object] = {}
        self.signals: list[tuple[int, str]] = []  # (signum, raised|returned)
        self.critical: list[bool] = []
        monkeypatch.setattr(
            dispatcher, "threading", types.SimpleNamespace(Event=lambda: self.event)
        )
        monkeypatch.setattr(dispatcher.signal, "signal", self._register)
        real_loop = dispatcher.Loop

        def loop(keeper, *, guard_critical=None):
            def spy(value):
                self.critical.append(value)
                guard_critical(value)

            return real_loop(
                keeper,
                runner=agent,
                sources=lambda now: [self.source],
                out=io.StringIO(),
                guard_critical=spy,
            )

        monkeypatch.setattr(dispatcher, "Loop", loop)

    def _register(self, signum, handler):
        self.handlers[signum] = handler

    def send(self, signum=signal.SIGTERM):
        """Deliver a signal as the interpreter would: call the handler."""
        try:
            self.handlers[signum](signum, None)
        except dispatcher._Shutdown:
            self.signals.append((signum, "raised"))
            raise
        self.signals.append((signum, "returned"))

    def run(self) -> int:
        return dispatcher.run_loop(self.clock)


@pytest.fixture
def live(make_config, monkeypatch):
    monkeypatch.delenv(dispatcher.STATUS_ENV, raising=False)
    monkeypatch.delenv("MNGR_HOST_DIR", raising=False)
    return make_config(dispatcher={"dry_run": False})


# --- run_loop ---------------------------------------------------------------------------


def test_both_signals_share_one_handler(live, monkeypatch):
    h = Harness(monkeypatch, Agent(), T0 + 1500)
    h.event.on_wait = lambda n: h.send(signal.SIGINT)
    assert h.run() == 0
    assert set(h.handlers) == {signal.SIGTERM, signal.SIGINT}
    assert h.handlers[signal.SIGTERM] is h.handlers[signal.SIGINT]


def test_sigterm_while_sleeping_is_a_clean_shutdown(live, monkeypatch, capsys, events_lines):
    h = Harness(monkeypatch, Agent(), T0 + 1500)
    h.event.on_wait = lambda n: h.send()
    assert h.run() == 0
    # One tick started the agent, outside any critical section afterwards.
    assert h.agent.calls == [("state", NAME), ("start", NAME)]
    assert h.critical == [True, False]
    assert h.signals == [(signal.SIGTERM, "raised")]
    assert h.event.waits == [300.0]
    assert types_of(events_lines) == [
        "dispatcher.started",
        "agent.started",
        "dispatcher.decision",
        "dispatcher.stopped",
    ]
    started, *_rest, stopped = events_lines()
    assert started["data"] == {"dry_run": False}
    assert started["source"] == stopped["source"] == "dispatcher"
    assert stopped["ts"] == "2026-12-05T15:05:00Z"  # the clock after the sleep
    out = capsys.readouterr().out
    assert 'level=INFO msg="stop requested; exiting"' in out
    assert 'level=INFO msg="wrote ' in out
    assert stopped["data"] == {}
    assert "config agent_name=spare-change interval_seconds=300 dry_run=false" in out
    assert run_json()["started_at"] == T0


def test_sleeps_follow_plan_sleep(live, monkeypatch):
    # Reset 500 s ahead. T0: start, sleep the interval (300 s). T0+300: the
    # reset is 200 s away, so the agent is stopped (reset_imminent) and the
    # next tick is pulled in to 60 s before the reset (140 s). T0+440: the
    # floor of 15 s applies.
    h = Harness(monkeypatch, Agent(), T0 + 500)
    h.event.on_wait = lambda n: h.send() if n == 3 else None
    assert h.run() == 0
    assert h.event.waits == [300.0, 140.0, 15.0]
    assert [c for c in h.agent.calls if c[0] != "state"] == [("start", NAME), ("stop", NAME)]


def test_signal_inside_mngr_state_aborts_the_tick(live, monkeypatch, capsys, events_lines):
    h = Harness(monkeypatch, Agent(), T0 + 1500)
    h.agent.on_state = lambda: h.send(signal.SIGINT)
    assert h.run() == 0
    assert h.signals == [(signal.SIGINT, "raised")]
    assert h.agent.calls == [("state", NAME)]
    assert h.critical == []
    assert h.event.waits == []
    assert types_of(events_lines) == ["dispatcher.started", "dispatcher.stopped"]
    assert "stop requested; exiting" in capsys.readouterr().out
    assert not (paths.state_dir() / "run.json").exists()


def test_signal_during_start_lets_the_start_finish(live, monkeypatch, events_lines):
    h = Harness(monkeypatch, Agent(), T0 + 1500)
    h.agent.on_start = h.send
    assert h.run() == 0
    assert h.signals == [(signal.SIGTERM, "returned")]
    assert h.critical == [True, False]
    # The start is recorded, the tick completes, and the loop exits without
    # sleeping.
    assert run_json()["started_at"] == T0
    assert types_of(events_lines) == [
        "dispatcher.started",
        "agent.started",
        "dispatcher.decision",
        "dispatcher.stopped",
    ]
    assert h.event.waits == []


def test_signal_during_stop_lets_the_stop_finish(live, monkeypatch, events_lines):
    # Running with the reset 300 s ahead: reset_imminent stops it.
    h = Harness(monkeypatch, Agent("RUNNING"), T0 + 300)
    h.agent.on_stop = h.send
    assert h.run() == 0
    assert h.signals == [(signal.SIGTERM, "returned")]
    assert h.critical == [True, False]
    assert run_json()["started_at"] is None
    stopped = [e for e in events_lines() if e["type"] == "agent.stopped"]
    assert [e["data"]["reasons"] for e in stopped] == [["reset_imminent"]]
    assert types_of(events_lines)[-1] == "dispatcher.stopped"
    assert h.event.waits == []


def test_signal_during_a_failsafe_stop_lets_it_finish(live, monkeypatch, events_lines):
    # First tick: running, reset 650 s ahead, nothing to do; sleep 300 s.
    # Second tick: the usage read fails 350 s before the reset, so the
    # fail-safe stops the agent, and a signal arrives during that stop.
    h = Harness(monkeypatch, Agent("RUNNING"), T0 + 650)

    def on_wait(n):
        h.source.fail = True

    h.event.on_wait = on_wait
    h.agent.on_stop = h.send
    assert h.run() == 0
    assert h.signals == [(signal.SIGTERM, "returned")]
    assert h.critical == [True, False]
    assert h.event.waits == [300.0]
    (ev,) = [e for e in events_lines() if e["type"] == "agent.stopped"]
    assert ev["data"]["failsafe"] is True
    assert run_json()["started_at"] is None


def test_unexpected_tick_failure_keeps_the_loop_running(live, monkeypatch, capsys):
    h = Harness(monkeypatch, Agent(), T0 + 3 * 3600)
    real_tick = dispatcher.tick
    calls = []

    def flaky(*a, **kw):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return real_tick(*a, **kw)

    monkeypatch.setattr(dispatcher, "tick", flaky)
    h.event.on_wait = lambda n: h.send() if n == 2 else None
    assert h.run() == 0
    # The failed tick backs off (60 s); the next one runs normally.
    assert h.event.waits == [60.0, 300.0]
    assert len(calls) == 2


def test_bad_config_at_startup_exits_2(live, monkeypatch, capsys, events_lines):
    live.write_text("[dispatcher\n")
    h = Harness(monkeypatch, Agent(), T0 + 1500)
    assert h.run() == 2
    assert set(h.handlers) == {signal.SIGTERM, signal.SIGINT}
    assert h.agent.calls == []
    (ev,) = events_lines()
    assert ev["type"] == "error"
    assert ev["data"]["where"] == "config"
    assert "cannot parse config" in ev["data"]["message"]
    assert ev["data"]["using_config_loaded_at"] is None
    state = dispatcher.read_config_state()
    assert state["good"] is None and state["sha256"] is None
    assert "cannot parse config" in state["error"]["message"]
    assert state["error"]["since"] == "2026-12-05T15:00:00Z"
    out = capsys.readouterr().out
    assert "level=ERROR" in out and "no good config loaded yet" in out
    assert "stop requested" not in out
    assert not (paths.home() / ".mngr").exists()


def test_unwritable_mngr_config_exits_2(live, monkeypatch, capsys, events_lines):
    def fail():
        raise OSError("read-only file system")

    monkeypatch.setattr(dispatcher, "write_mngr_config", fail)
    h = Harness(monkeypatch, Agent(), T0 + 1500)
    assert h.run() == 2
    out = capsys.readouterr().out
    assert 'level=ERROR msg="cannot write mngr config: read-only file system"' in out
    assert types_of(events_lines) == []
    assert h.agent.calls == []


# --- tick: critical section and harness errors ---------------------------------------------


def tick(agent, reset, *, dry=False, guard=None):
    cfg = parse_config({"dispatcher": {"dry_run": dry}})
    out = io.StringIO()
    clock = Clock()
    res = dispatcher.tick(
        cfg,
        now=T0,
        out=out,
        runner=agent,
        sources=[Source(clock, reset)],
        guard_critical=guard,
    )
    return res, out.getvalue()


class Guard:
    """Records guard_critical calls and the flag seen inside start/stop."""

    def __init__(self, agent: Agent):
        self.calls: list[bool] = []
        self.on = False
        self.seen: list[bool] = []
        agent.on_start = agent.on_stop = lambda: self.seen.append(self.on)

    def __call__(self, value: bool):
        self.calls.append(value)
        self.on = value


def test_start_runs_inside_the_critical_section(events_lines):
    agent = Agent()
    guard = Guard(agent)
    res, _ = tick(agent, T0 + 1500, guard=guard)
    assert (res.ok, res.action) == (True, "start")
    assert guard.calls == [True, False] and guard.seen == [True]
    (ev,) = [e for e in events_lines() if e["type"] == "agent.started"]
    assert ev["source"] == "dispatcher"
    assert ev["data"] == {"agent": NAME, "reasons": ["start_ok"], "probe": False}


def test_stop_runs_inside_the_critical_section(events_lines):
    agent = Agent("RUNNING")
    guard = Guard(agent)
    res, _ = tick(agent, T0 + 300, guard=guard)
    assert res.action == "stop"
    assert guard.calls == [True, False] and guard.seen == [True]
    (ev,) = [e for e in events_lines() if e["type"] == "agent.stopped"]
    assert ev["source"] == "dispatcher"
    assert ev["data"] == {"agent": NAME, "reasons": ["reset_imminent"]}


def test_no_critical_section_without_an_action():
    agent = Agent("RUNNING")
    guard = Guard(agent)
    res, _ = tick(agent, T0 + 1500, guard=guard)
    assert res.action == "none" and guard.calls == []


def test_failed_start_leaves_the_critical_section_and_records_no_run(events_lines):
    agent = Agent()
    agent.fail_start = True
    guard = Guard(agent)
    res, out = tick(agent, T0 + 1500, guard=guard)
    assert res.ok is False
    assert res.open5 == 1500
    assert guard.calls == [True, False]
    assert out == ('timestamp=2026-12-05T15:00:00Z decision=ERROR reason="mngr start failed"\n')
    assert not (paths.state_dir() / "run.json").exists()
    assert types_of(events_lines) == ["error"]


def test_failed_stop_keeps_the_run_recorded(events_lines):
    agent = Agent("RUNNING")
    agent.fail_stop = True
    guard = Guard(agent)
    res, out = tick(agent, T0 + 300, guard=guard)
    assert res.ok is False and res.open5 == 300
    assert guard.calls == [True, False]
    assert 'reason="mngr stop failed"' in out
    # The observed run is still on record: no stop happened.
    assert run_json()["started_at"] == T0
    assert "agent.stopped" not in types_of(events_lines)


def test_unreadable_agent_state_is_an_error_tick(events_lines):
    agent = Agent()
    agent.fail_state = True
    res, out = tick(agent, T0 + 1500)
    assert (res.ok, res.decision, res.action, res.open5) == (False, "ERROR", "none", 1500)
    assert agent.calls == [("state", NAME)]
    assert out == 'timestamp=2026-12-05T15:00:00Z decision=ERROR reason="mngr list failed"\n'
    assert res.line == out.strip()
    (ev,) = events_lines()
    assert (ev["type"], ev["source"]) == ("error", "dispatcher")
    assert ev["data"] == {"where": "dispatcher", "message": "mngr list failed"}


def test_failed_usage_read_is_an_error_tick_without_open5():
    source = Source(Clock(), T0 + 1500)
    source.fail = True
    out = io.StringIO()
    cfg = parse_config({})
    res = dispatcher.tick(cfg, now=T0, out=out, runner=Agent(), sources=[source])
    assert (res.ok, res.open5) == (False, None)
    assert 'reason="mngr usage failed"' in out.getvalue()


def test_config_error_without_a_config_is_an_error_tick(tmp_path, monkeypatch):
    bad = tmp_path / "bad.toml"
    bad.write_text("[dispatcher\n")
    monkeypatch.setenv("SPARE_CHANGE_CONFIG", str(bad))
    out = io.StringIO()
    res = dispatcher.tick(None, now=T0, out=out)
    assert res.ok is False
    assert "cannot parse config" in out.getvalue()
    assert res.line == out.getvalue().strip()


def test_tick_needs_a_time():
    with pytest.raises(TypeError, match="needs now or clock"):
        dispatcher.tick(parse_config({}))


def test_distinct_errors_each_get_an_event(events_lines):
    for msg in ("first failure", "second failure"):
        res = dispatcher._error(msg, io.StringIO(), T0)
        assert res.ok is False
    assert [e["data"]["message"] for e in events_lines()] == ["first failure", "second failure"]


# --- tick: the log line and the decision event ----------------------------------------------


@pytest.mark.parametrize("dry", [False, True])
def test_log_line_dry_run_value(dry, events_lines):
    agent = Agent("RUNNING")
    res, out = tick(agent, T0 + 1500, dry=dry)
    want = "true" if dry else "false"
    assert f" dry_run={want} " in out
    assert res.line == out.strip()
    assert res.open5 == 1500
    (ev,) = [e for e in events_lines() if e["type"] == "dispatcher.decision"]
    assert ev["source"] == "dispatcher"
    assert {k: ev["data"][k] for k in ("decision", "state", "action", "dry_run")} == {
        "decision": "START",
        "state": "RUNNING",
        "action": "none",
        "dry_run": dry,
    }


def test_log_line_pinned():
    _res, out = tick(Agent("RUNNING"), T0 + 1500)
    assert out == (
        "timestamp=2026-12-05T15:00:00Z decision=START state=RUNNING action=none dry_run=false"
        " reasons=start_ok el5=91.7 u5=10 open=1500 elw=50 uw=10 age=1 src=mngr\n"
    )
    assert (paths.state_dir() / "dispatcher.json").exists()


@pytest.mark.parametrize("dry", [False, True])
def test_nodata_line_and_event(dry, events_lines):
    class Empty:
        name = "test"
        provides_quota = True

        def read(self):
            return None

    cfg = parse_config({"dispatcher": {"dry_run": dry}})
    out = io.StringIO()
    res = dispatcher.tick(cfg, now=T0, out=out, runner=Agent(), sources=[Empty()])
    want = "true" if dry else "false"
    assert out.getvalue() == (
        f"timestamp=2026-12-05T15:00:00Z decision=NODATA state=n/a action=none dry_run={want}"
        ' reasons=nodata reason="no claude usage data yet"\n'
    )
    assert (res.ok, res.decision, res.line) == (True, "NODATA", out.getvalue().strip())
    (ev,) = events_lines()
    assert ev["type"] == "dispatcher.decision" and ev["source"] == "dispatcher"
    assert ev["data"] == {
        "decision": "NODATA",
        "reasons": ["nodata"],
        "state": "n/a",
        "action": "none",
        "dry_run": dry,
        "metrics": {},
    }


# --- run.json -------------------------------------------------------------------------------


def test_observed_start_records_the_window(events_lines):
    tick(Agent("RUNNING"), T0 + 1500)
    run = run_json()
    assert run == {
        "started_at": T0,
        "run_window_reset": T0 + 1500,
        "probe": False,
        "observed": True,
    }


def test_observed_running_probe_with_fresh_data_is_no_longer_a_probe():
    paths.write_json(paths.state_dir() / "run.json", {"started_at": T0 - 60, "probe": True})
    tick(Agent("RUNNING"), T0 + 1500)
    assert run_json()["probe"] is False


def test_stop_clears_the_run():
    paths.write_json(
        paths.state_dir() / "run.json",
        {"started_at": T0 - 60, "probe": True, "observed": True, "run_window_reset": T0 + 300},
    )
    res, _ = tick(Agent("RUNNING"), T0 + 300)
    assert res.action == "stop"
    assert run_json() == {"started_at": None, "probe": False, "observed": False}


def test_started_overwrites_old_flags():
    path = paths.state_dir() / "run.json"
    paths.write_json(path, {"observed": True, "probe": True, "last_probe_at": T0 - 999})
    rs = dispatcher.RunState()
    rs.started(T0, Decision("START", ["start_ok"]), None)
    assert run_json() == {
        "started_at": T0,
        "run_window_reset": None,
        "probe": False,
        "observed": False,
    }


def test_observed_stop_clears_the_run_on_disk(events_lines):
    path = paths.state_dir() / "run.json"
    paths.write_json(
        path,
        {"started_at": T0 - 60, "probe": True, "observed": True, "run_window_reset": T0 + 300},
    )
    rs = dispatcher.RunState()
    out = rs.observe("STOPPED", T0, True)
    assert out == [("agent.stopped", {"reasons": ["observed_not_running"], "state": "STOPPED"})]
    assert run_json() == {"started_at": None, "probe": False, "observed": False}


def test_observed_start_with_stale_data_is_not_a_probe():
    rs = dispatcher.RunState()
    rs.observe("RUNNING", T0, False, Source(Clock(), T0 + 900).read())
    assert run_json() == {
        "started_at": T0,
        "run_window_reset": T0 + 900,
        "probe": False,
        "observed": True,
    }


def test_observed_stop_of_a_run_without_a_window(events_lines):
    # run.json from an older version has no run_window_reset.
    paths.write_json(paths.state_dir() / "run.json", {"started_at": T0 - 60})
    res, _ = tick(Agent("STOPPED"), T0 + 1500, dry=True)
    assert res.ok
    assert run_json() == {"started_at": None, "probe": False, "observed": False}
    (ev,) = [e for e in events_lines() if e["type"] == "agent.stopped"]
    assert ev["source"] == "dispatcher"
    assert ev["data"] == {"reasons": ["observed_not_running"], "state": "STOPPED"}


@pytest.mark.parametrize(
    ("data", "state", "fresh"),
    [
        ({}, "STOPPED", True),  # nothing running, nothing recorded
        ({"started_at": T0 - 60, "probe": False}, "RUNNING", True),  # known run, no probe
        ({"started_at": T0 - 60, "probe": True}, "RUNNING", False),  # probe, data still stale
        ({"probe": True}, "STOPPED", True),  # a probe flag of a stopped agent stays
    ],
)
def test_observe_without_a_change_writes_nothing(data, state, fresh):
    rs = dispatcher.RunState()
    rs.data = dict(data)
    assert rs.observe(state, T0, fresh) == []
    assert rs.data == data
    assert not (paths.state_dir() / "run.json").exists()


def test_probe_cleared_on_disk_once_data_is_fresh():
    rs = dispatcher.RunState()
    rs.data = {"started_at": T0 - 60, "probe": True}
    rs.observe("RUNNING", T0, True)
    assert run_json() == {"started_at": T0 - 60, "probe": False}


def test_info_carries_the_run_fields():
    path = paths.state_dir() / "run.json"
    paths.write_json(
        path, {"started_at": T0, "probe": True, "cap_until": T0 + 9, "cap_run_started_at": T0 - 9}
    )
    assert dispatcher.RunState().info("WAITING") == RunInfo(
        running=True, started_at=T0, probe=True, cap_until=T0 + 9, cap_run_started_at=T0 - 9
    )


def test_cap_stop_records_the_cap():
    rs = dispatcher.RunState()
    rs.data = {"started_at": T0 - 3600, "run_window_reset": T0 + 600}
    reading = Source(Clock(), T0 + 600).read()
    rs.stopped(T0, Decision("STOP", ["run_time_cap"]), reading)
    assert run_json() == {
        "started_at": None,
        "probe": False,
        "observed": False,
        "cap_until": T0 + 600,
        "cap_run_started_at": T0 - 3600,
    }


def test_schedule_only_cap_stop_is_one_nominal_period():
    rs = dispatcher.RunState()
    rs.data = {"started_at": T0 - 3600}
    rs.stopped(T0, Decision("STOP", ["run_time_cap", "schedule_only"]), None)
    data = run_json()
    assert (data["cap_until"], data["cap_run_started_at"]) == (
        T0 - 3600 + FIVE_HOUR_SECONDS,
        T0 - 3600,
    )


def test_other_stops_record_no_cap():
    rs = dispatcher.RunState()
    rs.data = {"started_at": T0 - 3600}
    rs.stopped(T0, Decision("STOP", ["reset_imminent"]), Source(Clock(), T0 + 300).read())
    assert "cap_until" not in run_json()


# --- loop helpers ---------------------------------------------------------------------------


def test_decision_log_heartbeat_boundary(tmp_path):
    log = dispatcher.DecisionLog(tmp_path / "d.json")
    assert log.should_emit("k", T0)
    assert not log.should_emit("k", T0 + 3599.5)
    assert log.should_emit("k", T0 + 3600)


def test_decision_log_entry_without_a_time(tmp_path):
    path = tmp_path / "d.json"
    paths.write_json(path, {"key": "k"})
    assert dispatcher.DecisionLog(path).should_emit("k", 3600.5)


def test_next_sleep_values():
    cfg = parse_config({"dispatcher": {"interval_seconds": 120}})
    assert dispatcher.next_sleep(cfg, None) == 120
    assert dispatcher.next_sleep(cfg, 0) == 120
    assert dispatcher.next_sleep(cfg, 0.5) == dispatcher.MIN_SLEEP_SECONDS
    assert dispatcher.next_sleep(cfg, 150) == 90
    assert dispatcher.next_sleep(None, 150) == 300
