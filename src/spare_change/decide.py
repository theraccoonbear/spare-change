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
                          after such a stop no START until the 5h window the
                          run started in resets (run_cap_until)
    window_used_cap       5h used >= stop_at_window_used: STOP, even mid-window
    weekly_ceiling        weekly used > weekly_ceiling: STOP;
                          weekly used >= weekly_ceiling: no START
    window_used_high      5h used >= start_below_window_used: no START (KEEP)
    open_window_hours     inside schedule.open_window_hours: START on an unknown
                          window, or the near-reset gate waived (rules e, f)
    outside_open_window_hours
                          window_unknown outside open_window_hours (KEEP)
    weekly_pace_margin    weekly used is not under the margin pace line (KEEP)
    reset_imminent        the agent is running and the 5h window resets within
                          interval_seconds + reset_margin_seconds: STOP, so no
                          later tick finds it running past the reset (which
                          would open the next window)
    reset_too_close       the 5h window resets in less than min_run_seconds:
                          no START (KEEP)
    config_invalid        config.toml does not load or validate and the
                          dispatcher runs on its last good config
                          (apply_config_invalid): never START, and a running
                          agent is stopped (STOP); every other STOP still
                          applies under the last good config

Sources. The reading is the newer of two: mngr usage (refreshed while a mngr
agent runs) and the host status-line recorder (refreshed while the owner uses
Claude Code interactively on the host). See usage.merge.

No quota source. With a harness whose quota cannot be read (only NullQuota
sources) there is no reading; decide_schedule_only applies the schedule and
max_run_minutes alone.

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

Open window hours (schedule.open_window_hours, local times in
schedule.timezone, for example ["22:00-07:00"]). The owner does not use
Claude during these hours, so opening a new 5h window then shifts nothing
the owner relies on. Outside them every rule above is unchanged; the
window_unknown KEEP also carries outside_open_window_hours when the setting
is non-empty. Inside them:

    e. Unknown window. When the newest reading's 5h window has reset (stale or
       fresh; no reading of the current window exists), rule c does not
       apply: the agent may START, and a running agent is not stopped by
       window_reset (START or KEEP with reason open_window_hours). It is not a
       probe: it runs until a reading of the new window arrives, within the
       normal caps (max_run_minutes, weekly ceiling and pace, overage, pause,
       active hours). 5h usage rules wait for that reading.
    f. Known window that resets by the end of the current open period. The
       "near reset" gate (window_not_near_reset) is waived, so a freshly
       opened window is used: START, or keep running, while 5h used is below
       start_below_window_used and weekly is under pace and ceiling; STOP at
       stop_at_window_used. Reason open_window_hours is added.
    g. Known window that resets after the open period ends. The normal rules
       apply (including window_not_near_reset), so the run cannot use up the
       window the owner wakes into except in its last part, as by day.
    h. reset_imminent and reset_too_close apply as always: a run stops before
       each reset, and after the reset rule e can start the next one.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta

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
    # Start of the run that set cap_until (None for a cap without a record).
    cap_run_started_at: float | None = None


@dataclass
class Decision:
    decision: str
    reasons: list[str]
    metrics: dict = field(default_factory=dict)
    probe: bool = False


def in_active_hours(cfg: Config, now: float) -> bool:
    if not cfg.schedule.active_hours:
        return True
    return _in_ranges(cfg.schedule.active_hours, cfg.schedule.tz(), now)


def _in_ranges(ranges: list[str], tz, now: float) -> bool:
    local = datetime.fromtimestamp(now, tz).time()
    for entry in ranges:
        start, end = parse_range(entry)
        if start == end:
            return True
        if start < end:
            if start <= local < end:
                return True
        elif local >= start or local < end:
            return True
    return False


def in_open_window_hours(cfg: Config, now: float) -> bool:
    """Whether now is inside schedule.open_window_hours (empty: never)."""
    hours = cfg.schedule.open_window_hours
    return bool(hours) and _in_ranges(hours, cfg.schedule.tz(), now)


