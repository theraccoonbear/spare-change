"""Replays of the live dispatcher logs of 2026-12-05/06 (see live_replay).

Evening, 2026-12-05. A run started at 17:03:41Z in the window that reset at
17:30:00Z, ran into the next window and was stopped at 17:35:02Z by
run_time_cap. The cap ran to the reset of the window current at the stop
(22:30Z), so the el5 > 90 START at 22:05:00Z was blocked (KEEP run_time_cap,
stale_data). The capped run started in the 17:30Z window, so with the fix
nothing blocks at 22:05:00Z.

The image that ran until the 18:19:25Z restart had no reset_imminent or
reset_too_close rule. Before that restart the replay uses a config under
which neither rule can fire (interval_seconds 1, reset_margin_seconds 0,
min_run_seconds 0); after it, the live config.

Overnight, 2026-12-06. After the 03:30Z reset the agent started at 04:01:03Z
on an unknown window inside open_window_hours, which opened the window that
resets at 09:00Z. It was capped at 04:31:46Z and every START until 08:57:22Z
was blocked (KEEP run_time_cap, open_window_hours, stale_data); it started
again at 09:00:23Z. That run started in the 09:00Z window, so the block is
the one-run-per-window policy and the fix keeps it.
"""

from __future__ import annotations

import json

import pytest

import live_replay as lr
from spare_change import dispatcher, paths
from spare_change.decide import KEEP, START, STOP

RESTART = lr.ts("2026-12-05T18:19:25Z")
EVENING_START = lr.ts("2026-12-05T17:03:41Z")
EVENING_END = lr.ts("2026-12-05T22:30:17Z")
T2205 = lr.ts("2026-12-05T22:05:00Z")
RESET_2230 = lr.ts("2026-12-05T22:30:00Z")
LIVE_RUN = (EVENING_START, lr.ts("2026-12-05T17:35:02Z"))


def evening_cfg(t: float):
    if t < RESTART:
        cfg = lr.live_config(reset_margin_seconds=0, min_run_seconds=0)
        return cfg.model_copy(
            update={"dispatcher": cfg.dispatcher.model_copy(update={"interval_seconds": 1})}
        )
    return lr.live_config()


def evening(legacy: bool, monkeypatch) -> lr.Result:
    if legacy:
        monkeypatch.setattr(dispatcher, "RunState", lr.LegacyRunState)
    return lr.replay(lr.EVENING, EVENING_START, EVENING_END, evening_cfg, [LIVE_RUN])


def logged_by_time(directory) -> dict[float, lr.Logged]:
    return {x.t: x for x in lr.logged_ticks(directory)}


# --- evening --------------------------------------------------------------------------


def test_evening_legacy_cap_reproduces_the_live_log(monkeypatch):
    res = evening(True, monkeypatch)
    logged = logged_by_time(lr.EVENING)
    compared = 0
    for step in res.steps:
        if step.t in logged:
            want = logged[step.t]
            got = (step.decision, step.action, step.reasons)
            assert got == (want.decision, want.action, want.reasons), lr.hms(step.t)
            compared += 1
    assert compared >= 20
    assert res.calls == lr.agent_calls(lr.EVENING)
    step = res.at(T2205)
    assert (step.decision, step.reasons) == (KEEP, ["run_time_cap", "stale_data"])


def test_evening_fixed_cap_starts_at_2205_and_stops_before_the_reset(monkeypatch, capsys):
    res = evening(False, monkeypatch)
    with capsys.disabled():
        print("\n" + res.text())
    logged = logged_by_time(lr.EVENING)
    # Identical to the live log until 22:05:00Z.
    for step in res.steps:
        if step.t < T2205 and step.t in logged:
            want = logged[step.t]
            assert (step.decision, step.action, step.reasons) == (
                want.decision,
                want.action,
                want.reasons,
            ), lr.hms(step.t)
    assert res.calls[:2] == lr.agent_calls(lr.EVENING)
    step = res.at(T2205)
    assert step.decision == START and step.action == "start"
    assert "run_time_cap" not in step.reasons
    stops = [s for s in res.steps if s.t > T2205 and s.action == "stop"]
    assert stops and stops[0].t < RESET_2230
    assert "reset_imminent" in stops[0].reasons
    assert res.calls[2:] == [("start", T2205), ("stop", stops[0].t)]
    # The cap recorded at 17:35:02Z ended at the reset the run ran into.
    assert all("run_time_cap" not in s.reasons for s in res.steps if s.t > LIVE_RUN[1])


def test_evening_fixed_cap_value(monkeypatch):
    res = lr.replay(
        lr.EVENING, EVENING_START, lr.ts("2026-12-05T17:40:13Z"), evening_cfg, [LIVE_RUN]
    )
    run = res.run_json
    assert run["cap_run_started_at"] == EVENING_START
    # 17:30:00Z, reconstructed as ts + open from the metrics (to the second).
    assert abs(run["cap_until"] - lr.ts("2026-12-05T17:30:00Z")) <= 10


