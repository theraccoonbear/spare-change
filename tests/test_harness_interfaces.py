"""The quota source and agent runner interfaces, with fakes."""

from __future__ import annotations

import io
import json
import subprocess
from datetime import UTC, datetime

import pytest

from spare_change import agent, dispatcher, status
from spare_change.config import ConfigError, parse_config
from spare_change.decide import KEEP, START, STOP, RunInfo, decide_schedule_only
from spare_change.errors import HarnessError
from spare_change.mngr import Mngr
from spare_change.quota import (
    ClaudeMngrQuota,
    HostStatuslineQuota,
    NullQuota,
    QuotaSource,
    merge_readings,
    schedule_only,
)
from spare_change.runner import AgentRunner, CreateSpec, MngrRunner, mngr_create_args
from spare_change.usage import merge, parse_usage
from test_host_usage import NOW, host_doc, mngr_text

# NOW is 2026-12-04 ~ 22:40 UTC.
HOUR = datetime.fromtimestamp(NOW, UTC).hour


def hours(before=1, after=1):
    """An HH:MM range around NOW, in UTC."""
    return f"{(HOUR - before) % 24:02d}:00-{(HOUR + after) % 24:02d}:00"


def far_hours():
    return f"{(HOUR + 6) % 24:02d}:00-{(HOUR + 8) % 24:02d}:00"


def cfg_utc(live=False, **schedule):
    return parse_config(
        {"schedule": {"timezone": "UTC", **schedule}, "dispatcher": {"dry_run": not live}}
    )


class FakeRunner:
    def __init__(self, state="STOPPED"):
        self.calls: list[tuple] = []
        self._state = state

    def create(self, spec, cwd):
        self.calls.append(("create", spec, cwd))
        return subprocess.CompletedProcess([], 0, "", "")

    def start(self, name, resume_message):
        self.calls.append(("start", name, resume_message))

    def stop(self, name):
        self.calls.append(("stop", name))

    def state(self, name):
        return self._state

    def destroy(self, name):
        self.calls.append(("destroy", name))


class FakeQuota:
    provides_quota = True

    def __init__(self, name, text=None, error=None):
        self.name = name
        self.text = text
        self.error = error

    def read(self):
        if self.error:
            raise HarnessError(self.error)
        return parse_usage(self.text) if self.text else None


def test_fakes_satisfy_the_interfaces():
    assert isinstance(FakeRunner(), AgentRunner)
    assert isinstance(FakeQuota("x"), QuotaSource)
    assert isinstance(NullQuota(), QuotaSource)
    assert isinstance(MngrRunner(parse_config({})), AgentRunner)


# --- quota sources ---------------------------------------------------------------


def test_merge_readings_matches_two_way_merge():
    a = parse_usage(mngr_text(age=600))
    b = parse_usage(mngr_text(age=60, u5=40.0))
    assert merge_readings([a, b]) == merge(a, b)
    assert merge_readings([b, a]) == merge(b, a)
    assert merge_readings([None, None]) is None
    assert merge_readings([None, a]) == a
    assert merge_readings([]) is None


def test_merge_readings_first_source_wins_ties():
    a = parse_usage(mngr_text(age=60, u5=10.0))
    b = parse_usage(mngr_text(age=60, u5=40.0))
    assert merge_readings([a, b]).five_hour.used == 10.0


def test_claude_mngr_quota_reads_usage_text_and_mngr():
    q = ClaudeMngrQuota(Mngr(), 1800, usage_text=mngr_text(age=5))
    assert q.read().source == "mngr"

    class M:
        def usage(self, stale):
            self.stale = stale
            return mngr_text(age=5, u5=33.0)

    m = M()
    assert ClaudeMngrQuota(m, 1800).read().five_hour.used == 33.0
    assert m.stale == 1800


def test_claude_mngr_quota_none_without_claude_source():
    assert ClaudeMngrQuota(Mngr(), 1800, usage_text=json.dumps({"sources": []})).read() is None


def test_host_statusline_quota(tmp_path):
    path = tmp_path / "latest.json"
    assert HostStatuslineQuota(path).read() is None
    assert HostStatuslineQuota("").read() is None
    path.write_text(json.dumps(host_doc(age=30, u5=12.0)))
    r = HostStatuslineQuota(path).read()
    assert r.source == "host" and r.five_hour.used == 12.0