def open_window_end(cfg: Config, now: float) -> float | None:
    """Epoch end of the open_window_hours range that contains now (the latest
    end if several do; ranges are not chained), math.inf for a whole-day range
    ("HH:MM-HH:MM" with equal times), None outside open window hours."""
    tz = cfg.schedule.tz()
    local = datetime.fromtimestamp(now, tz)
    t = local.time()
    best: float | None = None
    for entry in cfg.schedule.open_window_hours:
        start, end = parse_range(entry)
        if start == end:
            return math.inf
        if start < end:
            if not start <= t < end:
                continue
            day = local.date()
        elif t >= start:
            day = local.date() + timedelta(days=1)
        elif t < end:
            day = local.date()
        else:
            continue
        ts = datetime.combine(day, end, tzinfo=tz).timestamp()
        best = ts if best is None else max(best, ts)
    return best


# A run that starts on an unknown window opens a new one with its first
# request, shortly after the start. A window that opened within this many
# seconds of a run's start counts as that run's own window.
WINDOW_OPEN_SLACK_SECONDS = 120


def run_cap_until(started_at: float, window_seconds: float, resets: list[float | None]) -> float:
    """When the cooldown after a run_time_cap stop ends: the reset of the 5h
    window the capped run started in. A run that ran into the next window is
    not charged to that one; when its own window has already reset there is
    no cooldown at all.

    `resets` are 5h resets_at values from readings (at the run's start, at
    the stop, later). Each one that is after started_at bounds the cap:

        R - window_seconds <= started_at + WINDOW_OPEN_SLACK_SECONDS
                the run started in the window ending at R (or opened it with
                its first request, a little after the start): the cap is R
        R - window_seconds >  started_at + WINDOW_OPEN_SLACK_SECONDS
                that window opened after the start, so the run's own window
                had reset by then: the cap is at most R - window_seconds

    With no such reading the run's window is unknown. Starting on an unknown
    window opens a new one when the run makes its first request, so the cap
    is started_at + window_seconds; a window opened earlier resets no later
    than that (and a window the run opened itself resets at most
    WINDOW_OPEN_SLACK_SECONDS after it). The result is never later than
    started_at + window_seconds, nor than R or R - window_seconds above.
    """
    cap = started_at + window_seconds
    for reset in resets:
        if reset is None or reset <= started_at:
            continue
        opened = reset - window_seconds
        bound = reset if opened <= started_at + WINDOW_OPEN_SLACK_SECONDS else opened
        cap = min(cap, bound)
    return cap


def effective_cap(run: RunInfo, reading: Reading | None) -> float | None:
    """run.cap_until, tightened by the current reading (run_cap_until): a
    reading of the window the capped run started in, or of a later one, shows
    when the run's window resets."""
    cap = run.cap_until
    if cap is None or run.cap_run_started_at is None or reading is None:
        return cap
    five = reading.five_hour
    return min(cap, run_cap_until(run.cap_run_started_at, five.window_seconds, [five.resets_at]))


def is_paused(cfg: Config, now: float) -> bool:
    until = cfg.schedule.pause_until_ts()
    return until is not None and now < until


def weekly_pace_line(elw: float, margin: float) -> float:
    return elw * (1 - margin * (100 - elw) / 100)


def no_data() -> Decision:
    return Decision(NODATA, ["nodata"])


CONFIG_INVALID = "config_invalid"


def apply_config_invalid(decision: Decision, running: bool) -> Decision:
    """The decision while config.toml is invalid and `decision` was made
    under the last good config.

    The edit that broke the file may have been meant to tighten the rules
    (pause, a lower ceiling, a repo removed), so the looser last good config
    may not START anything: a START becomes KEEP (no probe). A running agent
    is stopped, since what the owner wants it to do is unknown. A STOP stays
    a STOP with its own reasons (run_time_cap keeps its cooldown); NODATA is
    unchanged. config_invalid is the first reason of every decision it
    touches."""
    if decision.decision == NODATA:
        return decision
    reasons = [CONFIG_INVALID, *(r for r in decision.reasons if r != CONFIG_INVALID)]
    if decision.decision == STOP:
        return Decision(STOP, reasons, decision.metrics)
    if running:
        return Decision(STOP, reasons, decision.metrics)
    return Decision(KEEP, reasons, decision.metrics)


