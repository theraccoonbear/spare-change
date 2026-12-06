"""Port of tests/test-dispatch.sh (104 cases) to pytest.

Each case runs `spare-change dispatch --once` in-process with a fixture as the
usage snapshot and a fixed agent state, under dry run unless stated. The stub
mngr from conftest fails loudly if it is ever invoked.
"""

from __future__ import annotations

import io
import stat
from pathlib import Path

import pytest

from conftest import LEGACY_BUDGET
from spare_change.dispatcher import RESUME_MESSAGE

FX = Path(__file__).resolve().parent / "fixtures"

DECISIONS = [
    ("start", "START"),
    ("stop-window-reset", "STOP"),
    ("stop-weekly-ahead", "STOP"),
    ("keep", "KEEP"),
    ("boundary-el5-eq-min", "STOP"),
    ("boundary-el5-above-min", "START"),
    ("boundary-u5-eq-max", "KEEP"),
    ("boundary-u5-below-max", "START"),
    ("boundary-open-zero", "STOP"),
    ("boundary-uw-eq-elw", "KEEP"),
    ("boundary-uw-below-elw", "START"),
    ("boundary-uw-above-elw", "STOP"),
]
STATES = ["STOPPED", "RUNNING", "WAITING", "MISSING", "DONE", "REPLACED", "UNKNOWN"]


def expected_action(state: str, decision: str) -> str:
    if state == "STOPPED" and decision == "START":
        return "start"
    if state in ("RUNNING", "WAITING") and decision == "STOP":
        return "stop"
    return "none"


@pytest.fixture
def once(run_cli, monkeypatch, mngr_record, fixed_clock):
    # The CLI is an entry point: it reads spare_change.clock.now, fixed here.
    # A snapshot with a numeric "now" is evaluated at that time instead.
    def _once(fixture: str, state: str, dry_run: str = "true"):
        monkeypatch.setenv("DRY_RUN", dry_run)
        rc, out, err = run_cli(
            "dispatch",
            "--once",
            "--usage-file",
            str(FX / f"{fixture}.json"),
            "--agent-state",
            state,
        )
        assert not mngr_record.exists(), mngr_record.read_text()
        return rc, out + err

    return _once


def assert_line(rc: int, out: str, decision: str, action: str) -> None:
    assert rc == 0, out
    assert len(out.splitlines()) == 1, out
    assert f" decision={decision} " in out
    assert f" action={action} " in out
    assert " dry_run=true " in out


@pytest.mark.usefixtures("legacy_config")
@pytest.mark.parametrize("fixture,decision", DECISIONS)
@pytest.mark.parametrize("state", STATES)
def test_decision_matrix(once, fixture, decision, state):
    rc, out = once(fixture, state)
    assert_line(rc, out, decision, expected_action(state, decision))


@pytest.mark.parametrize(
    "budget,fixture,decision",
    [
        ({"start_after_window_elapsed": 96}, "start", "STOP"),
        ({"start_below_window_used": 50}, "start", "KEEP"),
        ({"weekly_pace_margin": 0}, "boundary-uw-eq-elw", "KEEP"),
    ],
    ids=["min-elapsed-96", "max-used-50", "margin-0"],
)
def test_threshold_overrides(make_config, once, budget, fixture, decision):
    make_config(budget={**LEGACY_BUDGET, **budget})
    rc, out = once(fixture, "STOPPED")
    assert_line(rc, out, decision, "none")


@pytest.mark.usefixtures("legacy_config")
@pytest.mark.parametrize("fixture", ["empty-sources", "missing-claude"])
@pytest.mark.parametrize("state", ["STOPPED", "RUNNING", "WAITING", "MISSING"])
def test_nodata(once, fixture, state):
    rc, out = once(fixture, state)
    assert rc == 0
    assert len(out.splitlines()) == 1
    assert " decision=NODATA " in out
    assert " action=none " in out
    assert " dry_run=true " in out


@pytest.mark.usefixtures("legacy_config")
def test_nodata_is_not_error(once):
    _, out = once("empty-sources", "STOPPED")
    assert "ERROR" not in out


def assert_error(rc: int, out: str) -> None:
    assert rc != 0, out
    assert len(out.splitlines()) == 1, out
    assert " decision=ERROR reason=" in out


@pytest.mark.usefixtures("legacy_config")
def test_error_malformed_json(once):
    assert_error(*once("malformed", "RUNNING"))


@pytest.mark.usefixtures("legacy_config")
def test_error_no_such_file(once):
    assert_error(*once("does-not-exist", "RUNNING"))


def test_error_bad_numeric(make_config, once):
    make_config(budget={"start_after_window_elapsed": "abc"})
    assert_error(*once("start", "RUNNING"))


@pytest.mark.usefixtures("legacy_config")
def test_error_bad_dry_run(once):
    assert_error(*once("start", "RUNNING", dry_run="maybe"))


@pytest.mark.usefixtures("legacy_config")
def test_stdin(run_cli, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "true")
    monkeypatch.setattr("sys.stdin", io.StringIO((FX / "start.json").read_text()))
    rc, out, _ = run_cli("dispatch", "--once", "--usage-file", "-", "--agent-state", "STOPPED")
    assert rc == 0
    assert " decision=START " in out
    assert " action=start " in out


def _stub(path: Path, body: str) -> None:
    path.write_text("#!/usr/bin/env bash\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


@pytest.mark.usefixtures("legacy_config")
def test_mngr_usage_stderr_warning_ignored(run_cli, monkeypatch, tmp_path, fixed_clock):
    stub = tmp_path / "bin" / "mngr-warn"
    _stub(
        stub,
        'echo "warning: no usage data" >&2\necho \'{"now":"x","since_seconds":0,"sources":[]}\'\n',
    )
    monkeypatch.setenv("SPARE_CHANGE_MNGR", str(stub))
    monkeypatch.setenv("DRY_RUN", "true")
    rc, out, _ = run_cli("dispatch", "--once", "--agent-state", "STOPPED")
    assert rc == 0
    assert " decision=NODATA " in out


def test_live_start_is_one_mngr_start_call(make_config, run_cli, monkeypatch, tmp_path):
    make_config(dispatcher={"agent_name": "a1", "dry_run": False}, budget=dict(LEGACY_BUDGET))
    calls = tmp_path / "mngr-live"
    stub = tmp_path / "bin" / "mngr-live"
    _stub(stub, f'printf "%s\\n" "$@" >> "{calls}"\necho --- >> "{calls}"\n')
    monkeypatch.setenv("SPARE_CHANGE_MNGR", str(stub))
    monkeypatch.setenv("DRY_RUN", "false")
    rc, out, _ = run_cli(
        "dispatch", "--once", "--usage-file", str(FX / "start.json"), "--agent-state", "STOPPED"
    )
    assert rc == 0
    assert " action=start " in out
    assert calls.read_text().splitlines() == [
        "start",
        "a1",
        "--resume-message",
        RESUME_MESSAGE,
        "---",
    ]


@pytest.mark.usefixtures("legacy_config")
def test_mngr_never_invoked(run_cli, monkeypatch, mngr_record):
    monkeypatch.setenv("DRY_RUN", "true")
    for fixture, _ in DECISIONS:
        for state in STATES:
            run_cli("dispatch", "--once", "--usage-file", str(FX / f"{fixture}.json"),
                    "--agent-state", state)  # fmt: skip
    assert not mngr_record.exists()
