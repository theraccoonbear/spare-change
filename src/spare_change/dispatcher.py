"""Dispatcher: one tick reads usage and agent state, decides, and acts.

Each tick prints exactly one key=value line on stdout (for `make logs`) and
records a dispatcher.decision event when the decision, action or reasons
change, plus an hourly heartbeat.
"""

from __future__ import annotations

import os
import signal
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from spare_change import events, paths, tokens
from spare_change.config import Config, ConfigError, load_config
from spare_change.decide import START, STOP, Decision, RunInfo, decide
from spare_change.mngr import Mngr, MngrError
from spare_change.usage import Reading, UsageError, merge, parse_usage, read_host

RUNNING_STATES = ("RUNNING", "WAITING", "RUNNING_BACKGROUND")
HEARTBEAT_SECONDS = 3600
RESUME_MESSAGE = (
    "Continue where you left off. Follow the spare-change-triage skill: run"
    " `spare-change task next` first."
)


def plan_action(decision: str, state: str) -> str:
    if state == "STOPPED":
        return "start" if decision == START else "none"
    if state in RUNNING_STATES:
        return "stop" if decision == STOP else "none"
    return "none"


def ts_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _fmt(value) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


class RunState:
    """~/.spare-change/run.json: the current run and probe bookkeeping."""

    def __init__(self, path: Path | None = None):
        self.path = path or paths.state_dir() / "run.json"
        self.data = paths.read_json(self.path, {})

    def save(self) -> None:
        paths.write_json(self.path, self.data)

    def info(self, state: str) -> RunInfo:
        return RunInfo(
            running=state in RUNNING_STATES,
            started_at=self.data.get("started_at"),
            probe=bool(self.data.get("probe")),
            cap_until=self.data.get("cap_until"),
        )

    def observe(self, state: str, now: float, fresh: bool) -> list[tuple[str, dict]]:
        """Reconcile with the observed agent state. Returns events to emit."""
        out: list[tuple[str, dict]] = []
        changed = False
        running = state in RUNNING_STATES
        if running and self.data.get("started_at") is None:
            self.data.update(started_at=now, probe=False, observed=True)
            changed = True
        elif not running and self.data.get("started_at") is not None:
            out.append(("agent.stopped", {"reasons": ["observed_not_running"], "state": state}))
            self.data.update(started_at=None, probe=False, observed=False)
            changed = True
        if running and self.data.get("probe") and fresh:
            self.data["probe"] = False
            changed = True
        if changed:
            self.save()
        return out

    def started(self, now: float, decision: Decision) -> None:
        self.data.update(started_at=now, probe=decision.probe, observed=False)
        self.data.pop("last_probe_at", None)  # written by older versions
        self.save()

    def stopped(self, now: float, decision: Decision, reading) -> None:
        self.data.update(started_at=None, probe=False, observed=False)
        if "run_time_cap" in decision.reasons:
            five = reading.five_hour
            until = five.resets_at if five.resets_at and five.resets_at > now else None
            self.data["cap_until"] = until or now + five.window_seconds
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


def host_reading(cfg: Config) -> Reading | None:
    """The host status-line reading, or None. An unreadable or malformed file
    is ignored and reported once as an error event (again only after the file
    changes, or after it was fine in between)."""
    path = cfg.usage.host_usage_file
    reading, err = read_host(path)
    state_path = paths.state_dir() / "host-usage.json"
    reported = paths.read_json(state_path, {}).get("bad")
    if err is None:
        if reported is not None:
            paths.write_json(state_path, {})
        return reading
    try:
        st = Path(path).stat()
        sig = f"{st.st_mtime_ns}:{st.st_size}:{err}"
    except OSError:
        sig = err
    if sig != reported:
        paths.write_json(state_path, {"bad": sig})
        msg = events.redact(err.replace("\n", " "))
        events.emit("error", {"where": "host_usage", "message": msg}, source="dispatcher")
    return None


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


def _error(msg: str, out: TextIO) -> TickResult:
    msg = events.redact(msg.replace('"', "'").replace("\n", " "))
    line = f'timestamp={ts_now()} decision=ERROR reason="{msg}"'
    print(line, file=out, flush=True)
    if DecisionLog().should_emit(f"ERROR|{msg}", time.time()):
        events.emit("error", {"where": "dispatcher", "message": msg}, source="dispatcher")
    return TickResult(False, line)


