"""Parse `mngr usage --format json` into a Reading for the claude source."""

from __future__ import annotations

import json
from dataclasses import dataclass

FIVE_HOUR_SECONDS = 5 * 3600
SEVEN_DAY_SECONDS = 7 * 24 * 3600


class UsageError(Exception):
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