def write_run_json(src) -> None:
    path = paths.state_dir() / "run.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(src.read_text())


def test_captured_evening_run_json_does_not_block(monkeypatch):
    # run.json as the old code left it after the 17:35:02Z stop.
    write_run_json(lr.EVENING / "run.json")
    assert json.loads((lr.EVENING / "run.json").read_text())["cap_until"] == RESET_2230
    assert dispatcher.RunState().info("STOPPED").cap_until is None
    res = lr.replay(lr.EVENING, lr.ts("2026-12-05T21:44:34Z"), EVENING_END, evening_cfg)
    assert res.at(T2205).decision == START
    assert all("run_time_cap" not in s.reasons for s in res.steps)
    # The first save drops the old cap from the file.
    assert "cap_until" not in res.run_json


def test_captured_evening_run_json_blocks_with_the_legacy_code(monkeypatch):
    write_run_json(lr.EVENING / "run.json")
    monkeypatch.setattr(dispatcher, "RunState", lr.LegacyRunState)
    res = lr.replay(lr.EVENING, lr.ts("2026-12-05T21:44:34Z"), EVENING_END, evening_cfg)
    assert res.at(T2205).reasons == ["run_time_cap", "stale_data"]


# --- overnight ------------------------------------------------------------------------

NIGHT_START = lr.ts("2026-12-06T02:10:00Z")
NIGHT_END = lr.ts("2026-12-06T09:10:41Z")
T0401 = lr.ts("2026-12-06T04:01:03Z")
T0431 = lr.ts("2026-12-06T04:31:46Z")
T0857 = lr.ts("2026-12-06T08:57:22Z")
T0900 = lr.ts("2026-12-06T09:00:23Z")
RESET_0900 = lr.ts("2026-12-06T09:00:00Z")


def overnight(monkeypatch, legacy: bool) -> lr.Result:
    if legacy:
        monkeypatch.setattr(dispatcher, "RunState", lr.LegacyRunState)
    runs = list(zip(*[iter(t for _, t in lr.agent_calls(lr.OVERNIGHT))] * 2, strict=True))
    return lr.replay(lr.OVERNIGHT, NIGHT_START, NIGHT_END, lambda t: lr.live_config(), runs)


@pytest.mark.parametrize("legacy", [True, False], ids=["legacy", "fixed"])
def test_overnight_replay_matches_the_live_log(monkeypatch, legacy):
    res = overnight(monkeypatch, legacy)
    logged = logged_by_time(lr.OVERNIGHT)
    compared = 0
    for step in res.steps:
        if step.t in logged:
            want = logged[step.t]
            assert (step.decision, step.action, step.reasons) == (
                want.decision,
                want.action,
                want.reasons,
            ), lr.hms(step.t)
            compared += 1
    assert compared == len([x for x in logged.values() if NIGHT_START <= x.t <= NIGHT_END])
    assert res.calls == [c for c in lr.agent_calls(lr.OVERNIGHT) if c[1] >= NIGHT_START]
    # START at 04:01:03Z on the unknown window, capped at 04:31:46Z, then no
    # START until the 09:00Z reset of the window that run opened.
    assert res.at(T0401).decision == START
    assert res.at(T0431).reasons[0] == "run_time_cap"
    blocked = [s for s in res.steps if T0431 < s.t <= T0857]
    assert len(blocked) > 50
    assert all(s.decision == KEEP and "run_time_cap" in s.reasons for s in blocked)
    assert res.at(T0900).action == "start"
    assert abs(res.run_json["cap_until"] - RESET_0900) <= 10


def test_overnight_fixed_cap_is_charged_to_the_run_that_opened_the_window(monkeypatch):
    res = overnight(monkeypatch, False)
    assert res.run_json["cap_run_started_at"] == T0401


def test_captured_overnight_run_json_is_a_legacy_cap(monkeypatch):
    # The run.json captured on 2026-12-06 has no cap_run_started_at: the
    # fixed code drops its 09:00Z cap on load (an hour before it, nothing
    # else blocks a START: the window resets by the end of open hours).
    write_run_json(lr.OVERNIGHT / "run.json")
    assert json.loads((lr.OVERNIGHT / "run.json").read_text())["cap_until"] == RESET_0900
    assert dispatcher.RunState().info("STOPPED").cap_until is None
    t = lr.ts("2026-12-06T08:42:02Z")
    res = lr.replay(lr.OVERNIGHT, t, t, lambda _t: lr.live_config())
    assert res.steps[0].decision == START
    assert res.steps[0].reasons == ["stale_projected", "open_window_hours", "stale_data"]


def test_overnight_stop_on_the_window_it_opened(monkeypatch):
    res = overnight(monkeypatch, False)
    step = res.at(lr.ts("2026-12-06T09:05:34Z"))
    assert (step.decision, step.action, step.reasons) == (STOP, "stop", ["window_not_near_reset"])
