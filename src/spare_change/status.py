"""`spare-change status`: config summary, usage, decision, agent, triage."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TextIO

from spare_change import client, clock, events, paths, tasks
from spare_change.config import Config, config_path
from spare_change.decide import apply_config_invalid, decide, decide_schedule_only
from spare_change.dispatcher import (
    RUNNING_STATES,
    RunState,
    plan_action,
    read_config_state,
    secret_state,
)
from spare_change.errors import HarnessError
from spare_change.mngr import Mngr, MngrError
from spare_change.quota import QuotaSource, schedule_only
from spare_change.runner import AgentRunner, build_runner
from spare_change.usage import UsageError, merge, parse_usage, read_host


def _ts(epoch) -> str:
    if epoch is None:
        return "n/a"
    return clock.iso(float(epoch))


def broker_lines(info_fn=None) -> list[str]:
    """The broker section: reachability and the GitHub token's expiry."""
    try:
        info = (info_fn or (lambda: client.call("info")))()
    except client.ClientError as exc:
        return [f"broker: unreachable ({exc})"]
    tok = info.get("token") or {}
    exp = (tok.get("expires") or "")[:10]
    lines = [f"broker: reachable  identity={info.get('name')} role={info.get('role')}"]
    if exp:
        lines.append(f"github token expires: {exp}  days_left: {tok.get('days_left')}")
    elif tok.get("checked_at"):
        lines.append("github token expires: no expiry header seen")
    else:
        lines.append("github token expires: not checked yet")
    if tok.get("error"):
        lines.append(f"github token check error: {tok['error']}")
    return lines


def config_problem_lines(state: dict, config_invalid: bool = False) -> list[str]:
    """The config problem the dispatcher reports (dispatcher.ConfigKeeper),
    if any. config_invalid: the status itself runs on the last good config."""
    lines = []
    if config_invalid:
        lines.append(
            "config: INVALID; showing the dispatcher's last good config"
            f" (loaded at {state.get('loaded_at') or 'n/a'})"
        )
    err = state.get("error")
    if isinstance(err, dict):
        if state.get("good"):
            using = (
                f"the dispatcher keeps the last good config (loaded at {state.get('loaded_at')})"
            )
        else:
            using = "the dispatcher has no good config"
        lines.append(f"config error since {err.get('since')} (sha256 {err.get('sha256')}): {using}")
        lines.append(f"  {err.get('message')}")
    return lines


def _usage_section(cfg: Config, w, mngr: Mngr, usage_text: str | None):
    """Write the usage lines; returns the merged reading (or None)."""
    mngr_reading = None
    try:
        text = (
            usage_text
            if usage_text is not None
            else mngr.usage(cfg.budget.max_data_age_minutes * 60)
        )
        mngr_reading = parse_usage(text)
    except (MngrError, UsageError) as exc:
        w(f"error: {exc}\n")
    host_path = cfg.usage.host_usage_file
    host, host_err = read_host(host_path)
    reading = merge(mngr_reading, host)
    w(f"mngr: updated_at={_ts(mngr_reading.updated_at) if mngr_reading else 'none'}\n")
    if not host_path:
        w("host: disabled\n")
    elif host_err:
        w(f"host: ignored ({host_err})\n")
    else:
        seen = f"updated_at={_ts(host.updated_at)}" if host else "no file yet"
        w(f"host: {seen}  file={host_path}\n")
    if reading is not None:
        w(f"source: {reading.source}\n")
        w(f"updated_at: {_ts(reading.updated_at)}  is_stale: {str(reading.is_stale).lower()}\n")
        for label, win in (("5h", reading.five_hour), ("7d", reading.seven_day)):
            w(
                f"{label}: used={win.used:g}% resets_at={_ts(win.resets_at)}"
                f" overage={str(win.overage).lower()}\n"
            )
    else:
        w("no claude usage data\n")
    return reading