def test_null_quota():
    n = NullQuota()
    assert n.read() is None
    assert not n.provides_quota
    assert schedule_only([n, NullQuota()])
    assert schedule_only([])
    assert not schedule_only([n, FakeQuota("x")])


def test_tick_merges_a_list_of_sources():
    cfg = parse_config({})
    out = io.StringIO()
    res = dispatcher.tick(
        cfg,
        sources=[
            FakeQuota("a", mngr_text(age=600, u5=10.0)),
            FakeQuota("b", mngr_text(age=5, u5=20.0)),
        ],
        runner=FakeRunner(),
        now=NOW,
        out=out,
    )
    assert res.ok and "src=mngr" in res.line
    assert "u5=20" in res.line


def test_tick_source_error_is_an_error_tick():
    out = io.StringIO()
    res = dispatcher.tick(
        parse_config({}),
        sources=[FakeQuota("a", error="boom")],
        runner=FakeRunner(),
        now=NOW,
        out=out,
    )
    assert not res.ok
    assert "boom" in res.line


# --- schedule-only mode ----------------------------------------------------------


def test_schedule_only_decisions():
    cfg = cfg_utc(active_hours=[hours()])
    assert decide_schedule_only(cfg, NOW).decision == START
    assert decide_schedule_only(cfg, NOW).reasons == ["schedule_only"]
    out = cfg_utc(active_hours=[far_hours()])
    d = decide_schedule_only(out, NOW)
    assert d.decision == STOP
    assert d.reasons == ["outside_active_hours", "schedule_only"]


def test_schedule_only_outside_active_hours_stops_a_running_agent():
    cfg = cfg_utc(active_hours=[far_hours()])
    d = decide_schedule_only(cfg, NOW, RunInfo(running=True, started_at=NOW - 60))
    assert d.decision == STOP
    assert "outside_active_hours" in d.reasons


def test_schedule_only_uses_open_window_hours_when_set():
    cfg = cfg_utc(active_hours=[hours(3, 3)], open_window_hours=[far_hours()])
    d = decide_schedule_only(cfg, NOW)
    assert d.decision == STOP
    assert "outside_open_window_hours" in d.reasons
    cfg = cfg_utc(open_window_hours=[hours()])
    assert decide_schedule_only(cfg, NOW).decision == START


def test_schedule_only_needs_a_schedule():
    d = decide_schedule_only(cfg_utc(), NOW)
    assert d.decision == KEEP
    assert d.reasons == ["no_schedule", "schedule_only"]


def test_schedule_only_max_run_minutes_stops_and_holds_off():
    cfg = cfg_utc(active_hours=[hours()])
    cap = cfg.budget.max_run_minutes * 60
    d = decide_schedule_only(cfg, NOW, RunInfo(running=True, started_at=NOW - cap - 1))
    assert d.decision == STOP and "run_time_cap" in d.reasons
    held = decide_schedule_only(cfg, NOW, RunInfo(cap_until=NOW + 100))
    assert held.decision == KEEP and "run_time_cap" in held.reasons


def test_schedule_only_paused():
    cfg = cfg_utc(active_hours=[hours()], pause_until="2099-01-01")
    d = decide_schedule_only(cfg, NOW, RunInfo(running=True, started_at=NOW))
    assert d.decision == STOP and "paused" in d.reasons


def tick_null(cfg, runner, state="STOPPED"):
    out = io.StringIO()
    res = dispatcher.tick(
        cfg, sources=[NullQuota()], runner=runner, agent_state=state, now=NOW, out=out
    )
    return res, out.getvalue()


def test_tick_schedule_only_starts_inside_the_schedule():
    cfg = cfg_utc(live=True, active_hours=[hours()])
    runner = FakeRunner()
    res, text = tick_null(cfg, runner)
    assert res.ok and res.decision == START and res.action == "start"
    assert runner.calls == [("start", "spare-change", dispatcher.RESUME_MESSAGE)]
    assert "reasons=schedule_only" in text and "src=none" in text


def test_tick_schedule_only_never_starts_outside_the_schedule():
    cfg = cfg_utc(live=True, active_hours=[far_hours()])
    runner = FakeRunner()
    res, _ = tick_null(cfg, runner)
    assert res.decision == STOP and res.action == "none" and runner.calls == []


