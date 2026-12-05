"""The START / STOP / KEEP decision. Pure: no I/O, the clock is a parameter.

Core (the mngr cron recipe from the handoff):

    STOP  if the 5h window has reset (open <= 0), or no more than
          start_after_window_elapsed percent of it has elapsed, or weekly used
          is ahead of weekly elapsed (uw > elw).
    START if 5h used < start_below_window_used and
          uw < elw * (1 - weekly_pace_margin * (100 - elw) / 100).
    KEEP  otherwise.

Extensions, each with a reason code:

    overage               any window reports is_using_overage: STOP, never START
    paused                schedule.pause_until is in the future: STOP
    outside_active_hours  now is outside schedule.active_hours: STOP
    run_time_cap          the current run is older than max_run_minutes: STOP;
                          after such a stop no START until that 5h window resets
    window_used_cap       5h used >= stop_at_window_used: STOP, even mid-window
    weekly_ceiling        weekly used > weekly_ceiling: STOP;
                          weekly used >= weekly_ceiling: no START
    window_used_high      5h used >= start_below_window_used: no START (KEEP)
    weekly_pace_margin    weekly used is not under the margin pace line (KEEP)
    reset_imminent        the agent is running and the 5h window resets within
                          interval_seconds + reset_margin_seconds: STOP, so no
                          later tick finds it running past the reset (which
                          would open the next window)
    reset_too_close       the 5h window resets in less than min_run_seconds:
                          no START (KEEP)

Sources. The reading is the newer of two: mngr usage (refreshed while a mngr
agent runs) and the host status-line recorder (refreshed while the owner uses
Claude Code interactively on the host). See usage.merge.

Stale data. A reading is fresh when its age (now - updated_at) is at most
max_data_age_minutes and mngr does not flag it is_stale. A stopped agent often
sees stale data. Two facts make stale data usable:

    1. Time fields never go stale. Elapsed percentage and seconds until reset
       follow from resets_at and the clock (Window.project).
    2. Within one window, used percentages only grow. A stale used percentage
       is a lower bound. Rules that STOP or block on a lower bound are sound;
       a START on a lower bound is optimistic, so it is treated as a probe.

The rule, for a stale reading:

    a. Every STOP and KEEP rule is applied to the projected times and the
       lower-bound used values. Reason stale_data is always added.
    b. If the stale reading's 5h window is still open (resets_at > now) and all
       rules pass, START as a probe (stale_projected). The agent refreshes the
       data within a tick or two, then the fresh STOP rules apply. While the
       probe runs on still-stale data the decision is KEEP (probe_running).
    c. If the stale reading's 5h window has already reset, nothing is known
       about the current 5h window. A stopped agent is not started
       (KEEP, window_unknown): starting it could open a new 5h window at an
       arbitrary time and shift the owner's own window schedule. A fresher
       reading, from either source, ends this state. A running agent is
       stopped by the core window_reset rule.
    d. A probe run that still has no fresh data after probe_minutes is stopped
       (probe_timeout).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from spare_change.config import Config, parse_range
from spare_change.usage import Reading

START, STOP, KEEP, NODATA = "START", "STOP", "KEEP", "NODATA"


@dataclass(frozen=True)
class RunInfo:
    """What the dispatcher knows about the agent's current run."""

    running: bool = False
    started_at: float | None = None
    probe: bool = False
    cap_until: float | None = None


@dataclass
class Decision:
    decision: str
    reasons: list[str]
    metrics: dict = field(default_factory=dict)
    probe: bool = False


def in_active_hours(cfg: Config, now: float) -> bool:
    if not cfg.schedule.active_hours:
        return True
    local = datetime.fromtimestamp(now, cfg.schedule.tz()).time()
    for entry in cfg.schedule.active_hours:
        start, end = parse_range(entry)
        if start == end:
            return True
        if start < end:
            if start <= local < end:
                return True
        elif local >= start or local < end:
            return True
    return False


def is_paused(cfg: Config, now: float) -> bool:
    until = cfg.schedule.pause_until_ts()
    return until is not None and now < until


