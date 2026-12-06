"""Host status-line usage file: parsing, merge with mngr usage, and the tick."""

from __future__ import annotations

import io
import json
import os
import subprocess
from pathlib import Path

import pytest

from spare_change import dispatcher, status
from spare_change.config import parse_config
from spare_change.usage import UsageError, merge, parse_host, parse_usage, read_host

NOW = 1_796_400_000.0
H = 3600
WEEK = 7 * 24 * H
ROOT = Path(__file__).resolve().parent.parent


def mngr_text(*, age=0, u5=10.0, open5=600, uw=10.0, elw=50.0, now=NOW):
    return json.dumps(
        {
            "now": now,
            "sources": [
                {
                    "source": "claude",
                    "updated_at": now - age,
                    "is_stale": False,
                    "five_hour": {
                        "used_percentage": u5,
                        "resets_at": now + open5,
                        "window_seconds": 5 * H,
                    },
                    "seven_day": {
                        "used_percentage": uw,
                        "resets_at": now + WEEK * (1 - elw / 100),
                        "window_seconds": WEEK,
                    },
                }
            ],
        }
    )


def host_doc(*, age=0, u5=10.0, open5=600, uw=10.0, elw=50.0, now=NOW):
    """The shape host/statusline-recorder.sh writes (no window_seconds)."""
    return {
        "source": "host-statusline",
        "updated_at": int(now - age),
        "rate_limits": {
            "five_hour": {"used_percentage": u5, "resets_at": int(now + open5)},
            "seven_day": {"used_percentage": uw, "resets_at": int(now + WEEK * (1 - elw / 100))},
        },
    }


@pytest.fixture
def host_file(tmp_path):
    path = tmp_path / "host-usage" / "latest.json"
    path.parent.mkdir()
    return path


def tick(host_path, text, state="STOPPED"):
    cfg = parse_config({"usage": {"host_usage_file": str(host_path)}})
    out = io.StringIO()
    res = dispatcher.tick(cfg, usage_text=text, agent_state=state, now=NOW, out=out)
    return res, out.getvalue()


# --- parsing and merge -----------------------------------------------------------


def test_parse_host_projects_like_mngr():
    r = parse_host(json.dumps(host_doc(open5=1800, u5=12.5)))
    assert r.source == "host"
    assert r.five_hour.window_seconds == 5 * H
    assert r.seven_day.window_seconds == WEEK
    assert r.five_hour.used == 12.5
    until, elapsed = r.five_hour.project(NOW)
    assert until == 1800
    assert elapsed == 90.0


@pytest.mark.parametrize(
    "text",
    [
        "{",
        "[]",
        json.dumps({"source": "other", "updated_at": 1, "rate_limits": {}}),
        json.dumps({**host_doc(), "updated_at": "yesterday"}),
        json.dumps({**host_doc(), "rate_limits": None}),
        json.dumps({**host_doc(), "rate_limits": {"five_hour": {"used_percentage": 1}}}),
    ],
)
def test_parse_host_malformed(text):
    with pytest.raises(UsageError):
        parse_host(text)


def test_read_host_missing_and_disabled(tmp_path):
    assert read_host(tmp_path / "nope.json") == (None, None)
    assert read_host("") == (None, None)


def test_read_host_malformed_reports(host_file):
    host_file.write_text("not json")
    reading, err = read_host(host_file)
    assert reading is None
    assert "bad host usage JSON" in err


def test_merge_picks_newest():
    m = parse_usage(mngr_text(age=600))
    h = parse_host(json.dumps(host_doc(age=60)))
    assert merge(m, h).source == "host"
    assert merge(m, h).now == m.now
    h_old = parse_host(json.dumps(host_doc(age=1200)))
    assert merge(m, h_old).source == "mngr"
    assert merge(None, h).source == "host"
    assert merge(m, None).source == "mngr"
    assert merge(None, None) is None


# --- tick -------------------------------------------------------------------------


