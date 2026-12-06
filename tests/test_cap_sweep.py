"""A deterministic sweep of dispatcher timelines against invariants of the
run-time cap and the 5h reset rules.

Each scenario simulates the true 5h windows (a window opens at the first
request when none is open and resets window_seconds later), the readings the
dispatcher gets, and a fake agent, and runs dispatcher.tick() over about
six hours with real state files. The grid covers a run that is already
running when the dispatcher first looks (started some offset before a reset,
seen before or only after that reset), max_run_minutes, interval_seconds,
stale or fresh readings while the agent is stopped, open_window_hours on or
off, and three dates, two of them on America/Chicago DST changes. Every tick
lands 0-30 s late (a fixed pseudo-random drift).

Invariants:

    a  no cross-window cap: no tick at or after the reset of the window a
       capped run started in reports run_time_cap
    b  a run the dispatcher started on a known window is never seen running
       at or after that window's reset (rule e runs, started on an unknown
       window, are exempt)
    c  liveness: when an independent reference predicate says every START
       gate passes, the decision is START
    d  a run the dispatcher started is never seen older than max_run_minutes
       plus one tick
    e  cap_until is never later than the true reset of the window the capped
       run started in (or opened)
    f  the same scenario run twice writes identical events and log lines

A second sweep (test_sweep_with_tick_errors) drives the same scenarios
through dispatcher.Loop with injected tick errors: every tick in the last
TICK_ERROR_BURST seconds before each true reset fails, and so does every
third tick or so elsewhere. Errors come either from the quota source (no
reading at all) or from the agent's state (reading seen, state unknown).
Invariants a, b, e and f must hold as they are; c and d are skipped on
error ticks, where no rule can be applied, and:

    g  no agent is seen running at a tick at or after the last 5h reset the
       dispatcher knew of before that tick, whoever started the run (the
       fail-safe stop, dispatcher.failsafe_stop)

A third sweep (test_sweep_with_invalid_config) marks config.toml invalid
for alternating 40-minute spans (the stand-in keeper's `invalid`), with and
without tick errors. Invariants a, b, e and f hold as they are; c is skipped
on invalid ticks, and:

    h  no START (no action=start, no agent started) at a tick while the
       config is invalid
    i  an agent running at an invalid tick is not running after it (the
       tick stops it, or config_invalid_stop does when the tick fails)
"""

from __future__ import annotations

import io
import itertools
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pytest

from spare_change import dispatcher, paths
from spare_change.config import parse_config
from spare_change.decide import START
from spare_change.errors import HarnessError
from spare_change.usage import FIVE_HOUR_SECONDS, SEVEN_DAY_SECONDS, Reading, Window

W = FIVE_HOUR_SECONDS
FIRST_REQUEST = 5  # seconds from an agent start (or a reset it runs into) to its first request
SPAN = 6 * 3600

DATES = {
    # The reset R0 of the window that is open when the scenario begins.
    "dst-spring": datetime(2026, 3, 8, 8, 0, tzinfo=UTC).timestamp(),  # 02:00 CST
    "dst-fall": datetime(2026, 11, 1, 6, 30, tzinfo=UTC).timestamp(),  # 01:30 CDT
    "dec-05": datetime(2026, 12, 5, 17, 30, tzinfo=UTC).timestamp(),
}
PRIOR_OFFSETS = [-900, 120, 2400]  # prior run start, seconds before R0
CROSSED = [False, True]  # dispatcher first sees the prior run after R0
MAX_RUN = [10, 30]
INTERVALS = [60, 300, 900]
STALE = [True, False]
OPEN_HOURS = [False, True]
TICK_ERRORS = ["usage", "state"]
TICK_ERROR_BURST = 1200  # seconds before each true reset in which every tick fails


@dataclass
class World:
    windows: list[list[float]] = field(default_factory=list)  # [opened, reset]

    def current(self, t: float) -> list[float] | None:
        for w in self.windows:
            if w[0] <= t < w[1]:
                return w
        return None

    def request(self, t: float) -> None:
        if self.current(t) is None:
            self.windows.append([t, t + W])

    def reset_of_run(self, started: float) -> float:
        """True reset of the window a run started at `started` is charged
        to: the one open then, or the one its first request opened."""
        w = self.current(started)
        if w is not None:
            return w[1]
        later = [w for w in self.windows if started < w[0] <= started + 120]
        assert later, "run with no window"
        return later[0][1]


