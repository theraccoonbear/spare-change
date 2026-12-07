"""Append-only JSONL event log at ~/.spare-change/events.jsonl.

One object per line: {"ts": ISO-8601 UTC, "type": str, "source": str, "data": {...}}.
Meant for future host toasts and a dashboard. Secrets are redacted before
writing. Rotation is size based: when the file exceeds MAX_BYTES it becomes
events.jsonl.1 (older copies shift up to KEEP files).
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from spare_change import clock, paths

MAX_BYTES = 5 * 1024 * 1024
KEEP = 3

KNOWN_TYPES = (
    "dispatcher.decision",
    "dispatcher.started",
    "dispatcher.stopped",
    "config.reloaded",
    "agent.created",
    "agent.started",
    "agent.stopped",
    "task.picked",
    "task.done",
    "task.posted",
    "task.retriage",
    "review.approved",
    "review.rejected",
    "review.imported",
    "issue.commented",
    "issue.labeled",
    "issue.closed",
    "guard.denied",
    "broker.started",
    "broker.allowed",
    "broker.denied",
    "broker.registered",
    "broker.revoked",
    "token.expiring",
    "error",
)

_TYPE = re.compile(r"^[a-z][a-z0-9_-]*(\.[a-z][a-z0-9_-]*)*$")

# Token shapes that must never reach a log: Claude OAuth tokens and API keys,
# GitHub classic and fine-grained tokens, and credentials embedded in URLs.
_SECRET_PATTERNS = (
    re.compile(r"sk-ant-[A-Za-z0-9_-]+"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]+"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]+"),
    re.compile(r"\bsccap_[A-Za-z0-9_-]+"),
    re.compile(r"(?<=://)[^/\s:@]+:[^/\s@]+(?=@)"),
)


def redact(text: str) -> str:
    """Replace anything that looks like a token with [REDACTED]."""
    for pat in _SECRET_PATTERNS:
        text = pat.sub("[REDACTED]", text)
    for var in (
        "CLAUDE_CODE_OAUTH_TOKEN",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "ANTHROPIC_API_KEY",
        "SPARE_CHANGE_CAPABILITY",
    ):
        value = os.environ.get(var, "")
        if len(value) >= 8:
            text = text.replace(value, "[REDACTED]")
    return text


def now_iso(ts: float | None = None) -> str:
    """ISO-8601 UTC time of `ts` (epoch seconds), or of the real clock."""
    return clock.iso(clock.now() if ts is None else ts)


def valid_type(event_type: str) -> bool:
    return bool(_TYPE.match(event_type))


def _rotate(path: Path) -> None:
    for i in range(KEEP - 1, 0, -1):
        older = path.with_name(f"{path.name}.{i}")
        if older.exists():
            os.replace(older, path.with_name(f"{path.name}.{i + 1}"))
    os.replace(path, path.with_name(f"{path.name}.1"))


def emit(
    event_type: str, data: dict | None = None, source: str = "cli", ts: float | None = None
) -> dict:
    """Append one event stamped `ts` (epoch seconds; the real clock when
    None). Never raises on I/O problems; returns the event."""
    if not valid_type(event_type):
        raise ValueError(f"invalid event type '{event_type}'")
    event = {"ts": now_iso(ts), "type": event_type, "source": source, "data": data or {}}
    line = redact(json.dumps(event, sort_keys=True, default=str))
    path = paths.events_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if path.stat().st_size >= MAX_BYTES:
                _rotate(path)
        except FileNotFoundError:
            pass
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass
    return json.loads(line)


def tail(n: int = 20, path: Path | None = None) -> list[dict]:
    path = path or paths.events_file()
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines[-n:]:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out
