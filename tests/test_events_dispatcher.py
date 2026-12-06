"""Event log, dispatcher run state, decision event dedupe, status and agent args."""

from __future__ import annotations

import io
import json
import stat
from pathlib import Path

import pytest

from spare_change import agent, dispatcher, events, paths, status
from spare_change.config import parse_config

FX = Path(__file__).resolve().parent / "fixtures"
NOW = 1_796_400_000.0


def usage(u5=10.0, open5=600, uw=10.0, elw=50.0, age=0, now=NOW):
    week = 7 * 24 * 3600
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
                        "resets_at": now + open5,
                        "window_seconds": 18000,
                    },
                    "seven_day": {
                        "used_percentage": uw,
                        "resets_at": now + week * (1 - elw / 100),
                        "window_seconds": week,
                    },
                }
            ],
        }
    )


# --- events ------------------------------------------------------------------------


def test_emit_shape(events_lines):
    ev = events.emit("task.picked", {"repo": "o/r"}, source="cli", ts=NOW)
    assert set(ev) == {"ts", "type", "source", "data"}
    assert events_lines() == [ev]
    assert ev["ts"] == "2026-12-04T16:00:00Z"


def test_emit_defaults_to_the_entry_point_clock(fixed_clock):
    fixed_clock.t = NOW + 61
    assert events.emit("task.picked", {})["ts"] == "2026-12-04T16:01:01Z"


def test_emit_rejects_bad_type():
    with pytest.raises(ValueError):
        events.emit("Bad Type")


def test_redaction(monkeypatch, events_lines, fixed_clock):
    monkeypatch.setenv("GH_TOKEN", "plain-secret-value-123")
    events.emit(
        "error",
        {
            "a": "sk-ant-oat01-abcdef",
            "b": "github_pat_11ABC_def",
            "c": "ghp_" + "x" * 30,
            "d": "https://user:pw@github.com/o/r",
            "e": "plain-secret-value-123",
        },
    )
    text = json.dumps(events_lines())
    for leak in ("sk-ant-oat", "github_pat_", "ghp_", "user:pw", "plain-secret-value-123"):
        assert leak not in text


def test_rotation(monkeypatch, fixed_clock):
    monkeypatch.setattr(events, "MAX_BYTES", 200)
    for i in range(20):
        events.emit("error", {"i": i, "pad": "x" * 50})
    path = paths.events_file()
    assert path.exists()
    assert path.with_name("events.jsonl.1").exists()
    assert not path.with_name(f"events.jsonl.{events.KEEP + 1}").exists()
    assert path.stat().st_size < 400


def test_cli_event_emit(run_cli, events_lines, fixed_clock):
    rc, _, _ = run_cli("event", "emit", "task.note", "--data", '{"msg": "hi"}', "--source", "agent")
    assert rc == 0
    assert events_lines()[-1]["data"] == {"msg": "hi"}
    assert events_lines()[-1]["source"] == "agent"
    rc, _, err = run_cli("event", "emit", "x", "--data", "[1]")
    assert rc == 2
    assert "JSON object" in err
    rc, _, err = run_cli("event", "emit", "x", "--data", "{nope")
    assert rc == 2


# --- dispatcher --------------------------------------------------------------------


def run_tick(cfg_dict=None, text=None, state="STOPPED", mngr=None, now=None):
    cfg = parse_config(cfg_dict or {})
    out = io.StringIO()
    res = dispatcher.tick(
        cfg, mngr, usage_text=text or usage(), agent_state=state, now=now or NOW, out=out
    )
    return res, out.getvalue()


def test_decision_event_only_on_change(events_lines):
    run_tick()
    run_tick()
    decisions = [e for e in events_lines() if e["type"] == "dispatcher.decision"]
    assert len(decisions) == 1
    assert decisions[0]["data"]["decision"] == "START"
    assert decisions[0]["data"]["reasons"] == ["start_ok"]
    run_tick(text=usage(u5=90))
    decisions = [e for e in events_lines() if e["type"] == "dispatcher.decision"]
    assert len(decisions) == 2


def test_decision_heartbeat_hourly(events_lines):
    for t in (NOW, NOW + 3599, NOW + 3601):
        run_tick(text=usage(now=t), now=t)
    decisions = [e for e in events_lines() if e["type"] == "dispatcher.decision"]
    assert [e["ts"] for e in decisions] == ["2026-12-04T16:00:00Z", "2026-12-04T17:00:01Z"]