class Agent:
    def __init__(self, running: bool):
        self.running = running
        self.clock = 0.0
        self.calls: list[tuple[str, float]] = []
        self.fail_state = False

    def state(self, name):
        if self.fail_state:
            raise HarnessError("mngr list failed")
        return "RUNNING" if self.running else "STOPPED"

    def start(self, name, msg):
        self.running = True
        self.calls.append(("start", self.clock))

    def stop(self, name):
        self.running = False
        self.calls.append(("stop", self.clock))


class Source:
    name = "sim"
    provides_quota = True

    def __init__(self, reading):
        self.reading = reading
        self.fail = False

    def read(self):
        if self.fail:
            raise HarnessError("mngr usage failed")
        return self.reading


class FixedConfig:
    """A ConfigKeeper stand-in: always the same config. The sweep sets
    `invalid` (and invalid_since) to play a config.toml that does not load."""

    invalid = False
    invalid_since: float | None = None

    def __init__(self, cfg):
        self.cfg = cfg

    def load(self, now):
        return self.cfg


def drift(k: int) -> float:
    return float((k * 7919 + 13) % 31)  # 0..30 s


def reading(updated: float, reset: float, now_week: float) -> Reading:
    return Reading(
        now=None,
        updated_at=updated,
        is_stale=False,
        five_hour=Window(10.0, 0.0, 0.0, reset, W, False),
        seven_day=Window(10.0, 0.0, 0.0, now_week, SEVEN_DAY_SECONDS, False),
    )


def reference_start(t: float, rd: Reading, cfg, cap_reset: float | None) -> bool:
    """Every START gate passes, judged from the simulated truth: a known 5h
    window in its last start_after_window_elapsed part with at least
    min_run_seconds left, low usage, and no cap of a run whose window is
    still open."""
    left = rd.five_hour.resets_at - t
    if left <= 0 or left < cfg.budget.min_run_seconds:
        return False
    if 100.0 * (W - left) / W <= cfg.budget.start_after_window_elapsed:
        return False
    return cap_reset is None or t >= cap_reset


