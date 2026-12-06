"""Configuration: TOML file validated with pydantic.

Secrets never live here. CLAUDE_CODE_OAUTH_TOKEN and GH_TOKEN come from the
environment (.env). Everything else is in config.toml, whose path is
SPARE_CHANGE_CONFIG (default /etc/spare-change/config.toml).
"""

from __future__ import annotations

import os
import re
import tomllib
from datetime import date, datetime, time
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

DEFAULT_CONFIG_PATH = "/etc/spare-change/config.toml"

Mode = Literal["triage", "comment", "draft-pr"]
MODE_ORDER: dict[str, int] = {"triage": 0, "comment": 1, "draft-pr": 2}

_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_AGENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


class ConfigError(Exception):
    """Raised when the config file is missing or invalid."""


def mode_min(a: str, b: str) -> str:
    """The lower (more restrictive) of two modes."""
    return a if MODE_ORDER[a] <= MODE_ORDER[b] else b


def mode_at_least(have: str, need: str) -> bool:
    return MODE_ORDER[have] >= MODE_ORDER[need]


def parse_hhmm(text: str) -> time:
    m = _HHMM.match(text)
    if not m:
        raise ValueError(f"'{text}' is not HH:MM (24-hour)")
    return time(int(m.group(1)), int(m.group(2)))


def parse_range(text: str) -> tuple[time, time]:
    parts = text.split("-")
    if len(parts) != 2:
        raise ValueError(f"hours entry '{text}' must look like HH:MM-HH:MM")
    return parse_hhmm(parts[0].strip()), parse_hhmm(parts[1].strip())


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DispatcherConfig(_Strict):
    agent_name: str = "spare-change"
    interval_seconds: int = Field(300, ge=1)
    dry_run: bool = True

    @field_validator("agent_name")
    @classmethod
    def _agent_name(cls, v: str) -> str:
        if not _AGENT.match(v):
            raise ValueError("agent_name must be non-empty and use letters, digits, _ . -")
        return v


class ScheduleConfig(_Strict):
    timezone: str = "America/Chicago"
    active_hours: list[str] = Field(default_factory=list)
    # Local times in which the agent may open a new 5h window (see decide.py).
    open_window_hours: list[str] = Field(default_factory=list)
    pause_until: str = ""

    @field_validator("timezone")
    @classmethod
    def _tz(cls, v: str) -> str:
        try:
            ZoneInfo(v)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown timezone '{v}'") from exc
        return v

    @field_validator("active_hours", "open_window_hours")
    @classmethod
    def _hours(cls, v: list[str]) -> list[str]:
        for entry in v:
            parse_range(entry)
        return v

    @field_validator("pause_until")
    @classmethod
    def _pause(cls, v: str) -> str:
        if v.strip():
            _parse_pause(v.strip())
        return v.strip()

    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def pause_until_ts(self) -> float | None:
        """Epoch seconds until which the dispatcher is paused, or None."""
        if not self.pause_until:
            return None
        return _parse_pause(self.pause_until, self.tz()).timestamp()


def _parse_pause(text: str, tz: ZoneInfo | None = None) -> datetime:
    """A bare date means midnight at the start of that day; naive times use tz."""
    tz = tz or ZoneInfo("UTC")
    try:
        if len(text) == 10:
            d = date.fromisoformat(text)
            return datetime(d.year, d.month, d.day, tzinfo=tz)
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(
            f"pause_until '{text}' must be YYYY-MM-DD or an ISO datetime such as 2026-12-24T08:00"
        ) from exc
    return dt if dt.tzinfo else dt.replace(tzinfo=tz)


class BudgetConfig(_Strict):
    start_after_window_elapsed: float = Field(90, ge=0, le=100)
    start_below_window_used: float = Field(80, ge=0, le=100)
    stop_at_window_used: float = Field(95, ge=0, le=100)
    weekly_pace_margin: float = Field(0.30, ge=0, le=1)
    weekly_ceiling: float = Field(70, ge=0, le=100)
    max_run_minutes: int = Field(120, ge=1)
    max_data_age_minutes: int = Field(30, ge=1)
    probe_minutes: int = Field(10, ge=1)
    # A running agent is stopped once the 5h reset is within interval_seconds
    # plus this margin, so no tick can land after the reset with it running.
    reset_margin_seconds: int = Field(60, ge=0)
    # No START when the 5h window resets in less than this many seconds.
    min_run_seconds: int = Field(300, ge=0)

    @model_validator(mode="after")
    def _order(self) -> BudgetConfig:
        if self.start_below_window_used > self.stop_at_window_used:
            raise ValueError(
                f"start_below_window_used ({self.start_below_window_used}) must not exceed"
                f" stop_at_window_used ({self.stop_at_window_used}), or the agent would be"
                " started and stopped on the same reading"
            )
        return self


DEFAULT_HOST_USAGE_FILE = "/var/lib/spare-change/host-usage/latest.json"


class UsageConfig(_Strict):
    # Quota recorded by the host Claude Code status line; "" disables it.
    host_usage_file: str = DEFAULT_HOST_USAGE_FILE


class AutonomyConfig(_Strict):
    mode: Mode = "triage"
    max_open_draft_prs: int = Field(3, ge=0)
    max_new_prs_per_day: int = Field(2, ge=0)
    # Label the owner path (`task post`) adds to every issue it posts on, and
    # creates once per repo if missing. "" disables it.
    attribution_label: str = "spare-change"

    @field_validator("attribution_label")
    @classmethod
    def _attribution_label(cls, v: str) -> str:
        if v and (v != v.strip() or "," in v or len(v) > 50 or not v.isprintable()):
            raise ValueError(
                "attribution_label must be at most 50 printable characters, with no comma"
                " and no leading or trailing spaces"
            )
        return v