def render(cfg: Config, out: TextIO, mngr: Mngr | None = None, usage_text: str | None = None,
           agent_state: str | None = None, broker_info=None,
           sources: Sequence[QuotaSource] | None = None,
           runner: AgentRunner | None = None,
           now: float | None = None, config_invalid: bool = False) -> int:  # fmt: skip
    """Write the status report. `now` (epoch seconds) is the decision time;
    None reads the clock (the CLI). config_invalid: config.toml does not
    load and `cfg` is the dispatcher's last good config."""
    if now is None:
        now = clock.now()
    mngr = mngr or Mngr()
    runner = runner or build_runner(cfg, mngr)
    only_schedule = sources is not None and schedule_only(sources)
    w = out.write
    d, b, s, a = cfg.dispatcher, cfg.budget, cfg.schedule, cfg.autonomy
    w("== config\n")
    w(f"path: {config_path()}\n")
    for line in config_problem_lines(read_config_state(), config_invalid):
        w(line + "\n")
    w(
        f"agent: {d.agent_name}  interval: {d.interval_seconds}s"
        f"  dry_run: {str(d.dry_run).lower()}\n"
    )
    w(f"schedule: tz={s.timezone} active_hours={s.active_hours or 'any'}")
    w(f" open_window_hours={s.open_window_hours or 'none'}")
    w(f" pause_until={s.pause_until or 'none'}\n")
    w(
        f"budget: start_after_window_elapsed={b.start_after_window_elapsed:g}"
        f" start_below_window_used={b.start_below_window_used:g}"
        f" stop_at_window_used={b.stop_at_window_used:g}"
        f" weekly_pace_margin={b.weekly_pace_margin:g}"
        f" weekly_ceiling={b.weekly_ceiling:g} max_run_minutes={b.max_run_minutes}"
        f" max_data_age_minutes={b.max_data_age_minutes} probe_minutes={b.probe_minutes}"
        f" reset_margin_seconds={b.reset_margin_seconds} min_run_seconds={b.min_run_seconds}\n"
    )
    w(f"autonomy: mode={a.mode} max_open_draft_prs={a.max_open_draft_prs}")
    w(f" max_new_prs_per_day={a.max_new_prs_per_day}\n")
    w(f"method: model={cfg.method.model} require_repro={cfg.method.require_repro}")
    w(f" one_issue_at_a_time={cfg.method.one_issue_at_a_time}\n")
    w(f"secrets: CLAUDE_CODE_OAUTH_TOKEN={secret_state('CLAUDE_CODE_OAUTH_TOKEN')}")
    w(" GH_TOKEN=broker only\n")

    w("\n== github broker\n")
    for line in broker_lines(broker_info):
        w(line + "\n")

    w("\n== usage\n")
    if only_schedule:
        w("quota: none (schedule-only mode)\n")
        reading = None
    else:
        reading = _usage_section(cfg, w, mngr, usage_text)

    w("\n== agent\n")
    state = agent_state
    if state is None:
        try:
            state = runner.state(d.agent_name)
        except HarnessError as exc:
            w(f"error: {exc}\n")
            state = "UNKNOWN"
    run = RunState()
    w(f"state: {state}  run_started_at: {_ts(run.data.get('started_at'))}")
    w(f"  probe: {str(bool(run.data.get('probe'))).lower()}\n")

    w("\n== decision\n")
    if only_schedule:
        dec = decide_schedule_only(cfg, now, run.info(state))
    else:
        dec = decide(reading, cfg, now, run.info(state))
    if config_invalid:
        # As the dispatcher decides while the file is invalid.
        dec = apply_config_invalid(dec, state in RUNNING_STATES)
    m = dec.metrics
    w(f"decision: {dec.decision}  action: {plan_action(dec.decision, state)}")
    w(f"  (dry_run={str(d.dry_run).lower()})\n")
    w(f"reasons: {', '.join(dec.reasons)}\n")
    if m and "el5" in m:
        w(
            f"metrics: el5={m['el5']:g} u5={m['u5']:g} open={m['open']}s elw={m['elw']:g}"
            f" uw={m['uw']:g} age={m['age']}s fresh={str(m['fresh']).lower()} src={m['src']}\n"
        )

    w("\n== triage\n")
    _, data = tasks.Store.load()
    cur = data.get("current")
    w(
        f"current: {cur['repo']}#{cur['number']} {cur.get('title', '')}\n"
        if cur
        else "current: none\n"
    )
    for row in tasks.progress(cfg):
        w(
            f"{row['repo']}: priority={row['priority']} mode={row['mode']}"
            f" triaged={row['triaged']} commented={row['commented']}"
            f" last_done={row['last_done'] or 'n/a'}\n"
        )

    w("\n== recent events\n")
    for ev in events.tail(5, paths.events_file()):
        w(f"{ev.get('ts')} {ev.get('type')} {ev.get('source')}\n")
    return 0
