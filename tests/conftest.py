"""Shared fixtures. Every test gets its own state dir and HOME, and a stub mngr
that fails loudly (and records the call) if anything invokes it."""

from __future__ import annotations

import datetime as _datetime
import importlib
import json
import os
import pkgutil
import stat
import time as _time
from pathlib import Path

import pytest

import spare_change
from spare_change import cli

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures"

# Budget that leaves only the original handoff math in effect, for the ported
# bash cases: the extra STOP rules cannot fire on those fixtures.
LEGACY_BUDGET = {"stop_at_window_used": 100, "weekly_ceiling": 100}


def toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, str):
        return json.dumps(v)
    if isinstance(v, list):
        return "[" + ", ".join(toml_value(x) for x in v) + "]"
    return repr(v)


def render_toml(cfg: dict) -> str:
    lines = []
    for section, body in cfg.items():
        if section == "repos":
            continue
        lines.append(f"[{section}]")
        for k, v in body.items():
            lines.append(f"{k} = {toml_value(v)}")
        lines.append("")
    for repo in cfg.get("repos", []):
        lines.append("[[repos]]")
        for k, v in repo.items():
            lines.append(f"{k} = {toml_value(v)}")
        lines.append("")
    return "\n".join(lines)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SPARE_CHANGE_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("DRY_RUN", raising=False)
    for var in (
        "CLAUDE_CODE_OAUTH_TOKEN",
        "GH_TOKEN",
        "ANTHROPIC_API_KEY",
        "SPARE_CHANGE_HOLD_WRITES",
        "SPARE_CHANGE_ONE_ISSUE",
    ):
        monkeypatch.delenv(var, raising=False)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    record = tmp_path / "mngr-called"
    stub = bindir / "mngr"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f'echo "mngr $*" >> "{record}"\n'
        'echo "FATAL: real mngr invoked by test: mngr $*" >&2\n'
        "exit 99\n"
    )
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("SPARE_CHANGE_MNGR", str(stub))
    return tmp_path


@pytest.fixture
def mngr_record(isolated) -> Path:
    return isolated / "mngr-called"


@pytest.fixture
def make_config(tmp_path, monkeypatch):
    """Write a config file and point SPARE_CHANGE_CONFIG at it."""

    def _make(**sections) -> Path:
        cfg: dict = {"dispatcher": {"agent_name": "spare-change", "dry_run": True}}
        for name, body in sections.items():
            if name == "repos":
                cfg["repos"] = body
            else:
                cfg.setdefault(name, {}).update(body)
        path = tmp_path / "config.toml"
        path.write_text(render_toml(cfg))
        monkeypatch.setenv("SPARE_CHANGE_CONFIG", str(path))
        return path

    return _make


@pytest.fixture
def legacy_config(make_config):
    return make_config(budget=dict(LEGACY_BUDGET))


@pytest.fixture
def run_cli(capsys):
    def _run(*argv: str) -> tuple[int, str, str]:
        rc = cli.main(list(argv))
        cap = capsys.readouterr()
        return rc, cap.out, cap.err

    return _run


@pytest.fixture
def events_lines(isolated):
    def _read() -> list[dict]:
        path = Path(os.environ["SPARE_CHANGE_HOME"]) / "events.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    return _read


# --- no wall clock in tests ----------------------------------------------------------
#
# Code under test gets the time as a parameter (now=, clock=, ts=). To catch a
# read of the real clock, every spare_change module's reference to the time
# module, datetime.datetime and datetime.date is replaced for each test by a
# stand-in whose clock reads raise. Formatting a given time still works.
# Tests of the real clock itself opt out with @pytest.mark.real_clock.


class WallClockRead(AssertionError):
    pass


def _refuse(what: str):
    raise WallClockRead(f"{what} read the wall clock during a test; pass the time in")


class _NoClockTime:
    """The time module without its clock: time(), time_ns(), and gmtime,
    localtime, strftime and ctime without an explicit time raise."""

    def __getattr__(self, name):
        return getattr(_time, name)

    def time(self):
        _refuse("time.time()")

    def time_ns(self):
        _refuse("time.time_ns()")

    def gmtime(self, secs=None):
        return _time.gmtime(secs) if secs is not None else _refuse("time.gmtime()")

    def localtime(self, secs=None):
        return _time.localtime(secs) if secs is not None else _refuse("time.localtime()")

    def strftime(self, fmt, t=None):
        return _time.strftime(fmt, t) if t is not None else _refuse("time.strftime()")

    def ctime(self, secs=None):
        return _time.ctime(secs) if secs is not None else _refuse("time.ctime()")


class _NoClockDatetime(_datetime.datetime):
    @classmethod
    def now(cls, tz=None):
        _refuse("datetime.now()")

    @classmethod
    def utcnow(cls):
        _refuse("datetime.utcnow()")

    @classmethod
    def today(cls):
        _refuse("datetime.today()")


class _NoClockDate(_datetime.date):
    @classmethod
    def today(cls):
        _refuse("date.today()")


class _NoClockDatetimeModule:
    def __getattr__(self, name):
        return getattr(_datetime, name)

    datetime = _NoClockDatetime
    date = _NoClockDate


_MODULES: list = []


def _spare_change_modules() -> list:
    """Every spare_change module except __main__ (importing it runs the CLI)."""
    if not _MODULES:
        for info in pkgutil.walk_packages(spare_change.__path__, "spare_change."):
            if info.name != "spare_change.__main__":
                _MODULES.append(importlib.import_module(info.name))
    return _MODULES


_STAND_INS = {
    id(_time): _NoClockTime(),
    id(_datetime): _NoClockDatetimeModule(),
    id(_datetime.datetime): _NoClockDatetime,
    id(_datetime.date): _NoClockDate,
}


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "real_clock: let spare_change read the real wall clock in this test"
    )


@pytest.fixture(autouse=True)
def no_wall_clock(request, monkeypatch):
    if request.node.get_closest_marker("real_clock"):
        return
    for module in _spare_change_modules():
        for name, value in list(vars(module).items()):
            stand_in = _STAND_INS.get(id(value))
            if stand_in is not None:
                monkeypatch.setattr(module, name, stand_in)


@pytest.fixture
def fixed_clock(monkeypatch):
    """Injects a settable time into spare_change.clock.now (the entry points'
    clock). Set fixed_clock.t; default 2026-12-05T12:00:00Z."""

    class FixedClock:
        t = _datetime.datetime(2026, 12, 5, 12, tzinfo=_datetime.UTC).timestamp()

        def __call__(self) -> float:
            return self.t

    clk = FixedClock()
    monkeypatch.setattr(spare_change.clock, "now", clk)
    return clk
