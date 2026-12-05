"""Usage readings for the claude quota, from two sources.

mngr: `mngr usage --format json`, refreshed while a mngr-managed agent runs.
host: latest.json written by host/statusline-recorder.sh from the owner's own
interactive Claude Code status line on the host:
    {"source": "host-statusline", "updated_at": <epoch>, "rate_limits": {
        "five_hour": {"used_percentage": .., "resets_at": <epoch>},
        "seven_day": {"used_percentage": .., "resets_at": <epoch>}}}

Both become the same Reading. merge() picks the one with the newest
updated_at. Elapsed and remaining time always follow from resets_at and the
clock (Window.project), so a reading's own derived fields are not needed.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from pathlib import Path

from spare_change.errors import HarnessError

FIVE_HOUR_SECONDS = 5 * 3600
SEVEN_DAY_SECONDS = 7 * 24 * 3600


class UsageError(HarnessError):
    """The usage JSON is malformed."""


def _num(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


@dataclass(frozen=True)
class Window:
    """One rate-limit window as reported. Defaults follow the original jq recipe:
    missing seconds_until_reset and elapsed_percentage count as 0, a missing
    used_percentage counts as 100 (the safe side)."""

    used: float
    seconds_until_reset: float
    elapsed_percentage: float
    resets_at: float | None
    window_seconds: float
    overage: bool

    @classmethod
    def parse(cls, raw, default_length: int) -> Window:
        raw = raw if isinstance(raw, dict) else {}
        used = _num(raw.get("used_percentage"))
        until = _num(raw.get("seconds_until_reset"))
        elapsed = _num(raw.get("elapsed_percentage"))
        length = _num(raw.get("window_seconds"))
        return cls(
            used=100.0 if used is None else used,
            seconds_until_reset=until or 0.0,
            elapsed_percentage=elapsed or 0.0,
            resets_at=_num(raw.get("resets_at")),
            window_seconds=length if length and length > 0 else float(default_length),
            overage=raw.get("is_using_overage") is True,
        )

    def project(self, now: float | None) -> tuple[float, float]:
        """(seconds_until_reset, elapsed_percentage) at time `now`.

        Time fields never go stale: they follow from resets_at and the window
        length. Without resets_at (or without a clock) the reported values are
        used as they are.
        """
        if self.resets_at is None or now is None:
            return self.seconds_until_reset, self.elapsed_percentage
        until = self.resets_at - now
        elapsed = 100.0 * (self.window_seconds - until) / self.window_seconds
        return until, min(100.0, max(0.0, elapsed))


@dataclass(frozen=True)
class Reading:
    now: float | None
    updated_at: float | None
    is_stale: bool
    five_hour: Window
    seven_day: Window
    source: str = "mngr"

    @property
    def overage(self) -> bool:
        return self.five_hour.overage or self.seven_day.overage


def parse_usage(text: str) -> Reading | None:
    """Return the claude Reading, or None when there is no claude source.

    Raises UsageError for malformed JSON or a missing "sources" array.
    """
    try:
        doc = json.loads(text)
    except ValueError as exc:
        raise UsageError(f"bad usage JSON: {exc}") from None
    if not isinstance(doc, dict) or not isinstance(doc.get("sources"), list):
        raise UsageError("bad usage JSON: no sources array")
    for src in doc["sources"]:
        if isinstance(src, dict) and src.get("source") == "claude":
            return Reading(
                now=_num(doc.get("now")),
                updated_at=_num(src.get("updated_at")),
                is_stale=src.get("is_stale") is True,
                five_hour=Window.parse(src.get("five_hour"), FIVE_HOUR_SECONDS),
                seven_day=Window.parse(src.get("seven_day"), SEVEN_DAY_SECONDS),
            )
    return None


HOST_SOURCE = "host-statusline"


def parse_host(text: str) -> Reading:
    """Parse the host recorder's latest.json. Raises UsageError if malformed."""
    try:
        doc = json.loads(text)
    except ValueError as exc:
        raise UsageError(f"bad host usage JSON: {exc}") from None
    if not isinstance(doc, dict) or doc.get("source") != HOST_SOURCE:
        raise UsageError(f"bad host usage JSON: source is not {HOST_SOURCE}")
    updated = _num(doc.get("updated_at"))
    if updated is None:
        raise UsageError("bad host usage JSON: no numeric updated_at")
    limits = doc.get("rate_limits")
    if not isinstance(limits, dict):
        raise UsageError("bad host usage JSON: rate_limits is not an object")
    for key in ("five_hour", "seven_day"):
        win = limits.get(key)
        if not isinstance(win, dict) or _num(win.get("resets_at")) is None:
            raise UsageError(f"bad host usage JSON: {key}.resets_at missing")
    return Reading(
        now=None,
        updated_at=updated,
        is_stale=False,
        five_hour=Window.parse(limits["five_hour"], FIVE_HOUR_SECONDS),
        seven_day=Window.parse(limits["seven_day"], SEVEN_DAY_SECONDS),
        source="host",
    )


def read_host(path: str | Path | None) -> tuple[Reading | None, str | None]:
    """(reading, error) for the host file. A missing file or an empty path is
    (None, None): the source is simply absent. An unreadable or malformed file
    is (None, message)."""
    if not path:
        return None, None
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, None
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"cannot read host usage file {p}: {getattr(exc, 'strerror', None) or exc}"
    try:
        return parse_host(text), None
    except UsageError as exc:
        return None, f"{p}: {exc}"


def merge(mngr: Reading | None, host: Reading | None) -> Reading | None:
    """The reading with the newest updated_at; mngr wins ties. The winner
    keeps mngr's `now` when mngr reported one."""
    if host is None:
        return mngr
    if mngr is None:
        return host
    if (host.updated_at or 0) > (mngr.updated_at or 0):
        return replace(host, now=mngr.now)
    return mngr