def test_tick_schedule_only_stops_a_running_agent_at_the_run_cap():
    cfg = cfg_utc(live=True, active_hours=[hours()])
    state = dispatcher.RunState()
    state.data.update(started_at=NOW - cfg.budget.max_run_minutes * 60 - 5)
    state.save()
    runner = FakeRunner("RUNNING")
    res, _ = tick_null(cfg, runner, "RUNNING")
    assert res.decision == STOP and res.action == "stop"
    assert runner.calls == [("stop", "spare-change")]
    # No reading: the run's window is unknown, so the cooldown lasts one
    # nominal 5-hour period from the capped run's start.
    started = NOW - cfg.budget.max_run_minutes * 60 - 5
    assert dispatcher.RunState().data["cap_until"] == started + 5 * 3600
    assert dispatcher.RunState().data["cap_run_started_at"] == started


def test_status_schedule_only(fixed_clock):
    cfg = cfg_utc(active_hours=[hours()])
    out = io.StringIO()
    fixed_clock.t = NOW
    status.render(
        cfg,
        out,
        agent_state="STOPPED",
        broker_info=lambda: {"name": "x", "role": "reader"},
        sources=[NullQuota()],
        runner=FakeRunner(),
    )
    text = out.getvalue()
    assert "quota: none (schedule-only mode)" in text
    assert "decision: START" in text and "reasons: schedule_only" in text


# --- agent runner ----------------------------------------------------------------


def test_runner_defaults_map_to_the_current_values():
    cfg = parse_config({})
    assert cfg.agent.harness == "claude-code"
    assert cfg.agent.type == "claude"
    assert cfg.agent.args == ["--model", "{model}"]
    spec = CreateSpec("a", "hello", ["X"], [("K", "V")], model="opus")
    assert mngr_create_args(cfg, spec) == [
        "a", "--type", "claude", "--transfer", "none",
        "--no-ensure-clean", "--no-connect", "--yes",
        "--pass-env", "X", "--env", "K=V", "--message", "hello", "--", "--model", "opus",
    ]  # fmt: skip


def test_runner_type_and_args_come_from_config():
    cfg = parse_config({"agent": {"type": "other", "args": ["--m", "{model}", "--flag"]}})
    args = mngr_create_args(cfg, CreateSpec("a", "m", model="sonnet"))
    assert args[args.index("--type") + 1] == "other"
    assert args[-4:] == ["--", "--m", "sonnet", "--flag"]


def test_config_rejects_an_unknown_harness():
    with pytest.raises(ConfigError, match=r"agent\.harness"):
        parse_config({"agent": {"harness": "nope"}})


def test_mngr_runner_delegates():
    calls = []

    class M:
        def start(self, name, msg):
            calls.append(("start", name, msg))

        def stop(self, name):
            calls.append(("stop", name))

        def state(self, name):
            return "RUNNING"

        def destroy(self, name):
            calls.append(("destroy", name))

        def create(self, args, cwd):
            calls.append(("create", args, cwd))
            return subprocess.CompletedProcess([], 0, "", "")

    r = MngrRunner(parse_config({}), M())
    r.start("a", "go")
    r.stop("a")
    r.destroy("a")
    assert r.state("a") == "RUNNING"
    r.create(CreateSpec("a", "m", model="x"), "/ws")
    assert [c[0] for c in calls] == ["start", "stop", "destroy", "create"]
    assert calls[3][1][:3] == ["a", "--type", "claude"] and calls[3][2] == "/ws"


def test_mngr_destroy_runs_mngr_destroy():
    seen = []

    def runner(argv, **kw):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    Mngr(binary="mngr", runner=runner).destroy("a")
    assert seen == [["mngr", "destroy", "a"]]


def test_create_args_equal_the_runner_output():
    cfg = parse_config({})
    env = {"CLAUDE_CODE_OAUTH_TOKEN": "x", "SPARE_CHANGE_CAPABILITY": "c"}
    assert agent.create_args(cfg, env, "n", "o/r#1", True, "opus") == mngr_create_args(
        cfg, agent.create_spec(cfg, env, "n", "o/r#1", True, "opus")
    )
