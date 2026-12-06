"""Dispatcher: one tick reads usage and agent state, decides, and acts.

Each tick prints exactly one key=value line on stdout (for `make logs`) and
records a dispatcher.decision event when the decision, action or reasons
change, plus an hourly heartbeat.

The loop (run_loop, Loop) adds two kinds of resilience:

    config      ConfigKeeper re-reads config.toml before every tick. When the
                file fails to load or validate, the loop keeps running on the
                last config that did, emits one error event per distinct bad
                file content and records the problem for `spare-change
                status`. While the file stays invalid the error event and
                an ERROR log line are repeated every hour. When the file is
                valid again it is used from the next tick on and a
                config.reloaded event is emitted. At startup there is no last
                good config, so a bad file still stops the dispatcher.
    fail safe   While config.toml is invalid the edit may have been meant to
                tighten the rules, so the dispatcher never starts the agent
                and stops a running one (reason config_invalid, see
                decide.apply_config_invalid). Every STOP rule of the last
                good config still applies.
    status file Each tick writes a small dispatcher status file (config_ok,
                error_hash, since, updated_at) to the path in env
                SPARE_CHANGE_DISPATCHER_STATUS, which compose mounts on the
                host for host/statusline-recorder.sh.
    tick errors A tick that errors (or finds no usage data) still sleeps
                towards the last known 5h reset (plan_sleep), with a short
                backoff that grows per consecutive error up to
                interval_seconds. When such a tick lands within
                interval_seconds + reset_margin_seconds of that reset and the
                agent is, or may be, running, the loop stops it
                (failsafe_stop) as reset_imminent would have.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import signal
import sys
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from spare_change import clock, events, paths, templates, tokens
from spare_change.clock import Clock
from spare_change.config import (
    Config,
    ConfigError,
    config_from_bytes,
    load_config,
    parse_config,
    read_config_bytes,
)
from spare_change.decide import (
    CONFIG_INVALID,
    NODATA,
    START,
    STOP,
    Decision,
    RunInfo,
    apply_config_invalid,
    decide,
    decide_schedule_only,
    run_cap_until,
)
from spare_change.errors import HarnessError
from spare_change.mngr import Mngr
from spare_change.quota import QuotaSource, default_sources, merge_readings, schedule_only
from spare_change.runner import AgentRunner, build_runner
from spare_change.usage import FIVE_HOUR_SECONDS

RUNNING_STATES = ("RUNNING", "WAITING", "RUNNING_BACKGROUND")
HEARTBEAT_SECONDS = 3600
RESUME_MESSAGE = templates.message("resume-message.md")


def plan_action(decision: str, state: str) -> str:
    if state == "STOPPED":
        return "start" if decision == START else "none"
    if state in RUNNING_STATES:
        return "stop" if decision == STOP else "none"
    return "none"


def ts_now(now: float) -> str:
    """The timestamp= field of a log line for epoch seconds `now`."""
    return clock.iso(now)


def _fmt(value) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


class RunState:
    """~/.spare-change/run.json: the current run and probe bookkeeping.

    Keys: started_at (epoch of the current run's start, None when stopped),
    probe, observed (the run was found running, not started by us),
    run_window_reset (resets_at of the reading at the start, when there was
    one), and after a run_time_cap stop cap_until with cap_run_started_at (the
    capped run's start). See decide.run_cap_until for the cooldown policy.
    """

    def __init__(self, path: Path | None = None):
        self.path = path or paths.state_dir() / "run.json"
        self.data = paths.read_json(self.path, {})
        if self.data.get("cap_until") is not None and self.data.get("cap_run_started_at") is None:
            # A cap written by an older version: cap_until was the reset of
            # the window current at the stop, with no record of when the run
            # started. The run may have started in the previous window, whose
            # reset is at most cap_until - window_seconds, which is before the
            # stop and so already past. Only that bound is sure to keep the
            # cap inside the run's own window, so the cap is expired. Dropped
            # in memory; the next save persists it.
            self.data.pop("cap_until")

    def save(self) -> None:
        paths.write_json(self.path, self.data)

    def info(self, state: str) -> RunInfo:
        return RunInfo(
            running=state in RUNNING_STATES,
            started_at=self.data.get("started_at"),
            probe=bool(self.data.get("probe")),
            cap_until=self.data.get("cap_until"),
            cap_run_started_at=self.data.get("cap_run_started_at"),
        )

    def _begin(self, now: float, reading, **fields) -> None:
        reset = reading.five_hour.resets_at if reading is not None else None
        self.data.update(started_at=now, run_window_reset=reset, **fields)

    def observe(self, state: str, now: float, fresh: bool, reading=None) -> list[tuple[str, dict]]:
        """Reconcile with the observed agent state. Returns events to emit."""
        out: list[tuple[str, dict]] = []
        changed = False
        running = state in RUNNING_STATES
        if running and self.data.get("started_at") is None:
            self._begin(now, reading, probe=False, observed=True)
            changed = True
        elif not running and self.data.get("started_at") is not None:
            out.append(("agent.stopped", {"reasons": ["observed_not_running"], "state": state}))
            self.data.update(started_at=None, probe=False, observed=False)
            self.data.pop("run_window_reset", None)
            changed = True
        if running and self.data.get("probe") and fresh:
            self.data["probe"] = False
            changed = True
        if changed:
            self.save()
        return out

    def started(self, now: float, decision: Decision, reading=None) -> None:
        self._begin(now, reading, probe=decision.probe, observed=False)
        self.data.pop("last_probe_at", None)  # written by older versions
        self.save()

    def stopped(self, now: float, decision: Decision, reading) -> None:
        """Record a stop at `now`. After a run_time_cap stop no START until
        the 5h window the run started in has reset (decide.run_cap_until)."""
        started = self.data.get("started_at")
        known = self.data.pop("run_window_reset", None)
        self.data.update(started_at=None, probe=False, observed=False)
        if "run_time_cap" in decision.reasons and started is not None:
            if reading is None:  # schedule-only: one nominal 5-hour period
                length, resets = float(FIVE_HOUR_SECONDS), [known]
            else:
                length = reading.five_hour.window_seconds
                resets = [known, reading.five_hour.resets_at]
            self.data["cap_until"] = run_cap_until(started, length, resets)
            self.data["cap_run_started_at"] = started
        self.save()


class DecisionLog:
    """Dedupes dispatcher.decision and error events (change or hourly)."""

    def __init__(self, path: Path | None = None):
        self.path = path or paths.state_dir() / "dispatcher.json"

    def should_emit(self, key: str, wall: float) -> bool:
        data = paths.read_json(self.path, {})
        if data.get("key") == key and wall - float(data.get("ts", 0)) < HEARTBEAT_SECONDS:
            return False
        paths.write_json(self.path, {"key": key, "ts": wall})
        return True


@dataclass
class TickResult:
    ok: bool
    line: str
    decision: str = "ERROR"
    action: str = "none"
    # Seconds until the 5h reset as projected this tick, when known.
    open5: float | None = None


MIN_SLEEP_SECONDS = 15


def next_sleep(cfg: Config | None, open5: float | None) -> float:
    """Seconds until the next tick.

    Normally interval_seconds. While the 5h window is open, the next tick is
    pulled in so it lands reset_margin_seconds before the reset:
    min(interval, open5 - margin), never less than MIN_SLEEP_SECONDS. A tick
    therefore always runs just before each reset, and a running agent is
    stopped there (decide: reset_imminent). With no usable reset time (no data,
    or a reading whose window has already reset) the interval is used.
    """
    interval = float(cfg.dispatcher.interval_seconds if cfg else 300)
    if cfg is None or open5 is None or open5 <= 0:
        return interval
    pulled = open5 - cfg.budget.reset_margin_seconds
    return max(float(MIN_SLEEP_SECONDS), min(interval, pulled))


def one_line(msg: str) -> str:
    """A message as one redacted log-safe line."""
    return events.redact(msg.replace('"', "'").replace("\n", " "))


def _error(msg: str, out: TextIO, now: float, open5: float | None = None) -> TickResult:
    """An error tick. open5 is the seconds until the 5h reset when the tick
    got a reading before it failed."""
    msg = one_line(msg)
    line = f'timestamp={ts_now(now)} decision=ERROR reason="{msg}"'
    print(line, file=out, flush=True)
    if DecisionLog().should_emit(f"ERROR|{msg}", now):
        events.emit("error", {"where": "dispatcher", "message": msg}, source="dispatcher", ts=now)
    return TickResult(False, line, open5=open5)


def tick(
    cfg: Config | None = None,
    mngr: Mngr | None = None,
    *,
    usage_text: str | None = None,
    agent_state: str | None = None,
    now: float | None = None,
    clock: Clock | None = None,
    out: TextIO | None = None,
    guard_critical=None,
    sources: Sequence[QuotaSource] | None = None,
    runner: AgentRunner | None = None,
    config_invalid: bool = False,
) -> TickResult:
    """One dispatcher tick at time `now` (epoch seconds), or at clock() when
    now is None. Every decision, log line, event and state write of the tick
    uses that one time. Never raises for expected failures.

    config_invalid: config.toml does not load and `cfg` is the last good
    config; the decision goes through decide.apply_config_invalid (no START,
    a running agent is stopped)."""
    if now is None:
        if clock is None:
            raise TypeError("tick() needs now or clock")
        now = clock()
    out = out or sys.stdout
    try:
        cfg = cfg or load_config()
    except ConfigError as exc:
        return _error(str(exc), out, now)
    mngr = mngr or Mngr()
    runner = runner or build_runner(cfg, mngr)
    if sources is None:
        sources = default_sources(cfg, mngr, usage_text, now)
    name = cfg.dispatcher.agent_name
    dry = cfg.dispatcher.dry_run
    dry_s = "true" if dry else "false"

    try:
        reading = merge_readings([source.read() for source in sources])
    except HarnessError as exc:
        return _error(str(exc), out, now)
    only_schedule = schedule_only(sources)
    # Seconds until the 5h reset of this reading, reported even if the tick
    # fails further on, so the loop can still aim its next tick at the reset.
    open5 = int(reading.five_hour.project(now)[0]) if reading is not None else None

    if reading is None and not only_schedule:
        line = (
            f"timestamp={ts_now(now)} decision=NODATA state=n/a action=none dry_run={dry_s}"
            ' reasons=nodata reason="no claude usage data yet"'
        )
        print(line, file=out, flush=True)
        _decision_event(Decision("NODATA", ["nodata"]), "n/a", "none", dry, now)
        return TickResult(True, line, "NODATA")

    try:
        state = agent_state or runner.state(name)
    except HarnessError as exc:
        return _error(str(exc), out, now, open5)

    run = RunState()

    def decide_now() -> Decision:
        if only_schedule:
            return decide_schedule_only(cfg, now, run.info(state))
        return decide(reading, cfg, now, run.info(state))

    pre = decide_now()
    for etype, data in run.observe(state, now, bool(pre.metrics.get("fresh")), reading):
        events.emit(etype, data, source="dispatcher", ts=now)
    decision = decide_now()
    if config_invalid:
        decision = apply_config_invalid(decision, state in RUNNING_STATES)
    action = plan_action(decision.decision, state)

    if not dry and action != "none":
        try:
            if guard_critical:
                guard_critical(True)
            if action == "start":
                runner.start(name, RESUME_MESSAGE)
                run.started(now, decision, reading)
                events.emit(
                    "agent.started",
                    {"agent": name, "reasons": decision.reasons, "probe": decision.probe},
                    source="dispatcher",
                    ts=now,
                )
            else:
                runner.stop(name)
                run.stopped(now, decision, reading)
                events.emit(
                    "agent.stopped",
                    {"agent": name, "reasons": decision.reasons},
                    source="dispatcher",
                    ts=now,
                )
        except HarnessError as exc:
            return _error(str(exc), out, now, open5)
        finally:
            if guard_critical:
                guard_critical(False)

    m = decision.metrics
    line = (
        f"timestamp={ts_now(now)} decision={decision.decision} state={state} action={action}"
        f" dry_run={dry_s} reasons={','.join(decision.reasons)}"
        f" el5={_fmt(m.get('el5'))} u5={_fmt(m.get('u5'))} open={_fmt(m.get('open'))}"
        f" elw={_fmt(m.get('elw'))} uw={_fmt(m.get('uw'))} age={_fmt(m.get('age'))}"
        f" src={_fmt(m.get('src'))}"
    )
    print(line, file=out, flush=True)
    _decision_event(decision, state, action, dry, now)
    return TickResult(True, line, decision.decision, action, m.get("open"))


def _decision_event(decision: Decision, state: str, action: str, dry: bool, now: float) -> None:
    key = f"{decision.decision}|{action}|{','.join(decision.reasons)}"
    if DecisionLog().should_emit(key, now):
        events.emit(
            "dispatcher.decision",
            {
                "decision": decision.decision,
                "reasons": decision.reasons,
                "state": state,
                "action": action,
                "dry_run": dry,
                "metrics": decision.metrics,
            },
            source="dispatcher",
            ts=now,
        )


# --- loop -------------------------------------------------------------------


def log(level: str, msg: str, now: float, out: TextIO | None = None) -> None:
    print(f'timestamp={ts_now(now)} level={level} msg="{msg}"', file=out or sys.stdout, flush=True)


def secret_state(name: str) -> str:
    return tokens.source(name)


def startup_summary(cfg: Config, now: float) -> None:
    def say(level: str, msg: str) -> None:
        log(level, msg, now)

    d, b = cfg.dispatcher, cfg.budget
    say(
        "INFO",
        f"config agent_name={d.agent_name} interval_seconds={d.interval_seconds}"
        f" dry_run={str(d.dry_run).lower()} mode={cfg.autonomy.mode} repos={len(cfg.repos)}",
    )
    say(
        "INFO",
        f"config start_after_window_elapsed={b.start_after_window_elapsed:g}"
        f" start_below_window_used={b.start_below_window_used:g}"
        f" stop_at_window_used={b.stop_at_window_used:g}"
        f" weekly_pace_margin={b.weekly_pace_margin:g} weekly_ceiling={b.weekly_ceiling:g}"
        f" max_run_minutes={b.max_run_minutes} max_data_age_minutes={b.max_data_age_minutes}",
    )
    say("INFO", f"config CLAUDE_CODE_OAUTH_TOKEN={secret_state('CLAUDE_CODE_OAUTH_TOKEN')}")
    for var in ("GH_TOKEN", "GH_TOKEN_FILE", "GITHUB_TOKEN"):
        if os.environ.get(var):
            say("WARN", f"{var} is set in this container; the GitHub token belongs in the broker")
    if os.environ.get("ANTHROPIC_API_KEY"):
        say(
            "WARN",
            "ANTHROPIC_API_KEY is set; use the subscription login token instead of an API key",
        )
    if d.dry_run:
        say(
            "INFO",
            "dry_run=true: the dispatcher logs decisions and never starts or stops the agent",
        )


def write_mngr_config() -> Path:
    """Write ~/.mngr/config.toml (profile pointer) and the profile settings."""
    host_dir = Path(os.environ.get("MNGR_HOST_DIR") or paths.home() / ".mngr")
    cfg = host_dir / "config.toml"
    (host_dir / "profiles").mkdir(parents=True, exist_ok=True)
    profile = ""
    try:
        for line in cfg.read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "profile":
                profile = value.strip().strip('"')
                break
    except OSError:
        pass
    if not profile:
        profile = "spare-change"
        cfg.write_text(f'profile = "{profile}"\n', encoding="utf-8")
    profile_dir = host_dir / "profiles" / profile
    profile_dir.mkdir(parents=True, exist_ok=True)
    settings = profile_dir / "settings.toml"
    settings.write_text(
        '[agent_types.claude]\nauto_dismiss_dialogs_at_startup = true\nupdate_policy = "NEVER"\n',
        encoding="utf-8",
    )
    return settings


class _Shutdown(Exception):
    pass


# --- last good config (issue #11) ---------------------------------------------------


def config_state_path() -> Path:
    """~/.spare-change/config.json: what the dispatcher's ConfigKeeper knows."""
    return paths.state_dir() / "config.json"


def read_config_state() -> dict:
    """The dispatcher's config state (ConfigKeeper.save), or {}.

    Keys: sha256 and loaded_at of the config in use, good (that config as
    data, None while the dispatcher has none), and error (None, or message,
    sha256 and since for the file that failed to load)."""
    data = paths.read_json(config_state_path(), {})
    return data if isinstance(data, dict) else {}


def last_good_config(state: dict) -> Config | None:
    """The config the dispatcher runs on, from read_config_state(), or None."""
    good = state.get("good")
    if not isinstance(good, dict):
        return None
    try:
        return parse_config(good, "(last good config)")
    except ConfigError:
        return None


def config_digest(raw: bytes) -> str:
    """The short sha256 by which the dispatcher names a config content."""
    return hashlib.sha256(raw).hexdigest()[:16]


STATUS_ENV = "SPARE_CHANGE_DISPATCHER_STATUS"


def dispatcher_status_path() -> Path | None:
    """Where the dispatcher status file goes (env SPARE_CHANGE_DISPATCHER_STATUS),
    or None to write none. compose.yaml points it into a directory that is
    bind-mounted from the host, for host/statusline-recorder.sh."""
    value = os.environ.get(STATUS_ENV, "")
    return Path(value) if value else None


def dispatcher_status(keeper: ConfigKeeper, now: float) -> dict:
    """The dispatcher status file's contents. Nothing secret: whether the
    config loads, the short sha256 of the bad content, since when the config
    has been invalid, and when this was written (epoch seconds)."""
    bad = keeper.error is not None
    return {
        "config_ok": not bad,
        "error_hash": keeper.error["sha256"] if bad else None,
        "since": clock.iso(keeper.invalid_since or keeper.error["since"]) if bad else None,
        "updated_at": int(now),
    }


class ConfigKeeper:
    """Loads config.toml before each tick and keeps the last good config.

    load() returns the config from the file when it loads and validates.
    When it does not, and an earlier load did, load() returns that earlier
    config: the dispatcher keeps running on it, and the loop passes
    config_invalid to the tick (no START, a running agent is stopped). The
    problem is reported once per distinct file content (by its sha256; an
    unreadable file by its message) until the file loads again, and repeated
    every HEARTBEAT_SECONDS while the file stays invalid: an `error` event
    with where=config and an ERROR log line. When the file is valid again it
    is used, and a config.reloaded event is emitted. With no earlier good
    config (startup) load() raises ConfigError.

    The state is written to config_state_path() for `spare-change status`.
    It holds the config in use as data; config.toml holds no secrets (they
    come from the environment and podman secrets), and messages are redacted.
    Every load() also writes the dispatcher status file
    (dispatcher_status_path), when one is configured.
    """

    def __init__(
        self,
        path: Path | str | None = None,
        env: dict[str, str] | None = None,
        out: TextIO | None = None,
    ):
        self.path = path
        self.env = env
        self.out = out
        self.good: Config | None = None
        self.good_sha256: str | None = None
        self.loaded_at: float | None = None
        # The current problem: message, sha256 and since (epoch), or None.
        self.error: dict | None = None
        self.invalid_since: float | None = None
        # Problems reported since the last good load (sha256 keys).
        self.reported: set[str] = set()
        # When the problem was last reported (first report or reminder).
        self.reported_at: float | None = None
        self._status_warned = False

    @property
    def invalid(self) -> bool:
        """config.toml does not load or validate right now."""
        return self.error is not None

    def load(self, now: float) -> Config:
        digest = None
        try:
            try:
                where, raw = read_config_bytes(self.path)
                digest = config_digest(raw)
                cfg = config_from_bytes(raw, where, self.env)
            except ConfigError as exc:
                message = one_line(str(exc))
                key = digest or config_digest(message.encode())
                self._invalid(message, key, now)
                if self.good is None:
                    raise
                return self.good
            self._valid(cfg, digest, now)
            return cfg
        finally:
            self.write_status(now)

    def _valid(self, cfg: Config, digest: str, now: float) -> None:
        recovered = self.error
        changed = digest != self.good_sha256 or recovered is not None or self.good is None
        if digest != self.good_sha256 or self.good is None:
            self.loaded_at = now
        self.good, self.good_sha256 = cfg, digest
        self.error = None
        if recovered is not None:
            log("INFO", f"config valid again (sha256 {digest}); using it", now, self.out)
            events.emit(
                "config.reloaded",
                {
                    "sha256": digest,
                    "invalid_since": clock.iso(self.invalid_since or recovered["since"]),
                    "previous_error": recovered["message"],
                },
                source="dispatcher",
                ts=now,
            )
            self.invalid_since = None
            self.reported.clear()
            self.reported_at = None
        if changed:
            self.save()

    def _invalid(self, message: str, key: str, now: float) -> None:
        if self.error is None or self.error["sha256"] != key:
            self.error = {"message": message, "sha256": key, "since": now}
            if self.invalid_since is None:
                self.invalid_since = now
            self.save()  # status shows the current problem
        if key not in self.reported:
            self.reported.add(key)
            self._report(now, reminder=False)
        elif self.reported_at is None or now - self.reported_at >= HEARTBEAT_SECONDS:
            self._report(now, reminder=True)

    def _report(self, now: float, reminder: bool) -> None:
        """The error event and ERROR log line for the current problem."""
        self.reported_at = now
        message, key = self.error["message"], self.error["sha256"]
        since = clock.iso(self.invalid_since or self.error["since"])
        if self.good is not None:
            using = (
                f"keeping the last good config (loaded at {clock.iso(self.loaded_at)});"
                " the agent is not started, and a running one is stopped, until config.toml loads"
            )
        else:
            using = "no good config loaded yet"
        prefix = f"config still invalid since {since}: " if reminder else ""
        log("ERROR", f"{prefix}{message} ({using})", now, self.out)
        events.emit(
            "error",
            {
                "where": "config",
                "message": message,
                "sha256": key,
                "using_config_loaded_at": clock.iso(self.loaded_at) if self.good else None,
                "invalid_since": since,
                "reminder": reminder,
            },
            source="dispatcher",
            ts=now,
        )

    def save(self) -> None:
        data = {
            "sha256": self.good_sha256 if self.good else None,
            "loaded_at": clock.iso(self.loaded_at) if self.good else None,
            "good": self.good.model_dump(mode="json") if self.good else None,
            "error": None
            if self.error is None
            else {**self.error, "since": clock.iso(self.error["since"])},
        }
        with contextlib.suppress(OSError):
            paths.write_json(config_state_path(), data)

    def write_status(self, now: float) -> None:
        """Write the dispatcher status file (mode 0644, so the host user can
        read it whatever uid the container maps to). A failure is logged
        once and otherwise ignored."""
        path = dispatcher_status_path()
        if path is None:
            return
        try:
            paths.write_json(path, dispatcher_status(self, now), mode=0o644)
        except OSError as exc:
            if not self._status_warned:
                self._status_warned = True
                log("WARN", f"cannot write {path}: {exc.strerror or exc}", now, self.out)


# --- sleep and fail-safe after a failed tick (issue #16) ---------------------------

BACKOFF_SECONDS = 60


@dataclass
class LoopState:
    """What the loop carries from tick to tick."""

    # Epoch of the 5h reset as last seen in a reading, when one was.
    last_reset: float | None = None
    # Consecutive error ticks.
    failures: int = 0
    # The last_reset before which failsafe_stop last stopped the agent.
    failsafe_reset: float | None = None
    # The invalid_since of the config problem for which config_invalid_stop
    # last tried to stop an agent whose state could not be read.
    config_stop_since: float | None = None


def error_backoff(cfg: Config, failures: int) -> float:
    """Sleep after the failures-th consecutive error tick: min(interval,
    BACKOFF_SECONDS), doubled per further error, capped at interval."""
    interval = float(cfg.dispatcher.interval_seconds)
    base = min(interval, float(BACKOFF_SECONDS))
    return min(interval, base * 2 ** min(max(failures, 1) - 1, 20))


def plan_sleep(cfg: Config, res: TickResult, now: float, loop: LoopState) -> float:
    """Seconds until the next tick after `res` (the tick at `now`), updating
    `loop`.

    A tick with a reading aims at its own reset (next_sleep), exactly as
    before. A tick without one (an error before the reading, or NODATA) aims
    at the last known reset instead, so it is still pulled in to land
    reset_margin_seconds before it. After an error tick the sleep is also at
    most error_backoff().
    """
    if res.open5 is not None:
        loop.last_reset = now + res.open5
    loop.failures = 0 if res.ok else loop.failures + 1
    open5 = res.open5
    if open5 is None and loop.last_reset is not None:
        open5 = loop.last_reset - now
    sleep = next_sleep(cfg, open5)
    if loop.failures:
        sleep = min(sleep, error_backoff(cfg, loop.failures))
    return sleep


def failsafe_stop(
    cfg: Config,
    runner: AgentRunner,
    res: TickResult,
    now: float,
    loop: LoopState,
    out: TextIO | None = None,
    guard_critical=None,
) -> str:
    """After a tick that reached no decision (an error, or NODATA): stop an
    agent that is or may be running when the last known 5h reset is within
    interval_seconds + reset_margin_seconds, the reset_imminent threshold.

    A tick that cannot decide cannot apply reset_imminent, and a running
    agent would run into the reset and open the next window. The agent's
    state is read first; when that fails too, it may be running and the stop
    is attempted anyway, once per reset (after a fail-safe stop only a
    readable RUNNING state triggers another). Agents in other states
    (STOPPED, MISSING, ...) are left alone, and dry_run only logs. A failed
    stop is reported as an error; plan_sleep has already pulled the next tick
    in towards reset - reset_margin_seconds (at least MIN_SLEEP_SECONDS
    apart), and each of those ticks tries again until the reset passes.

    Returns what happened: none, stopped, dry_run or failed.
    """
    out = out or sys.stdout
    if res.ok and res.decision != NODATA:
        return "none"
    if loop.last_reset is None:
        return "none"
    left = loop.last_reset - now
    if not 0 < left <= cfg.dispatcher.interval_seconds + cfg.budget.reset_margin_seconds:
        return "none"
    reasons = ["reset_imminent", "tick_error" if not res.ok else "nodata"]
    result = _stop_unseen(
        cfg,
        runner,
        now,
        reasons,
        f"fail-safe stop: 5h reset in {left:.0f}s",
        loop.failsafe_reset == loop.last_reset,
        out,
        guard_critical,
    )
    if result == "stopped":
        loop.failsafe_reset = loop.last_reset
    return result


def _stop_unseen(
    cfg: Config,
    runner: AgentRunner,
    now: float,
    reasons: list[str],
    what: str,
    unknown_done: bool,
    out: TextIO,
    guard_critical,
) -> str:
    """Stop the agent after a tick that reached no decision, if it is
    running or its state cannot be read (unless unknown_done: a stop for an
    unreadable state was already made). Returns none, stopped, dry_run or
    failed."""
    name = cfg.dispatcher.agent_name
    try:
        state: str | None = runner.state(name)
    except HarnessError:
        state = None  # unknown: may be running
    if state is not None and state not in RUNNING_STATES:
        return "none"
    if state is None and unknown_done:
        return "none"  # stopped already; nothing has started it since
    shown = state or "unknown"
    what = f"{what}, agent state {shown}"
    if cfg.dispatcher.dry_run:
        log("WARN", f"{what} (dry_run: not stopped)", now, out)
        return "dry_run"
    try:
        if guard_critical:
            guard_critical(True)
        runner.stop(name)
    except HarnessError as exc:
        _error(f"{what}: stop failed: {exc}", out, now)
        return "failed"
    finally:
        if guard_critical:
            guard_critical(False)
    RunState().stopped(now, Decision(STOP, reasons), None)
    log("WARN", f"{what}: stopped", now, out)
    events.emit(
        "agent.stopped",
        {"agent": name, "reasons": reasons, "failsafe": True, "state": shown},
        source="dispatcher",
        ts=now,
    )
    return "stopped"


def config_invalid_stop(
    cfg: Config,
    runner: AgentRunner,
    res: TickResult,
    now: float,
    loop: LoopState,
    invalid_since: float | None,
    out: TextIO | None = None,
    guard_critical=None,
) -> str:
    """While config.toml is invalid, after a tick that reached no decision
    (an error, or NODATA): stop an agent that is or may be running. A tick
    that decides stops it itself (decide.apply_config_invalid); this covers
    the ticks that cannot. An unreadable state triggers one stop per invalid
    period. Returns none, stopped, dry_run or failed."""
    out = out or sys.stdout
    if res.ok and res.decision != NODATA:
        return "none"
    reasons = [CONFIG_INVALID, "tick_error" if not res.ok else "nodata"]
    result = _stop_unseen(
        cfg,
        runner,
        now,
        reasons,
        "fail-safe stop: config.toml is invalid",
        loop.config_stop_since == invalid_since,
        out,
        guard_critical,
    )
    if result == "stopped":
        loop.config_stop_since = invalid_since
    return result


class Loop:
    """The dispatcher loop, one step per tick. run_loop drives it with the
    real clock and sleeps; tests call step() with their own times.

    runner and sources (a function of the tick time returning the quota
    sources) default to the configured harness, built per tick."""

    def __init__(
        self,
        keeper: ConfigKeeper,
        *,
        runner: AgentRunner | None = None,
        sources: Callable[[float], Sequence[QuotaSource]] | None = None,
        out: TextIO | None = None,
        guard_critical=None,
    ):
        self.keeper = keeper
        self.runner = runner
        self.sources = sources
        self.out = out
        self.guard_critical = guard_critical
        self.state = LoopState()
        self.last: TickResult | None = None

    def step(self, now: float) -> float:
        """Run the tick at `now`; return the seconds to sleep before the next."""
        out = self.out or sys.stdout
        cfg = self.keeper.load(now)
        invalid = bool(getattr(self.keeper, "invalid", False))
        runner = self.runner or build_runner(cfg, Mngr())
        try:
            res = tick(
                cfg,
                now=now,
                out=out,
                runner=runner,
                sources=self.sources(now) if self.sources else None,
                guard_critical=self.guard_critical,
                config_invalid=invalid,
            )
        except _Shutdown:
            raise
        except Exception as exc:  # keep looping on unexpected failures
            res = _error(f"unexpected {type(exc).__name__}: {exc}", out, now)
        self.last = res
        sleep = plan_sleep(cfg, res, now, self.state)
        try:
            done = failsafe_stop(cfg, runner, res, now, self.state, out, self.guard_critical)
            if invalid and done != "stopped":
                config_invalid_stop(
                    cfg,
                    runner,
                    res,
                    now,
                    self.state,
                    getattr(self.keeper, "invalid_since", None),
                    out,
                    self.guard_critical,
                )
        except _Shutdown:
            raise
        except Exception as exc:
            _error(f"unexpected in fail-safe stop {type(exc).__name__}: {exc}", out, now)
        return sleep


def run_loop(clock: Clock) -> int:
    """Tick every interval_seconds (pulled in before a 5h reset, see
    plan_sleep) until SIGTERM or SIGINT. `clock` gives each tick its time.
    See Loop and ConfigKeeper for what happens when a tick or the config
    fails."""
    stop = threading.Event()
    critical = {"on": False}

    def on_signal(signum, _frame):
        stop.set()
        # Abort a tick that is waiting on mngr, unless it is starting or
        # stopping the agent; that finishes first.
        if not critical["on"]:
            raise _Shutdown

    def set_critical(value: bool) -> None:
        critical["on"] = value

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    try:
        keeper = ConfigKeeper()
        try:
            cfg = keeper.load(clock())
        except ConfigError:
            return 2  # ConfigKeeper logged it
        startup_summary(cfg, clock())
        try:
            log("INFO", f"wrote {write_mngr_config()}", clock())
        except OSError as exc:
            log("ERROR", f"cannot write mngr config: {exc}", clock())
            return 2
        events.emit(
            "dispatcher.started",
            {"dry_run": cfg.dispatcher.dry_run},
            source="dispatcher",
            ts=clock(),
        )

        loop = Loop(keeper, guard_critical=set_critical)
        while not stop.is_set():
            sleep = loop.step(clock())
            if stop.is_set():
                break
            stop.wait(sleep)
    except _Shutdown:
        pass
    log("INFO", "stop requested; exiting", clock())
    events.emit("dispatcher.stopped", {}, source="dispatcher", ts=clock())
    return 0
