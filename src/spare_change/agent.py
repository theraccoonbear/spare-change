"""Agent lifecycle helpers: create, seed and attach. Tokens are passed to mngr
by variable name only (--pass-env), never by value."""

from __future__ import annotations

import os
import subprocess
import sys

from spare_change import events, paths
from spare_change.config import Config, config_path
from spare_change.guard import REAL
from spare_change.mngr import Mngr

GUARD_BIN = "/opt/spare-change/bin"
AGENT_PATH = f"{GUARD_BIN}:/usr/local/bin:/usr/bin:/bin"
SEED_MESSAGE = "Reply with the single word ok. Do not use any tools."


def initial_message(cfg: Config) -> str:
    return (
        "Follow the spare-change-triage skill. Run `spare-change task next`, triage that"
        " issue, write the report, run `spare-change task done`, and repeat until"
        " `spare-change task next` prints nothing. Write to GitHub only what the skill"
        " allows for the task's effective `mode`; in triage mode, nothing."
        f" The global ceiling is {cfg.autonomy.mode}."
    )


def ensure_workspace() -> str:
    ws = paths.workspace_dir()
    (ws / "repos").mkdir(parents=True, exist_ok=True)
    if not (ws / ".git").exists():
        git = REAL["git"]
        for argv in (
            [git, "init", "-q"],
            [
                git,
                "-c",
                "user.name=spare-change",
                "-c",
                "user.email=spare-change@localhost",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "Initial workspace",
            ],
        ):
            subprocess.run(argv, cwd=ws, check=True, stdin=subprocess.DEVNULL, timeout=60)
    return str(ws)


def create_args(cfg: Config, env: dict[str, str]) -> list[str]:
    args = [cfg.dispatcher.agent_name, "--type", "claude", "--transfer", "none"]
    args += ["--no-ensure-clean", "--no-connect", "--yes"]
    for var in ("CLAUDE_CODE_OAUTH_TOKEN", "GH_TOKEN", "SPARE_CHANGE_CONFIG"):
        if env.get(var):
            args += ["--pass-env", var]
    args += ["--env", f"PATH={AGENT_PATH}"]
    args += ["--message", initial_message(cfg)]
    # Arguments after -- go to the claude command (mngr create --help).
    args += ["--", "--model", cfg.method.model]
    return args


def create(cfg: Config, mngr: Mngr | None = None) -> int:
    if not os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        print("CLAUDE_CODE_OAUTH_TOKEN is unset; set it in .env first", file=sys.stderr)
        return 2
    if not os.environ.get("GH_TOKEN"):
        print("warning: GH_TOKEN is unset; the agent cannot read GitHub issues", file=sys.stderr)
    os.environ.setdefault("SPARE_CHANGE_CONFIG", str(config_path()))
    mngr = mngr or Mngr()
    ws = ensure_workspace()
    proc = mngr.create(create_args(cfg, dict(os.environ)), cwd=ws)
    sys.stdout.write(events.redact(proc.stdout or ""))
    sys.stderr.write(events.redact(proc.stderr or ""))
    if proc.returncode == 0:
        events.emit("agent.created", {"agent": cfg.dispatcher.agent_name}, source="cli")
    else:
        events.emit(
            "error", {"where": "agent.create", "message": f"exit {proc.returncode}"}, source="cli"
        )
    return proc.returncode


def seed(cfg: Config, mngr: Mngr | None = None) -> int:
    proc = (mngr or Mngr()).message(cfg.dispatcher.agent_name, SEED_MESSAGE)
    sys.stdout.write(events.redact(proc.stdout or ""))
    sys.stderr.write(events.redact(proc.stderr or ""))
    return proc.returncode


def attach(cfg: Config) -> int:
    os.execvp("mngr", ["mngr", "connect", cfg.dispatcher.agent_name])
    return 0  # not reached