def decide_schedule_only(cfg: Config, now: float, run: RunInfo | None = None) -> Decision:
    """The decision for a harness with no readable quota (only NullQuota).

    No usage rule applies. The agent runs inside schedule.open_window_hours
    when that is set, else inside schedule.active_hours; with neither set
    nothing is known to allow a run, so it never starts (KEEP, no_schedule).
    active_hours, pause_until and max_run_minutes stop a run as usual, and
    after a run_time_cap stop the agent stays down until one nominal 5-hour
    period after the capped run started (RunInfo.cap_until).
    """
    run = run or RunInfo()
    b = cfg.budget
    s = cfg.schedule
    run_age = None
    if run.running and run.started_at is not None:
        run_age = now - run.started_at
    metrics = {"src": "none", "fresh": False}
    stops: list[str] = []
    if is_paused(cfg, now):
        stops.append("paused")
    if not in_active_hours(cfg, now):
        stops.append("outside_active_hours")
    if s.open_window_hours and not in_open_window_hours(cfg, now):
        stops.append("outside_open_window_hours")
    if run_age is not None and run_age > b.max_run_minutes * 60:
        stops.append("run_time_cap")
    if stops:
        return Decision(STOP, [*stops, "schedule_only"], metrics)
    if not (s.open_window_hours or s.active_hours):
        return Decision(KEEP, ["no_schedule", "schedule_only"], metrics)
    cap = effective_cap(run, None)
    if cap is not None and now < cap:
        return Decision(KEEP, ["run_time_cap", "schedule_only"], metrics)
    return Decision(START, ["schedule_only"], metrics)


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

    # Open window hours (schedule.open_window_hours): times the owner has
    # approved for opening a new 5h window, see the module docstring.
    open_hours = now is not None and in_open_window_hours(cfg, now)
    open_end = open_window_end(cfg, now) if open_hours else None

    # Outside open window hours: with stale data and a 5h window that has
    # reset since the reading, the current 5h window is unknown. A stopped
    # agent stays stopped; a running one is stopped by window_reset below.
    # Inside them: the newest reading's 5h window has reset (stale or not), so
    # nothing is known about the current window and opening one is allowed. A
    # running agent keeps running until a reading of the new window arrives.
    window_unknown = open5 <= 0 if open_hours else (not fresh and open5 <= 0 and not run.running)
    # Inside open window hours the "near reset" gate is waived for a known
    # window that resets by the end of the current open period: that whole
    # window is spare. A window reaching past it keeps the normal gate, so a
    # run does not use up the window the owner wakes into.
    waive_gate = open_hours and open5 > 0 and open_end is not None and now + open5 <= open_end
    open_tag = ["open_window_hours"] if (open_hours and window_unknown) or waive_gate else []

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
        elif el5 <= b.start_after_window_elapsed and not waive_gate:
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
    if window_unknown and not open_hours:
        blocks.append("window_unknown")
        if cfg.schedule.open_window_hours:
            blocks.append("outside_open_window_hours")
    if not window_unknown and u5 >= b.start_below_window_used:
        blocks.append("window_used_high")
    if not window_unknown and 0 < open5 < b.min_run_seconds:
        blocks.append("reset_too_close")
    if not uw < weekly_pace_line(elw, b.weekly_pace_margin):
        blocks.append("weekly_pace_margin")
    if uw >= b.weekly_ceiling:
        blocks.append("weekly_ceiling")
    cap = effective_cap(run, reading)
    if cap is not None and now is not None and now < cap:
        blocks.append("run_time_cap")
    if blocks:
        return Decision(KEEP, blocks + open_tag + reasons, metrics)

    if window_unknown:
        # Inside open window hours only: start (or keep running) without
        # knowing the current window. Not a probe: the run lasts until a
        # reading of the new window arrives, within max_run_minutes.
        return Decision(START, [*open_tag, *reasons], metrics)
    if fresh:
        return Decision(START, ["start_ok", *open_tag], metrics)
    if run.running and run.probe:
        # A probe is already running and has not timed out: let it refresh.
        return Decision(KEEP, ["probe_running", *open_tag, *reasons], metrics, probe=True)
    return Decision(START, ["stale_projected", *open_tag, *reasons], metrics, probe=True)