class MethodConfig(_Strict):
    model: str = "sonnet"
    require_repro: bool = True
    one_issue_at_a_time: bool = True


class AgentConfig(_Strict):
    """Which agent harness runs the work. Only claude-code exists. type is the
    mngr agent type; args are the agent command's arguments, with {model}
    replaced by method.model."""

    harness: Literal["claude-code"] = "claude-code"
    type: str = "claude"
    args: list[str] = Field(default_factory=lambda: ["--model", "{model}"])


class RepoConfig(_Strict):
    name: str
    label: str = "agent-ok"
    mode: Mode = "triage"
    max_mode: Mode = "draft-pr"
    priority: int = Field(1, ge=1)
    test_command: str | None = None
    notes: str = ""

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        if not _REPO.match(v):
            raise ValueError(f"repo name '{v}' must be owner/repo")
        return v

    @model_validator(mode="after")
    def _modes(self) -> RepoConfig:
        if MODE_ORDER[self.mode] > MODE_ORDER[self.max_mode]:
            raise ValueError(
                f"repo {self.name}: mode '{self.mode}' exceeds its max_mode '{self.max_mode}'"
            )
        return self

    @property
    def slug(self) -> str:
        """owner__repo, used for directory names."""
        return self.name.replace("/", "__")


class Config(_Strict):
    dispatcher: DispatcherConfig = Field(default_factory=DispatcherConfig)
    schedule: ScheduleConfig = Field(default_factory=ScheduleConfig)
    budget: BudgetConfig = Field(default_factory=BudgetConfig)
    usage: UsageConfig = Field(default_factory=UsageConfig)
    autonomy: AutonomyConfig = Field(default_factory=AutonomyConfig)
    method: MethodConfig = Field(default_factory=MethodConfig)
    agent: AgentConfig = Field(default_factory=AgentConfig)
    repos: list[RepoConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _repos(self) -> Config:
        seen: set[str] = set()
        for repo in self.repos:
            key = repo.name.lower()
            if key in seen:
                raise ValueError(f"repo {repo.name} is listed more than once")
            seen.add(key)
            attribution = self.autonomy.attribution_label
            if attribution and attribution.lower() == repo.label.lower():
                raise ValueError(
                    f"autonomy.attribution_label '{attribution}' is repo {repo.name}'s"
                    " opt-in label; the opt-in label is the owner's"
                )
        # autonomy.mode is a global ceiling, so it may exceed a repo's max_mode:
        # the effective mode min(autonomy.mode, repo.mode) never does, because
        # repo.mode <= repo.max_mode is checked per repo.
        return self

    def repo(self, name: str) -> RepoConfig | None:
        for repo in self.repos:
            if repo.name.lower() == name.lower():
                return repo
        return None

    def effective_mode(self, repo: RepoConfig | str | None) -> str:
        """min(autonomy.mode, repo mode), never above the repo's max_mode.
        Repos not in the config get triage (read-only)."""
        if isinstance(repo, str):
            repo = self.repo(repo)
        if repo is None:
            return "triage"
        return mode_min(self.autonomy.mode, repo.mode)

    def repos_by_priority(self) -> list[RepoConfig]:
        order = {r.name: i for i, r in enumerate(self.repos)}
        return sorted(self.repos, key=lambda r: (r.priority, order[r.name]))


def config_path() -> Path:
    return Path(os.environ.get("SPARE_CHANGE_CONFIG") or DEFAULT_CONFIG_PATH)


def _format_validation(exc: ValidationError) -> str:
    lines = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err["loc"]) or "(top level)"
        msg = err["msg"].removeprefix("Value error, ")
        lines.append(f"  {loc}: {msg}")
    return "\n".join(lines)


def parse_config(data: dict, source: str = "<config>") -> Config:
    try:
        return Config.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(f"invalid config {source}:\n{_format_validation(exc)}") from None


def read_config_bytes(path: Path | str | None = None) -> tuple[Path, bytes]:
    """The config path and its raw bytes. Raises ConfigError when unreadable."""
    p = Path(path) if path else config_path()
    try:
        return p, p.read_bytes()
    except OSError as exc:
        raise ConfigError(f"cannot read config {p}: {exc.strerror or exc}") from None


def config_from_bytes(raw: bytes, path: Path | str, env: dict[str, str] | None = None) -> Config:
    """Parse and validate config bytes read from `path`. Env DRY_RUN
    (true/false) overrides dry_run."""
    env = os.environ if env is None else env
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise ConfigError(f"cannot parse config {path}: {exc}") from None
    cfg = parse_config(data, str(path))
    override = env.get("DRY_RUN")
    if override is not None and override != "":
        if override not in ("true", "false"):
            raise ConfigError(f"DRY_RUN must be true or false, got '{override}'")
        dispatcher = cfg.dispatcher.model_copy(update={"dry_run": override == "true"})
        cfg = cfg.model_copy(update={"dispatcher": dispatcher})
    return cfg


def load_config(path: Path | str | None = None, env: dict[str, str] | None = None) -> Config:
    """Load and validate the config. Env DRY_RUN (true/false) overrides dry_run."""
    p, raw = read_config_bytes(path)
    return config_from_bytes(raw, p, env)