def weekly_pace_line(elw: float, margin: float) -> float:
    return elw * (1 - margin * (100 - elw) / 100)


def no_data() -> Decision:
    return Decision(NODATA, ["nodata"])


def decide(reading: Reading | None, cfg: Config, now: float | None, run: RunInfo | None = None):
    """Return the Decision for this reading at time `now` (epoch seconds)."""
    if reading is None:
        return no_data()
    run = run or RunInfo()
    b = cfg.budget

    age = None
    if now is not None and reading.updated_at is not None:
        age = now - reading.updated_at
    fresh = age is not None and age <= b.max_data_age_minutes * 60 and not reading.is_stale

    open5, el5 = reading.five_hour.project(now)
    u5 = reading.five_hour.used
    week = reading.seven_day
    uw = week.used
    if not fresh and week.resets_at is not None and now is not None and week.resets_at <= now:
        # The weekly window rolled over since the reading. Its cadence is fixed,
        # so the new reset time is known; usage restarts from (at least) 0.
        resets = week.resets_at
        while resets <= now:
            resets += week.window_seconds
        elw = 100.0 * (week.window_seconds - (resets - now)) / week.window_seconds
        uw = 0.0
    else:
        _, elw = week.project(now)

    metrics = {
        "el5": round(el5, 1),
        "u5": round(u5, 1),
        "open": int(open5),
        "elw": round(elw, 1),
        "uw": round(uw, 1),
        "age": None if age is None else int(age),
        "fresh": fresh,
        "src": reading.source,
    }

    reasons: list[str] = []
    if not fresh:
        reasons.append("stale_data")

    run_age = None
    if run.running and run.started_at is not None and now is not None:
        run_age = now - run.started_at

    # With stale data and a 5h window that has reset since the reading, the
    # current 5h window is unknown. A stopped agent stays stopped; a running
    # one is stopped by window_reset below.
    window_unknown = not fresh and open5 <= 0 and not run.running

    stops: list[str] = []
    if reading.overage:
        stops.append("overage")
    if now is not None and is_paused(cfg, now):
        stops.append("paused")
    if now is not None and not in_active_hours(cfg, now):
        stops.append("outside_active_hours")
    if run_age is not None and run_age > b.max_run_minutes * 60:
        stops.append("run_time_cap")
    if run.probe and not fresh and run_age is not None and run_age > b.probe_minutes * 60:
        stops.append("probe_timeout")
    if not window_unknown:
        if open5 <= 0:
            stops.append("window_reset")
        elif el5 <= b.start_after_window_elapsed:
            stops.append("window_not_near_reset")
        if open5 > 0 and u5 >= b.stop_at_window_used:
            stops.append("window_used_cap")
        if run.running and 0 < open5 <= cfg.dispatcher.interval_seconds + b.reset_margin_seconds:
            # The next regular tick could land after the reset (or within the
            # margin before it): stop now so the run never opens the next window.
            stops.append("reset_imminent")
    if uw > elw:
        stops.append("weekly_ahead_of_pace")
    if uw > b.weekly_ceiling:
        stops.append("weekly_ceiling")
    if stops:
        return Decision(STOP, stops + reasons, metrics)

    blocks: list[str] = []
    if window_unknown:
        blocks.append("window_unknown")
    if not window_unknown and u5 >= b.start_below_window_used:
        blocks.append("window_used_high")
    if not window_unknown and 0 < open5 < b.min_run_seconds:
        blocks.append("reset_too_close")
    if not uw < weekly_pace_line(elw, b.weekly_pace_margin):
        blocks.append("weekly_pace_margin")
    if uw >= b.weekly_ceiling:
        blocks.append("weekly_ceiling")
    if run.cap_until is not None and now is not None and now < run.cap_until:
        blocks.append("run_time_cap")
    if blocks:
        return Decision(KEEP, blocks + reasons, metrics)

    if fresh:
        return Decision(START, ["start_ok"], metrics)
    if run.running and run.probe:
        # A probe is already running and has not timed out: let it refresh.
        return Decision(KEEP, ["probe_running", *reasons], metrics, probe=True)
    return Decision(START, ["stale_projected", *reasons], metrics, probe=True)
