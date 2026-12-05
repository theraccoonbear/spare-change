"""Agent runners: how the dispatcher creates and controls the agent.

An AgentRunner manages one named agent: create, start (with a resume
message), stop, state and destroy. MngrRunner is the implementation for the
claude-code harness: it drives the mngr CLI, with the agent type and the
agent command's arguments taken from the [agent] config section.

state() returns mngr's state names (RUNNING, WAITING, RUNNING_BACKGROUND,
STOPPED, MISSING, ...); other runners map their own to these.
"""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from spare_change.config import Config
from spare_change.mngr import Mngr

MODEL_SLOT = "{model}"


@dataclass(frozen=True)
class CreateSpec:
    """What a runner needs to create an agent. pass_env names variables handed
    over by name (secrets); env holds plain KEY=VALUE settings, in order."""

    name: str
    message: str
    pass_env: Sequence[str] = ()
    env: Sequence[tuple[str, str]] = ()
    model: str = ""
    extra: Sequence[str] = field(default_factory=tuple)


@runtime_checkable
class AgentRunner(Protocol):
    def create(self, spec: CreateSpec, cwd: str) -> subprocess.CompletedProcess: ...

    def start(self, name: str, resume_message: str) -> None: ...

    def stop(self, name: str) -> None: ...

    def state(self, name: str) -> str: ...

    def destroy(self, name: str) -> None: ...


def agent_command_args(cfg: Config, model: str) -> list[str]:
    """[agent] args with {model} replaced (default: --model MODEL)."""
    return [a.replace(MODEL_SLOT, model) for a in cfg.agent.args]


def mngr_create_args(cfg: Config, spec: CreateSpec) -> list[str]:
    """`mngr create` arguments. Arguments after -- go to the agent command."""
    args = [spec.name, "--type", cfg.agent.type, "--transfer", "none"]
    args += ["--no-ensure-clean", "--no-connect", "--yes"]
    for var in spec.pass_env:
        args += ["--pass-env", var]
    for key, value in spec.env:
        args += ["--env", f"{key}={value}"]
    args += ["--message", spec.message]
    args += ["--", *agent_command_args(cfg, spec.model)]
    return args


class MngrRunner:
    def __init__(self, cfg: Config, mngr: Mngr | None = None):
        self.cfg = cfg
        self.mngr = mngr or Mngr()

    def create(self, spec: CreateSpec, cwd: str) -> subprocess.CompletedProcess:
        return self.mngr.create(mngr_create_args(self.cfg, spec), cwd=cwd)

    def start(self, name: str, resume_message: str) -> None:
        self.mngr.start(name, resume_message)

    def stop(self, name: str) -> None:
        self.mngr.stop(name)

    def state(self, name: str) -> str:
        return self.mngr.state(name)

    def destroy(self, name: str) -> None:
        self.mngr.destroy(name)


def build_runner(cfg: Config, mngr: Mngr | None = None) -> AgentRunner:
    """The runner of the configured harness. Only claude-code exists."""
    return MngrRunner(cfg, mngr)
