"""Quota sources: where the dispatcher gets a normalized quota reading.

A QuotaSource returns a usage.Reading (five_hour and seven_day windows with
used percentage, resets_at and overage; updated_at; is_stale; source name) or
None when it has nothing yet. read() raises HarnessError for a failure the
dispatcher must report (the tick becomes an error tick).

    ClaudeMngrQuota        `mngr usage`, the claude quota reported by mngr
    HostStatuslineQuota    the host status-line recorder's latest.json
    NullQuota              a harness with no readable quota

merge_readings() combines several sources: the newest updated_at wins, the
earliest source wins ties. When every source is a NullQuota the dispatcher
runs schedule-only (see decide.decide_schedule_only and README, "Schedule-only
mode").
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Protocol, runtime_checkable

from spare_change import events, paths
from spare_change.mngr import Mngr
from spare_change.usage import Reading, merge, parse_usage, read_host


@runtime_checkable
class QuotaSource(Protocol):
    name: str
    #: False for a source that can never report a reading (NullQuota).
    provides_quota: bool

    def read(self) -> Reading | None: ...


class ClaudeMngrQuota:
    """The claude reading from `mngr usage --format json`. usage_text, when
    given, is used instead of calling mngr (tests, replays)."""

    name = "mngr"
    provides_quota = True

    def __init__(self, mngr: Mngr, stale_after_seconds: int | None, usage_text: str | None = None):
        self.mngr = mngr
        self.stale_after_seconds = stale_after_seconds
        self.usage_text = usage_text

    def read(self) -> Reading | None:
        text = (
            self.usage_text
            if self.usage_text is not None
            else self.mngr.usage(self.stale_after_seconds)
        )
        return parse_usage(text)


class HostStatuslineQuota:
    """The host status-line reading, or None. An unreadable or malformed file
    is ignored and reported once as an error event (again only after the file
    changes, or after it was fine in between). It never raises."""

    name = "host"
    provides_quota = True

    def __init__(self, path: str | Path | None, now: float | None = None):
        self.path = path
        self.now = now  # the time stamped on an error event (None: the clock)

    def read(self) -> Reading | None:
        path = self.path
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
            events.emit(
                "error", {"where": "host_usage", "message": msg}, source="dispatcher", ts=self.now
            )
        return None


class NullQuota:
    """A harness whose quota cannot be read. Always None."""

    name = "none"
    provides_quota = False

    def read(self) -> Reading | None:
        return None


def merge_readings(readings: Sequence[Reading | None]) -> Reading | None:
    """Fold usage.merge over the readings, in order (so [mngr, host] is
    exactly merge(mngr, host))."""
    out: Reading | None = None
    for reading in readings:
        out = merge(out, reading)
    return out


def schedule_only(sources: Sequence[QuotaSource]) -> bool:
    """True when no source can ever report a reading."""
    return not any(s.provides_quota for s in sources)


def default_sources(
    cfg, mngr: Mngr, usage_text: str | None = None, now: float | None = None
) -> list[QuotaSource]:
    """The sources of the configured harness (claude-code: mngr, then host).
    `now` is the dispatcher tick's time, for events the sources emit."""
    return [
        ClaudeMngrQuota(mngr, cfg.budget.max_data_age_minutes * 60, usage_text),
        HostStatuslineQuota(cfg.usage.host_usage_file, now),
    ]