def test_tick_host_newer_wins(host_file):
    # mngr is stale and its 5h window reset: alone it would keep the agent off.
    host_file.write_text(json.dumps(host_doc(age=60, open5=600)))
    res, out = tick(host_file, mngr_text(age=3 * H, open5=-600))
    assert res.decision == "START"
    assert "reasons=start_ok" in out
    assert " src=host" in out


def test_tick_mngr_newer_wins(host_file):
    host_file.write_text(json.dumps(host_doc(age=3 * H, open5=-600)))
    res, out = tick(host_file, mngr_text(age=60))
    assert res.decision == "START"
    assert " src=mngr" in out


def test_tick_host_missing_uses_mngr(host_file):
    res, out = tick(host_file, mngr_text(age=3 * H, open5=-600))
    assert res.decision == "KEEP"
    assert "reasons=window_unknown,stale_data" in out
    assert " src=mngr" in out


def test_tick_host_only(host_file):
    host_file.write_text(json.dumps(host_doc(age=60)))
    res, out = tick(host_file, json.dumps({"sources": []}))
    assert res.decision == "START"
    assert " src=host" in out


def test_tick_both_missing_is_nodata(host_file):
    res, out = tick(host_file, json.dumps({"sources": []}))
    assert res.decision == "NODATA"
    assert "reasons=nodata" in out


def test_tick_host_disabled_ignores_file(host_file):
    host_file.write_text(json.dumps(host_doc(age=60)))
    cfg = parse_config({"usage": {"host_usage_file": ""}})
    out = io.StringIO()
    res = dispatcher.tick(
        cfg, usage_text=json.dumps({"sources": []}), agent_state="STOPPED", now=NOW, out=out
    )
    assert res.decision == "NODATA"


def test_tick_host_malformed_ignored_and_logged_once(host_file, events_lines):
    host_file.write_text('{"source": "host-statusline"}')
    for _ in range(3):
        res, out = tick(host_file, mngr_text(age=60))
        assert res.decision == "START"
        assert " src=mngr" in out
    errors = [e for e in events_lines() if e["type"] == "error"]
    assert len(errors) == 1
    assert errors[0]["data"]["where"] == "host_usage"
    # Fixed, then broken again: reported again.
    host_file.write_text(json.dumps(host_doc(age=60)))
    tick(host_file, mngr_text(age=60))
    host_file.write_text("{")
    tick(host_file, mngr_text(age=60))
    assert len([e for e in events_lines() if e["type"] == "error"]) == 2


def test_tick_host_unreadable_ignored(host_file):
    host_file.mkdir()  # a directory where the file should be: read fails
    res, out = tick(host_file, mngr_text(age=60))
    assert res.decision == "START"
    assert " src=mngr" in out


def test_decision_event_records_source(host_file, events_lines):
    host_file.write_text(json.dumps(host_doc(age=60)))
    tick(host_file, json.dumps({"sources": []}))
    ev = [e for e in events_lines() if e["type"] == "dispatcher.decision"][-1]
    assert ev["data"]["metrics"]["src"] == "host"


def test_status_shows_source(host_file):
    host_file.write_text(json.dumps(host_doc(age=60)))
    cfg = parse_config({"usage": {"host_usage_file": str(host_file)}})
    out = io.StringIO()
    status.render(cfg, out, usage_text=mngr_text(age=600), agent_state="STOPPED", now=NOW)
    s = out.getvalue()
    assert "source: host" in s
    assert "src=host" in s


# --- the recorder script ------------------------------------------------------------


def run_recorder(home: Path, payload: dict | None, env=None) -> subprocess.CompletedProcess:
    script = ROOT / "host" / "statusline-recorder.sh"
    full_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home), **(env or {})}
    return subprocess.run(
        ["bash", str(script)],
        input="" if payload is None else json.dumps(payload),
        capture_output=True,
        text=True,
        env=full_env,
        timeout=10,
        check=False,
    )