def run_scenario(
    home: Path,
    date,
    prior,
    crossed,
    max_run,
    interval,
    stale,
    open_hours,
    tick_errors=None,
    invalid_config=False,
):
    os.environ["SPARE_CHANGE_HOME"] = str(home)
    cfg = parse_config(
        {
            "dispatcher": {"dry_run": False, "interval_seconds": interval},
            "budget": {"max_run_minutes": max_run},
            "schedule": {
                "timezone": "America/Chicago",
                "open_window_hours": ["22:00-07:00"] if open_hours else [],
            },
        }
    )
    r0 = DATES[date]
    week_reset = r0 + 3.5 * 24 * 3600
    world = World([[r0 - W, r0]])
    started = r0 - prior
    if started >= r0:
        world.request(started + FIRST_REQUEST)
    # First seen a minute after its start, or (crossed) only after the reset
    # it ran into.
    t = started + 60 if started >= r0 or not crossed else r0 + 30
    if crossed and started < r0:
        world.request(r0 + FIRST_REQUEST)
    rd = reading(r0 - W + 600, r0, week_reset)
    run = dispatcher.RunState()
    # As RunState.started records it: the reset of the reading at the start.
    known = r0 if started < r0 else None
    run.data.update(started_at=started, probe=False, observed=False, run_window_reset=known)
    run.save()
    agent = Agent(True)
    source = Source(rd)
    out = io.StringIO()
    keeper = FixedConfig(cfg)
    loop = dispatcher.Loop(keeper, runner=agent, sources=lambda _now: [source], out=out)
    runs: dict[float, float | None] = {}  # start -> known reset at start (dispatcher starts)
    cap_resets: dict[float, float] = {started: world.reset_of_run(started)}
    run_start = started  # start of the run in progress, as the simulation saw it
    cap_reset: float | None = None  # true reset of the last capped run's window
    lines = []
    problems = []
    failsafe = 0  # fail-safe stops (tick_errors only)
    live = 0  # ticks where the reference predicate expected a START
    k = 0
    prev_t = t
    end = t + SPAN
    while t < end:
        if agent.running:
            world.request(t)
            cur = world.current(t)
            if cur is not None:
                rd = reading(t - 1, cur[1], week_reset)
        elif not stale and world.current(t) is not None:
            rd = reading(t - 1, world.current(t)[1], week_reset)
        was_running = agent.running
        last_start = agent.calls[-1][1] if agent.calls and agent.calls[-1][0] == "start" else None
        fail = tick_errors is not None and tick_fails(k, t, world)
        source.reading = rd
        source.fail = fail and tick_errors == "usage"
        agent.fail_state = fail and tick_errors == "state"
        invalid = invalid_config and config_invalid_at(t, r0)
        if invalid and not keeper.invalid:
            keeper.invalid_since = t
        keeper.invalid = invalid
        blocked = fail or invalid or agent.running
        expect_start = not blocked and reference_start(t, rd, cfg, cap_reset)
        known_reset = loop.state.last_reset  # as known before this tick
        agent.clock = t
        n_calls = len(agent.calls)
        sleep = loop.step(t)
        res = loop.last
        if invalid:  # h, i
            here = stamp_of(date, t, r0, res)
            if " action=start " in res.line or ("start", t) in agent.calls[n_calls:]:
                problems.append(f"h: START while the config is invalid: {here}")
            if agent.running:
                problems.append(f"i: running after an invalid tick: {here}")
        assert res.ok or fail, res.line
        lines.append(res.line)
        reasons = res.line.split(" reasons=", 1)[1].split(" ", 1)[0].split(",") if res.ok else []
        stamp = f"{date} t={t - r0:+.0f}s {res.line}"
        if fail and was_running and not agent.running:
            failsafe += 1
        # g: the previous tick knew a reset still ahead, and this one finds
        # the agent running at or after it.
        g_known = tick_errors is not None and known_reset is not None
        if g_known and was_running and prev_t < known_reset <= t:
            problems.append(f"g: running at/after known reset: {stamp}")
        # a
        if "run_time_cap" in reasons and not was_running and (cap_reset is None or t >= cap_reset):
            problems.append(f"a: cap past the run's window reset: {stamp}")
        # b, d
        if was_running and last_start is not None:
            known = runs.get(last_start)
            if known is not None and t >= known:
                problems.append(f"b: running at/after reset {known - r0:+.0f}: {stamp}")
            if not fail and tick_errors is None and t - last_start > max_run * 60 + interval + 30:
                problems.append(f"d: run age {t - last_start:.0f}s: {stamp}")
        # c
        live += expect_start
        if expect_start and res.decision != START:
            problems.append(f"c: reference START but {res.decision}: {stamp}")
        if was_running and not agent.running and "run_time_cap" in reasons:
            cap_reset = cap_resets[run_start]
        if agent.running and not was_running:
            s = run_start = t
            reading_reset = rd.five_hour.resets_at
            runs[s] = reading_reset if reading_reset > s else None
            world.request(s + FIRST_REQUEST)
            cap_resets[s] = world.reset_of_run(s)
        # e
        stored = paths.read_json(paths.state_dir() / "run.json", {})
        cap_until = stored.get("cap_until")
        if cap_until is not None and cap_reset is not None and cap_until > cap_reset:
            problems.append(f"e: cap_until {cap_until - cap_reset:+.0f}s late: {stamp}")
        # Between ticks: a running agent runs into a reset and opens the next window.
        nxt = t + sleep + drift(k)
        if agent.running:
            cur = world.current(t)
            if cur is not None and cur[1] < nxt:
                world.request(cur[1] + FIRST_REQUEST)
        prev_t, t = t, nxt
        k += 1
    events = (paths.state_dir() / "events.jsonl").read_text()
    if tick_errors is not None:
        return problems, lines, events, failsafe
    return problems, lines, events, live


def stamp_of(date, t, r0, res) -> str:
    return f"{date} t={t - r0:+.0f}s {res.line}"


INVALID_SPAN = 2400


