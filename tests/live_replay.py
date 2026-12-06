"""Event-sourced replay of a live dispatcher log.

Inputs are captures from the live container (tests/fixtures/live-*): the
events.jsonl dispatcher.decision events and, where they survive, the stdout
tick lines. From them:

    readings     each logged decision's metrics give the reading the tick saw:
                 5h resets_at = ts + open, updated_at = ts - age, used u5,
                 is_stale when the logged metrics say not fresh;
                 weekly resets_at = ts + WEEK * (1 - elw / 100), used uw. A
                 tick with no logged metrics sees the latest earlier reading.
    tick times   every logged tick; a gap longer than one interval is filled
                 with evenly spaced ticks at the live cadence (about 307 s).
    the agent    a fake runner whose state follows the dispatcher's own start
                 and stop calls; the test compares those calls with the logged
                 agent.* events.

While the replayed agent runs at a time the live agent did not, mngr would
report fresh usage: the reading is then refreshed (updated_at = t - 1), with
the same 5h and weekly values.

The replay runs dispatcher.tick() with real state files in the test's
SPARE_CHANGE_HOME, so run.json and dispatcher.json carry over between ticks
as they do live. Every tick gets its time as a parameter.
"""

from __future__ import annotations

import io
import itertools
import json
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

from spare_change import dispatcher
from spare_change.config import Config, load_config
from spare_change.usage import FIVE_HOUR_SECONDS, SEVEN_DAY_SECONDS, Reading, Window

FIXTURES = Path(__file__).resolve().parent / "fixtures"
EVENING = FIXTURES / "live-2026-12-05"
OVERNIGHT = FIXTURES / "live-2026-12-06"
CADENCE = 306.8  # seconds between live ticks (interval 300 s plus tick time)


def ts(text: str) -> float:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()


