"""Locations of state on the agent-home volume."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path


def home() -> Path:
    return Path(os.environ.get("HOME") or Path.home())


def state_dir() -> Path:
    """~/.spare-change, or SPARE_CHANGE_HOME when set (tests)."""
    override = os.environ.get("SPARE_CHANGE_HOME")
    return Path(override) if override else home() / ".spare-change"


def workspace_dir() -> Path:
    return home() / "workspace"


def events_file() -> Path:
    return state_dir() / "events.jsonl"


def triage_dir() -> Path:
    return state_dir() / "triage"


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (OSError, ValueError):
        return default


def write_json(path: Path, data, mode: int | None = None) -> None:
    """Atomic write: temp file in the same directory, then rename. The file
    is mode 0600 (mkstemp) unless `mode` is given."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        if mode is not None:
            os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
