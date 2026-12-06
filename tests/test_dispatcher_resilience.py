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
