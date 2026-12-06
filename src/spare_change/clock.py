"""The wall clock, read in one place.

Code that needs the current time takes it as a parameter (`now`, epoch
seconds) or a `clock` callable. Only entry points (the CLI, the dispatcher
loop, the broker server, the guard) call now() to supply it. The test suite
makes the real clock raise (tests/conftest.py), so a stray clock read shows up
as a failing test rather than as a test that depends on the time of day.
"""

from __future__ import annotations

import time
from collections.abc import Callable

Clock = Callable[[], float]


def now() -> float:
    """Current epoch seconds from the real clock."""
    return time.time()


def iso(ts: float) -> str:
    """Epoch seconds as an ISO-8601 UTC timestamp (second precision)."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(ts)))


def day(ts: float) -> str:
    """Epoch seconds as a UTC date, YYYY-MM-DD."""
    return time.strftime("%Y-%m-%d", time.gmtime(float(ts)))