def _has_jq() -> bool:
    return subprocess.run(["sh", "-c", "command -v jq"], capture_output=True).returncode == 0


@pytest.mark.skipif(not _has_jq(), reason="jq not installed")
def test_recorder_writes_only_rate_limits(tmp_path):
    home = tmp_path / "h"
    home.mkdir()
    payload = {
        "session_id": "secret-session",
        "cwd": "/private/path",
        "cost": {"total_cost_usd": 3.0},
        "model": {"display_name": "Opus"},
        "rate_limits": host_doc()["rate_limits"],
    }
    res = run_recorder(home, payload)
    assert res.returncode == 0
    assert res.stdout.strip() == "Opus"
    latest = home / ".local/state/spare-change/host-usage/latest.json"
    doc = json.loads(latest.read_text())
    assert set(doc) == {"source", "updated_at", "rate_limits"}
    assert doc["rate_limits"] == payload["rate_limits"]
    assert "secret" not in latest.read_text()
    assert parse_host(latest.read_text()).source == "host"


@pytest.mark.skipif(not _has_jq(), reason="jq not installed")
def test_recorder_null_rate_limits_writes_nothing(tmp_path):
    home = tmp_path / "h"
    home.mkdir()
    res = run_recorder(home, {"model": {"display_name": "Opus"}, "rate_limits": None})
    assert res.returncode == 0
    assert res.stdout.strip() == "Opus"
    assert not (home / ".local/state/spare-change/host-usage/latest.json").exists()


# --- the recorder's config warning (dispatcher-status.json) -------------------------

WARN = "⚠ spare-change config invalid"
FUTURE = 4_102_444_800  # 2100-01-01: never older than the 2 h staleness limit


def with_status(tmp_path, content: str | None) -> Path:
    home = tmp_path / "h"
    home.mkdir()
    if content is not None:
        d = home / ".local/state/spare-change/dispatcher"
        d.mkdir(parents=True)
        (d / "dispatcher-status.json").write_text(content)
    return home


def status_doc(ok: bool, updated_at=FUTURE) -> str:
    return json.dumps(
        {
            "config_ok": ok,
            "error_hash": None if ok else "0123456789abcdef",
            "since": None if ok else "2026-12-06T10:00:00Z",
            "updated_at": updated_at,
        }
    )


PAYLOAD = {"model": {"display_name": "Opus"}}


@pytest.mark.skipif(not _has_jq(), reason="jq not installed")
@pytest.mark.parametrize(
    "content,expected",
    [
        (status_doc(False), f"{WARN} Opus"),
        (status_doc(False, updated_at=0), f"{WARN} (stale) Opus"),
        (status_doc(False, updated_at="soon"), f"{WARN} (stale) Opus"),
        (status_doc(True), "Opus"),
        (status_doc(True, updated_at=0), "Opus"),
        (None, "Opus"),
        ('{"config_ok": false, "updated_at": ', "Opus"),
        ("not json", "Opus"),
        ("[false]", "Opus"),
        ('{"config_ok": "false"}', "Opus"),
        ("", "Opus"),
    ],
    ids=[
        "invalid",
        "invalid-stale",
        "invalid-bad-time",
        "valid",
        "valid-old",
        "missing",
        "truncated",
        "not-json",
        "array",
        "string-flag",
        "empty",
    ],
)
def test_recorder_config_warning(tmp_path, content, expected):
    home = with_status(tmp_path, content)
    res = run_recorder(home, PAYLOAD)
    assert res.returncode == 0
    assert res.stdout == expected + "\n"
    assert res.stderr == ""


@pytest.mark.skipif(not _has_jq(), reason="jq not installed")
def test_recorder_config_warning_prefixes_the_next_status_line(tmp_path):
    home = with_status(tmp_path, status_doc(False))
    res = run_recorder(home, PAYLOAD, env={"SPARE_CHANGE_STATUSLINE_NEXT": "echo mine; exit 3"})
    assert res.returncode == 3
    assert res.stdout == f"{WARN} mine\n"