def tick(
    cfg: Config | None = None,
    mngr: Mngr | None = None,
    *,
    usage_text: str | None = None,
    agent_state: str | None = None,
    now: float | None = None,
    out: TextIO | None = None,
    guard_critical=None,
) -> TickResult:
    """One dispatcher tick. Never raises for expected failures."""
    out = out or sys.stdout
    mngr = mngr or Mngr()
    try:
        cfg = cfg or load_config()
    except ConfigError as exc:
        return _error(str(exc), out)
    name = cfg.dispatcher.agent_name
    dry = cfg.dispatcher.dry_run
    dry_s = "true" if dry else "false"

    try:
        text = (
            usage_text
            if usage_text is not None
            else mngr.usage(cfg.budget.max_data_age_minutes * 60)
        )
        mngr_reading = parse_usage(text)
    except (MngrError, UsageError) as exc:
        return _error(str(exc), out)
    reading = merge(mngr_reading, host_reading(cfg))

    if reading is None:
        line = (
            f"timestamp={ts_now()} decision=NODATA state=n/a action=none dry_run={dry_s}"
            ' reasons=nodata reason="no claude usage data yet"'
        )
        print(line, file=out, flush=True)
        _decision_event(Decision("NODATA", ["nodata"]), "n/a", "none", dry)
        return TickResult(True, line, "NODATA")

    if now is None:
        now = reading.now if reading.now is not None else time.time()

    try:
        state = agent_state or mngr.state(name)
    except MngrError as exc:
        return _error(str(exc), out)

    run = RunState()
    pre = decide(reading, cfg, now, run.info(state))
    for etype, data in run.observe(state, now, bool(pre.metrics.get("fresh"))):
        events.emit(etype, data, source="dispatcher")
    decision = decide(reading, cfg, now, run.info(state))
    action = plan_action(decision.decision, state)

    if not dry and action != "none":
        try:
            if guard_critical:
                guard_critical(True)
            if action == "start":
                mngr.start(name, RESUME_MESSAGE)
                run.started(now, decision)
                events.emit(
                    "agent.started",
                    {"agent": name, "reasons": decision.reasons, "probe": decision.probe},
                    source="dispatcher",
                )
            else:
                mngr.stop(name)
                run.stopped(now, decision, reading)
                events.emit(
                    "agent.stopped",
                    {"agent": name, "reasons": decision.reasons},
                    source="dispatcher",
                )
        except MngrError as exc:
            return _error(str(exc), out)
        finally:
            if guard_critical:
                guard_critical(False)

    m = decision.metrics
    line = (
        f"timestamp={ts_now()} decision={decision.decision} state={state} action={action}"
        f" dry_run={dry_s} reasons={','.join(decision.reasons)}"
        f" el5={_fmt(m.get('el5'))} u5={_fmt(m.get('u5'))} open={_fmt(m.get('open'))}"
        f" elw={_fmt(m.get('elw'))} uw={_fmt(m.get('uw'))} age={_fmt(m.get('age'))}"
        f" src={_fmt(m.get('src'))}"
    )
    print(line, file=out, flush=True)
    _decision_event(decision, state, action, dry)
    return TickResult(True, line, decision.decision, action, m.get("open"))


def _decision_event(decision: Decision, state: str, action: str, dry: bool) -> None:
    key = f"{decision.decision}|{action}|{','.join(decision.reasons)}"
    if DecisionLog().should_emit(key, time.time()):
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
        )


# --- loop -------------------------------------------------------------------


def log(level: str, msg: str, out: TextIO | None = None) -> None:
    print(f'timestamp={ts_now()} level={level} msg="{msg}"', file=out or sys.stdout, flush=True)


def secret_state(name: str) -> str:
    return tokens.source(name)


def startup_summary(cfg: Config) -> None:
    d, b = cfg.dispatcher, cfg.budget
    log(
        "INFO",
        f"config agent_name={d.agent_name} interval_seconds={d.interval_seconds}"
        f" dry_run={str(d.dry_run).lower()} mode={cfg.autonomy.mode} repos={len(cfg.repos)}",
    )
    log(
        "INFO",
        f"config start_after_window_elapsed={b.start_after_window_elapsed:g}"
        f" start_below_window_used={b.start_below_window_used:g}"
        f" stop_at_window_used={b.stop_at_window_used:g}"
        f" weekly_pace_margin={b.weekly_pace_margin:g} weekly_ceiling={b.weekly_ceiling:g}"
        f" max_run_minutes={b.max_run_minutes} max_data_age_minutes={b.max_data_age_minutes}",
    )
    log("INFO", f"config CLAUDE_CODE_OAUTH_TOKEN={secret_state('CLAUDE_CODE_OAUTH_TOKEN')}")
    for var in ("GH_TOKEN", "GH_TOKEN_FILE", "GITHUB_TOKEN"):
        if os.environ.get(var):
            log("WARN", f"{var} is set in this container; the GitHub token belongs in the broker")
    if os.environ.get("ANTHROPIC_API_KEY"):
        log("WARN", "ANTHROPIC_API_KEY is set; use the Max login token instead of an API key")
    if d.dry_run:
        log(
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


def run_loop() -> int:
    """Tick every interval_seconds (pulled in before a 5h reset, see
    next_sleep) until SIGTERM or SIGINT."""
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
        try:
            cfg = load_config()
        except ConfigError as exc:
            log("ERROR", str(exc).replace("\n", " "))
            return 2
        startup_summary(cfg)
        try:
            log("INFO", f"wrote {write_mngr_config()}")
        except OSError as exc:
            log("ERROR", f"cannot write mngr config: {exc}")
            return 2
        events.emit("dispatcher.started", {"dry_run": cfg.dispatcher.dry_run}, source="dispatcher")

        while not stop.is_set():
            try:
                cfg = load_config()
            except ConfigError:
                cfg = None
            open5 = None
            try:
                open5 = tick(cfg, guard_critical=set_critical).open5
            except _Shutdown:
                raise
            except Exception as exc:  # keep looping on unexpected failures
                _error(f"unexpected {type(exc).__name__}: {exc}", sys.stdout)
            if stop.is_set():
                break
            stop.wait(next_sleep(cfg, open5))
    except _Shutdown:
        pass
    log("INFO", "stop requested; exiting")
    events.emit("dispatcher.stopped", {}, source="dispatcher")
    return 0