def config_invalid_at(t: float, r0: float) -> bool:
    """The sweep's config.toml is invalid in every other INVALID_SPAN."""
    return int((t - r0) // INVALID_SPAN) % 2 == 1


def tick_fails(k: int, t: float, world: World) -> bool:
    """Error injection: every tick within TICK_ERROR_BURST of the true reset
    of the open window, and every third tick or so elsewhere."""
    cur = world.current(t)
    if cur is not None and cur[1] - t <= TICK_ERROR_BURST:
        return True
    return k % 3 == 0


GRID = list(itertools.product(DATES, PRIOR_OFFSETS, CROSSED, MAX_RUN, INTERVALS, STALE, OPEN_HOURS))


def test_sweep_invariants(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARE_CHANGE_HOME", str(tmp_path / "unused"))
    failures: list[str] = []
    starts = caps = ticks = live = 0
    for i, params in enumerate(GRID):
        errors, lines, events, n = run_scenario(tmp_path / f"s{i}", *params)
        live += n
        failures += [f"{params}: {e}" for e in errors[:3]]
        ticks += len(lines)
        starts += sum(" action=start " in line for line in lines)
        caps += sum("run_time_cap" in line and " action=stop " in line for line in lines)
        if i % 15 == 0:  # f, on every fifteenth scenario
            again = run_scenario(tmp_path / f"r{i}", *params)
            if (again[1], again[2]) != (lines, events):
                failures.append(f"{params}: f: second run differs")
    print(
        f"\n{len(GRID)} scenarios, {ticks} ticks, {starts} starts,"
        f" {caps} run_time_cap stops, {live} reference STARTs"
    )
    assert not failures, "\n".join(failures[:40])
    # The grid exercises what it is meant to.
    assert starts > len(GRID) // 2
    assert caps > len(GRID) // 4
    assert live > len(GRID) // 2


ERROR_GRID = list(
    itertools.product(
        DATES, PRIOR_OFFSETS, CROSSED, [30], INTERVALS, STALE, OPEN_HOURS, TICK_ERRORS
    )
)


def test_sweep_with_tick_errors(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARE_CHANGE_HOME", str(tmp_path / "unused"))
    failures: list[str] = []
    ticks = failed = failsafe = 0
    for i, params in enumerate(ERROR_GRID):
        problems, lines, events, n = run_scenario(tmp_path / f"e{i}", *params)
        failsafe += n
        failures += [f"{params}: {p}" for p in problems[:3]]
        ticks += len(lines)
        failed += sum(" decision=ERROR " in line for line in lines)
        if i % 15 == 0:  # f
            again = run_scenario(tmp_path / f"er{i}", *params)
            if (again[1], again[2]) != (lines, events):
                failures.append(f"{params}: f: second run differs")
    print(
        f"\n{len(ERROR_GRID)} scenarios, {ticks} ticks, {failed} errors, {failsafe} fail-safe stops"
    )
    assert not failures, "\n".join(failures[:40])
    # The errors hit running agents before resets.
    assert failed > ticks // 4
    assert failsafe > len(ERROR_GRID) // 2


INVALID_GRID = list(
    itertools.product(
        DATES, PRIOR_OFFSETS, [False], [30], INTERVALS, STALE, OPEN_HOURS, [None, "usage", "state"]
    )
)


def test_sweep_with_invalid_config(tmp_path, monkeypatch):
    monkeypatch.setenv("SPARE_CHANGE_HOME", str(tmp_path / "unused"))
    failures: list[str] = []
    ticks = starts = invalid_stops = 0
    for i, params in enumerate(INVALID_GRID):
        problems, lines, events, _n = run_scenario(tmp_path / f"c{i}", *params, invalid_config=True)
        failures += [f"{params}: {p}" for p in problems[:3]]
        ticks += len(lines)
        starts += sum(" action=start " in line for line in lines)
        invalid_stops += events.count('"config_invalid"')
        if i % 15 == 0:  # f
            again = run_scenario(tmp_path / f"cr{i}", *params, invalid_config=True)
            if (again[1], again[2]) != (lines, events):
                failures.append(f"{params}: f: second run differs")
    print(
        f"\n{len(INVALID_GRID)} scenarios, {ticks} ticks, {starts} starts,"
        f" {invalid_stops} config_invalid stops"
    )
    assert not failures, "\n".join(failures[:40])
    # Runs start in the valid spans (fewer than in the other sweeps: half
    # the time no START is allowed) and are stopped in the invalid ones.
    assert starts > len(INVALID_GRID) // 4
    assert invalid_stops > len(INVALID_GRID) // 2


def test_sweep_catches_the_legacy_cap(tmp_path, monkeypatch):
    # The same checks on the cap as it was before the fix: a run started
    # before a reset and capped after it blocks into the next window.
    import live_replay

    monkeypatch.setattr(dispatcher, "RunState", live_replay.LegacyRunState)
    errors, *_ = run_scenario(tmp_path / "legacy", "dec-05", 2400, True, 30, 300, True, False)
    assert any(e.startswith("a:") for e in errors)
    assert any(e.startswith("e:") for e in errors)


@pytest.mark.parametrize(
    "started,stop_reset,cap",
    [
        # Started in the window ending at 1000, capped in the next: cap 1000.
        (500.0, 1000.0 + W, 1000.0),
        # Started in the window ending at stop_reset: that reset.
        (500.0, 600.0, 600.0),
        # Opened the window with its first request (within the slack).
        (500.0, 500.0 + 30 + W, 500.0 + W),
    ],
)
def test_run_cap_until_cases(started, stop_reset, cap):
    from spare_change.decide import run_cap_until

    assert run_cap_until(started, W, [None, stop_reset]) == cap


def test_run_cap_until_unknown_window():
    from spare_change.decide import run_cap_until

    assert run_cap_until(100.0, W, []) == 100.0 + W
    assert run_cap_until(100.0, W, [50.0, None]) == 100.0 + W


def test_sweep_grid_size():
    assert len(GRID) == 3 * 3 * 2 * 2 * 3 * 2 * 2
