"""Agent lifecycle helpers: create, seed and attach.

The Claude token is passed to mngr by variable name only (--pass-env), never
by value; mngr stores it in the agent's env file, which is made mode 0600.
The agent gets no GitHub token: its gh wrapper talks to the broker with the
capability registered for it (SPARE_CHANGE_CAPABILITY, also by name). The
capability is created by the owner in the broker container
(scripts/agent-create.sh); create checks with the broker that its policy
(name, hold, one-issue target) matches the requested agent.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from spare_change import client, events, paths, protocol, tasks, tokens
from spare_change.config import Config, config_path
from spare_change.guard import HOLD_ENV, REAL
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


def one_issue_message(cfg: Config, ref: str, hold: bool) -> str:
    text = (
        f"Follow the spare-change-triage skill for exactly one issue: {ref}."
        " Run `spare-change task next`; it returns only that issue. Triage it, write the"
        " report, and run `spare-change task done`."
    )
    if hold:
        text += (
            " GitHub writes are held for the owner's review: write the comment draft to"
            " `comment_path` (the task JSON has draft_comment=true), but do not post it, add"
            " labels, close or edit anything on GitHub. Record the suggested labels with"
            " `task done --suggested-labels a,b`. Never run `spare-change task post`; that is"
            " the owner's step."
        )
    else:
        text += (
            " Write to GitHub only what the skill allows for the task's effective `mode`."
            f" The global ceiling is {cfg.autonomy.mode}."
        )
    text += (
        " After `task done` succeeds, stop working: reply that you are finished and wait."
        " Do not pick other issues or start other work."
    )
    return text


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


def create_args(
    cfg: Config,
    env: dict[str, str],
    name: str | None = None,
    one_issue: str | None = None,
    hold: bool = False,
    model: str | None = None,
) -> list[str]:
    """mngr create arguments. Secrets go by name (--pass-env); the hold and
    one-issue settings are not secret and go by value (--env)."""
    args = [name or cfg.dispatcher.agent_name, "--type", "claude", "--transfer", "none"]
    args += ["--no-ensure-clean", "--no-connect", "--yes"]
    for var in (tokens.CLAUDE_TOKEN, "SPARE_CHANGE_CONFIG", protocol.CAP_ENV):
        if env.get(var):
            args += ["--pass-env", var]
    args += ["--env", f"PATH={AGENT_PATH}"]
    if hold:
        args += ["--env", f"{HOLD_ENV}=1"]
    if one_issue:
        args += ["--env", f"{tasks.ONE_ISSUE_ENV}={one_issue}"]
        args += ["--message", one_issue_message(cfg, one_issue, hold)]
    else:
        args += ["--message", initial_message(cfg)]
    # Arguments after -- go to the claude command (mngr create --help).
    args += ["--", "--model", model or cfg.method.model]
    return args


def create(
    cfg: Config,
    mngr: Mngr | None = None,
    name: str | None = None,
    one_issue: str | None = None,
    hold: bool = False,
    model: str | None = None,
) -> int:
    if one_issue:
        try:
            repo_name, number = tasks.parse_issue_ref(one_issue)
        except tasks.TaskError as exc:
            print(f"spare-change agent create: {exc}", file=sys.stderr)
            return 2
        repo = cfg.repo(repo_name)
        if repo is None:
            print(f"spare-change agent create: {repo_name} is not in the config", file=sys.stderr)
            return 2
        one_issue = f"{repo.name}#{number}"
    claude = tokens.read_secret(tokens.CLAUDE_TOKEN)
    if not claude:
        print(
            "CLAUDE_CODE_OAUTH_TOKEN is unset (no secret file and no env var); see README, Setup",
            file=sys.stderr,
        )
        return 2
    try:
        ident = verify_capability(cfg, name, one_issue, hold)
    except client.ClientError as exc:
        print(f"spare-change agent create: {exc}", file=sys.stderr)
        return 2
    agent_name = ident["name"]
    # The agent gets the Claude token and its capability, never a GitHub token.
    for var in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN"):
        os.environ.pop(var, None)
    os.environ[tokens.CLAUDE_TOKEN] = claude
    os.environ.setdefault("SPARE_CHANGE_CONFIG", str(config_path()))
    mngr = mngr or Mngr()
    ws = ensure_workspace()
    args = create_args(cfg, dict(os.environ), agent_name, one_issue, hold, model)
    old_umask = os.umask(0o077)
    try:
        proc = mngr.create(args, cwd=ws)
    finally:
        os.umask(old_umask)
        protect_env_files()
    sys.stdout.write(events.redact(proc.stdout or ""))
    sys.stderr.write(events.redact(proc.stderr or ""))
    if proc.returncode == 0:
        events.emit(
            "agent.created",
            {
                "agent": agent_name,
                "model": model or cfg.method.model,
                "one_issue": one_issue,
                "hold_writes": hold,
            },
            source="cli",
        )
    else:
        events.emit(
            "error", {"where": "agent.create", "message": f"exit {proc.returncode}"}, source="cli"
        )
    return proc.returncode


def verify_capability(cfg: Config, name: str | None, one_issue: str | None, hold: bool) -> dict:
    """Ask the broker who SPARE_CHANGE_CAPABILITY belongs to; it must match
    the agent being created. Returns the identity."""
    cap = os.environ.get(protocol.CAP_ENV, "").strip()
    if not cap:
        raise client.ClientError(
            f"{protocol.CAP_ENV} is unset. Agents are registered with the broker by the owner:"
            " use `make agent` or scripts/agent-create.sh"
        )
    ident = client.call("whoami", cap)
    want_name = name or ident.get("name") or cfg.dispatcher.agent_name
    problems = []
    if ident.get("role") != "agent":
        problems.append(f"role is {ident.get('role')}, not agent")
    if ident.get("name") != want_name:
        problems.append(f"registered name is {ident.get('name')}, not {want_name}")
    if bool(ident.get("hold")) != bool(hold):
        problems.append(f"registered hold={ident.get('hold')}, requested hold={hold}")
    if (ident.get("one_issue") or None) != (one_issue or None):
        problems.append(
            f"registered one_issue={ident.get('one_issue')}, requested {one_issue or None}"
        )
    if problems:
        raise client.ClientError("capability does not match: " + "; ".join(problems))
    return ident


def protect_env_files(home: Path | None = None) -> list[Path]:
    """chmod 0600 the mngr env files (they hold the Claude token)."""
    root = Path(os.environ.get("MNGR_HOST_DIR") or (home or paths.home()) / ".mngr")
    changed = []
    for path in [root / "env", *root.glob("agents/*/env")]:
        try:
            if path.is_file():
                path.chmod(0o600)
                changed.append(path)
        except OSError:
            pass
    return changed


def seed(cfg: Config, mngr: Mngr | None = None) -> int:
    proc = (mngr or Mngr()).message(cfg.dispatcher.agent_name, SEED_MESSAGE)
    sys.stdout.write(events.redact(proc.stdout or ""))
    sys.stderr.write(events.redact(proc.stderr or ""))
    return proc.returncode


def attach(cfg: Config) -> int:
    os.execvp("mngr", ["mngr", "connect", cfg.dispatcher.agent_name])
    return 0  # not reached