def hms(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%H:%M:%S")


def live_config(**budget) -> Config:
    """The live config (without repos), DRY_RUN=false, budget overrides."""
    cfg = load_config(EVENING / "config.toml", env={"DRY_RUN": "false"})
    if budget:
        cfg = cfg.model_copy(update={"budget": cfg.budget.model_copy(update=budget)})
    return cfg


@dataclass
class Logged:
    """One logged tick: its decision, action, reasons and metrics."""

    t: float
    decision: str
    action: str
    reasons: list[str]
    metrics: dict


def load_events(directory: Path) -> list[dict]:
    lines = (directory / "events.jsonl").read_text().splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def _num(value: str) -> float | None:
    return None if value == "n/a" else float(value)


def parse_tick_line(line: str) -> Logged:
    fields = dict(part.split("=", 1) for part in line.split() if "=" in part)
    metrics = {k: _num(fields[k]) for k in ("el5", "u5", "open", "elw", "uw", "age")}
    metrics["src"] = fields["src"]
    metrics["fresh"] = "stale_data" not in fields["reasons"].split(",")
    return Logged(
        ts(fields["timestamp"]),
        fields["decision"],
        fields["action"],
        fields["reasons"].split(","),
        metrics,
    )


def logged_ticks(directory: Path) -> list[Logged]:
    """Logged ticks from the decision events and the tick lines, by time."""
    out: dict[float, Logged] = {}
    for ev in load_events(directory):
        if ev["type"] == "dispatcher.decision":
            d = ev["data"]
            t = ts(ev["ts"])
            out[t] = Logged(t, d["decision"], d["action"], d["reasons"], d["metrics"])
    lines = directory / "ticks.log"
    if lines.exists():
        for line in lines.read_text().splitlines():
            if line.strip():
                tick = parse_tick_line(line)
                out.setdefault(tick.t, tick)
    return [out[t] for t in sorted(out)]


def agent_calls(directory: Path) -> list[tuple[str, float]]:
    """("start" | "stop", time) from the logged agent.* events."""
    kinds = {"agent.started": "start", "agent.stopped": "stop"}
    return [
        (kinds[ev["type"]], ts(ev["ts"])) for ev in load_events(directory) if ev["type"] in kinds
    ]


def tick_times(logged: list[Logged], start: float, end: float) -> list[float]:
    known = sorted(x.t for x in logged if start <= x.t <= end)
    times: list[float] = []
    for a, b in itertools.pairwise(known):
        times.append(a)
        n = max(1, round((b - a) / CADENCE))
        times.extend(a + (b - a) * i / n for i in range(1, n))
    times.append(known[-1])
    return [round(t, 3) for t in times]


def reading_from(m: dict, t_logged: float) -> Reading:
    weekly_reset = t_logged + SEVEN_DAY_SECONDS * (1 - m["elw"] / 100)
    return Reading(
        now=None,
        updated_at=t_logged - m["age"],
        # A logged reading that was not fresh although young enough was
        # flagged is_stale by mngr.
        is_stale=not m["fresh"],
        five_hour=Window(m["u5"], 0.0, 0.0, t_logged + m["open"], FIVE_HOUR_SECONDS, False),
        seven_day=Window(m["uw"], 0.0, 0.0, weekly_reset, SEVEN_DAY_SECONDS, False),
        source=m["src"],
    )


class Source:
    name = "replay"
    provides_quota = True

    def __init__(self, reading: Reading):
        self.reading = reading

    def read(self) -> Reading:
        return self.reading


class FakeAgent:
    def __init__(self):
        self.running = False
        self.clock = 0.0
        self.calls: list[tuple[str, float]] = []

    def state(self, name):
        return "RUNNING" if self.running else "STOPPED"

    def start(self, name, msg):
        self.running = True
        self.calls.append(("start", self.clock))

    def stop(self, name):
        self.running = False
        self.calls.append(("stop", self.clock))


@dataclass
class Step:
    t: float
    decision: str
    action: str
    reasons: list[str]
    line: str


@dataclass
class Result:
    steps: list[Step]
    calls: list[tuple[str, float]]
    run_json: dict = field(default_factory=dict)

    def at(self, t: float) -> Step:
        return next(s for s in self.steps if s.t == t)

    def text(self) -> str:
        return "\n".join(f"{hms(s.t)}Z {s.line.split(' ', 1)[1]}" for s in self.steps)


def replay(
    directory: Path,
    start: float,
    end: float,
    cfg_at,
    live_running: list[tuple[float, float]] = (),
) -> Result:
    """Tick from `start` to `end` (inclusive) over the logged readings.
    cfg_at(t) gives the config for each tick; live_running lists the
    (start, stop) spans in which the live agent ran."""
    from spare_change import paths

    logged = logged_ticks(directory)
    agent = FakeAgent()
    steps = []
    for t in tick_times(logged, start, end):
        last = max((x for x in logged if x.t <= t), key=lambda x: x.t)
        reading = reading_from(last.metrics, last.t)
        live = any(a <= t <= b for a, b in live_running)
        if agent.running and not live:
            reading = replace(reading, updated_at=t - 1, is_stale=False)
        agent.clock = t
        out = io.StringIO()
        res = dispatcher.tick(cfg_at(t), sources=[Source(reading)], runner=agent, now=t, out=out)
        assert res.ok, res.line
        steps.append(Step(t, res.decision, res.action, list(_reasons(res.line)), res.line))
    run_json = paths.read_json(paths.state_dir() / "run.json", {})
    return Result(steps, agent.calls, run_json)


def _reasons(line: str) -> list[str]:
    for part in line.split():
        if part.startswith("reasons="):
            return part[len("reasons=") :].split(",")
    return []


# --- the run-time cap before the fix -------------------------------------------------


class LegacyRunState(dispatcher.RunState):
    """RunState.stopped and the cap as they were before the fix: the cap ran
    to the reset of whatever 5h window was current at the stop."""

    def __init__(self, path=None):
        self.path = path or dispatcher.paths.state_dir() / "run.json"
        self.data = dispatcher.paths.read_json(self.path, {})

    def info(self, state):
        return replace(super().info(state), cap_run_started_at=None)

    def stopped(self, now, decision, reading) -> None:
        self.data.update(started_at=None, probe=False, observed=False)
        if "run_time_cap" in decision.reasons:
            if reading is None:
                self.data["cap_until"] = now + FIVE_HOUR_SECONDS
            else:
                five = reading.five_hour
                until = five.resets_at if five.resets_at and five.resets_at > now else None
                self.data["cap_until"] = until or now + five.window_seconds
        self.save()