def test_log_line_has_reasons():
    res, out = run_tick(text=usage(open5=7200))
    assert res.ok
    assert " decision=STOP " in out
    assert " reasons=window_not_near_reset " in out
    assert " dry_run=true " in out


class RecordingMngr:
    def __init__(self):
        self.calls = []

    def start(self, name, msg):
        self.calls.append(("start", name))

    def stop(self, name):
        self.calls.append(("stop", name))


def test_live_start_records_run_and_event(events_lines):
    m = RecordingMngr()
    res, _ = run_tick({"dispatcher": {"dry_run": False}}, mngr=m)
    assert res.action == "start"
    assert m.calls == [("start", "spare-change")]
    run = json.loads((paths.state_dir() / "run.json").read_text())
    assert run["started_at"] == NOW
    assert run["probe"] is False
    started = [e for e in events_lines() if e["type"] == "agent.started"]
    assert started[0]["data"]["reasons"] == ["start_ok"]


def test_run_time_cap_stop_then_cooldown(events_lines):
    # A run that is capped inside the window it started in blocks further
    # starts until that window resets.
    m = RecordingMngr()
    live = {"dispatcher": {"dry_run": False}, "budget": {"max_run_minutes": 10}}
    reset = NOW + 1500
    run_tick(live, text=usage(open5=1500), mngr=m)
    later = NOW + 11 * 60
    res, out = run_tick(
        live, text=usage(now=later, open5=reset - later), state="RUNNING", mngr=m, now=later
    )
    assert res.action == "stop"
    assert "run_time_cap" in out
    stopped = [e for e in events_lines() if e["type"] == "agent.stopped"]
    assert "run_time_cap" in stopped[0]["data"]["reasons"]
    run = json.loads((paths.state_dir() / "run.json").read_text())
    assert run["cap_until"] == reset
    assert run["cap_run_started_at"] == NOW
    t = later + 60
    res, out = run_tick(live, text=usage(now=t, open5=reset - t), state="STOPPED", mngr=m, now=t)
    assert res.decision == "KEEP"
    assert "reasons=run_time_cap" in out


def test_run_time_cap_charged_to_the_window_the_run_started_in(events_lines):
    # A run that started 10 minutes before a reset and was capped in the next
    # window: the cooldown ends at the reset it ran into, so a later START in
    # the new window is not blocked by run_time_cap.
    m = RecordingMngr()
    live = {"dispatcher": {"dry_run": False}}
    run_tick(live, mngr=m)  # START at NOW; window resets at NOW + 600
    later = NOW + 121 * 60
    new_reset = NOW + 600 + 18000
    res, out = run_tick(
        live, text=usage(now=later, open5=new_reset - later), state="RUNNING", mngr=m, now=later
    )
    assert res.action == "stop" and "run_time_cap" in out
    run = json.loads((paths.state_dir() / "run.json").read_text())
    assert run["cap_until"] == NOW + 600
    t = new_reset - 1000
    res, out = run_tick(live, text=usage(now=t, open5=1000), state="STOPPED", mngr=m, now=t)
    assert res.decision == "START" and res.action == "start"


def test_observed_running_agent_gets_run_start():
    run_tick(state="RUNNING")
    run = json.loads((paths.state_dir() / "run.json").read_text())
    assert run["started_at"] == NOW
    assert run["observed"] is True


def test_observed_stop_clears_run(events_lines):
    run_tick(state="RUNNING")
    run_tick(state="STOPPED")
    stopped = [e for e in events_lines() if e["type"] == "agent.stopped"]
    assert stopped[0]["data"]["reasons"] == ["observed_not_running"]


def test_stale_projected_probe_records_probe():
    m = RecordingMngr()
    stale = usage(open5=600, age=3 * 3600)
    res, out = run_tick({"dispatcher": {"dry_run": False}}, text=stale, mngr=m)
    assert res.action == "start"
    assert "stale_projected" in out
    run = json.loads((paths.state_dir() / "run.json").read_text())
    assert run["probe"] is True
    assert "last_probe_at" not in run


def test_stale_window_reset_does_not_start():
    m = RecordingMngr()
    stale = usage(open5=-600, age=3 * 3600)
    res, out = run_tick({"dispatcher": {"dry_run": False}}, text=stale, mngr=m)
    assert res.decision == "KEEP"
    assert res.action == "none"
    assert "reasons=window_unknown,stale_data" in out


def test_running_states_are_stopped():
    for state in ("RUNNING", "WAITING", "RUNNING_BACKGROUND"):
        assert dispatcher.plan_action("STOP", state) == "stop"
    assert dispatcher.plan_action("STOP", "RUNNING_UNKNOWN_AGENT_TYPE") == "none"


