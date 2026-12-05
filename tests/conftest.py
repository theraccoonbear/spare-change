"""Shared fixtures. Every test gets its own state dir and HOME, and a stub mngr
that fails loudly (and records the call) if anything invokes it."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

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