def test_error_event_deduped(events_lines):
    out = io.StringIO()
    for _ in range(3):
        dispatcher.tick(parse_config({}), usage_text="{", agent_state="STOPPED", now=NOW, out=out)
    assert len([e for e in events_lines() if e["type"] == "error"]) == 1
    assert out.getvalue().count("decision=ERROR") == 3


def test_write_mngr_config(monkeypatch, tmp_path):
    monkeypatch.setenv("MNGR_HOST_DIR", str(tmp_path / "mngr"))
    p = dispatcher.write_mngr_config()
    assert p == tmp_path / "mngr" / "profiles" / "spare-change" / "settings.toml"
    assert 'update_policy = "NEVER"' in p.read_text()
    (tmp_path / "mngr" / "config.toml").write_text('profile = "other"\n')
    assert dispatcher.write_mngr_config().parent.name == "other"


def test_startup_summary_redacts(monkeypatch, capsys):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-secretvalue")
    dispatcher.startup_summary(parse_config({}), NOW)
    out = capsys.readouterr().out
    assert "sk-ant-oat" not in out
    assert "CLAUDE_CODE_OAUTH_TOKEN=set(env, 24 chars)" in out
    assert "GH_TOKEN" not in out


def test_startup_summary_warns_about_gh_token_here(monkeypatch, capsys):
    monkeypatch.setenv("GH_TOKEN", "ghp_" + "x" * 36)
    dispatcher.startup_summary(parse_config({}), NOW)
    out = capsys.readouterr().out
    assert "GH_TOKEN is set in this container" in out and "ghp_" not in out


def test_claude_token_from_file(monkeypatch, tmp_path, capsys):
    from spare_change import tokens

    f = tmp_path / "claude"
    f.write_text("sk-ant-oat01-fromfile\n")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN_FILE", str(f))
    assert tokens.read_secret("CLAUDE_CODE_OAUTH_TOKEN") == "sk-ant-oat01-fromfile"
    assert tokens.source("CLAUDE_CODE_OAUTH_TOKEN") == "set(file, 21 chars)"
    assert capsys.readouterr().err == ""


# --- status and agent ----------------------------------------------------------------


def test_status_render(fixed_clock):
    cfg = parse_config({"repos": [{"name": "o/r"}]})
    out = io.StringIO()
    text = (FX / "real-snapshot.json").read_text()
    assert status.render(cfg, out, usage_text=text, agent_state="MISSING") == 0
    s = out.getvalue()
    for section in ("== config", "== usage", "== agent", "== decision", "== triage"):
        assert section in s
    assert "reasons:" in s
    assert "o/r: priority=1 mode=triage triaged=0" in s


def test_agent_create_args_pass_tokens_by_name():
    cfg = parse_config({"method": {"model": "sonnet"}})
    env = {
        "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-x",
        "GH_TOKEN": "ghp_y",
        "SPARE_CHANGE_CONFIG": "/c",
        "SPARE_CHANGE_CAPABILITY": "sccap_z",
    }
    args = agent.create_args(cfg, env)
    joined = " ".join(args)
    assert "sk-ant" not in joined
    assert "ghp_" not in joined and "sccap_" not in joined
    assert "--pass-env GH_TOKEN" not in joined
    for var in ("CLAUDE_CODE_OAUTH_TOKEN", "SPARE_CHANGE_CONFIG", "SPARE_CHANGE_CAPABILITY"):
        assert f"--pass-env {var}" in joined
    assert args[-3:] == ["--", "--model", "sonnet"]
    assert "spare-change-triage" in args[args.index("--message") + 1]
    assert f"PATH={agent.AGENT_PATH}" in args
    no_gh = agent.create_args(cfg, {"CLAUDE_CODE_OAUTH_TOKEN": "x"})
    assert "GH_TOKEN" not in no_gh


def test_wrappers_call_guard():
    root = Path(__file__).resolve().parent.parent
    expected = {"gh": "spare-change gh ", "git": "spare-change guard git "}
    for tool, call in expected.items():
        p = root / "guard" / tool
        assert p.stat().st_mode & stat.S_IXUSR
        assert call in p.read_text()


def test_mngr_usage_passes_stale_after():
    import subprocess

    from spare_change.mngr import Mngr

    seen = []

    def runner(argv, **kw):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, '{"sources": []}', "warning")

    Mngr(binary="mngr", runner=runner).usage(1800)
    assert seen == [["mngr", "usage", "--format", "json", "--stale-after", "1800"]]
