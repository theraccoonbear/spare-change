"""Thin wrapper around the mngr CLI. Tokens are only ever passed by name."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable, Sequence

from spare_change.errors import HarnessError
from spare_change.events import redact

USAGE_TIMEOUT = 120
LIST_TIMEOUT = 120
ACTION_TIMEOUT = 300


class MngrError(HarnessError):
    pass


Runner = Callable[..., subprocess.CompletedProcess]


class Mngr:
    def __init__(self, binary: str | None = None, runner: Runner | None = None):
        self.binary = binary or os.environ.get("SPARE_CHANGE_MNGR", "mngr")
        self.runner = runner or subprocess.run

    def _run(self, args: Sequence[str], timeout: int, cwd: str | None = None):
        try:
            return self.runner(
                [self.binary, *args],
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=timeout,
                cwd=cwd,
            )
        except FileNotFoundError:
            raise MngrError(f"{self.binary} not found") from None
        except subprocess.TimeoutExpired:
            raise MngrError(f"mngr {args[0]} timed out after {timeout}s") from None

    @staticmethod
    def _err(proc) -> str:
        text = (proc.stderr or proc.stdout or "").strip().replace("\n", " ")
        return redact(text[:200])

    def usage(self, stale_after_seconds: int | None = None) -> str:
        """stdout of `mngr usage --format json`. stderr carries warnings and is
        never mixed into the JSON. stale_after_seconds aligns mngr's is_stale
        age threshold with max_data_age_minutes."""
        args = ["usage", "--format", "json"]
        if stale_after_seconds:
            args += ["--stale-after", str(int(stale_after_seconds))]
        proc = self._run(args, USAGE_TIMEOUT)
        if proc.returncode != 0:
            raise MngrError(f"mngr usage failed: {self._err(proc)}")
        return proc.stdout

    def state(self, name: str) -> str:
        proc = self._run(
            ["list", "--include", f'name == "{name}"', "--format", "json"], LIST_TIMEOUT
        )
        if proc.returncode != 0:
            raise MngrError(f"mngr list failed: {self._err(proc)}")
        try:
            agents = json.loads(proc.stdout).get("agents") or []
        except (ValueError, AttributeError):
            raise MngrError(f"bad mngr list JSON: {proc.stdout[:200]!r}") from None
        if not agents:
            return "MISSING"
        return str(agents[0].get("state") or "MISSING")

    def start(self, name: str, resume_message: str) -> None:
        proc = self._run(["start", name, "--resume-message", resume_message], ACTION_TIMEOUT)
        if proc.returncode != 0:
            raise MngrError(f"mngr start failed for {name}: {self._err(proc)}")

    def stop(self, name: str) -> None:
        proc = self._run(["stop", name], ACTION_TIMEOUT)
        if proc.returncode != 0:
            raise MngrError(f"mngr stop failed for {name}: {self._err(proc)}")

    def destroy(self, name: str) -> None:
        proc = self._run(["destroy", name], ACTION_TIMEOUT)
        if proc.returncode != 0:
            raise MngrError(f"mngr destroy failed for {name}: {self._err(proc)}")

    def message(self, name: str, text: str) -> subprocess.CompletedProcess:
        return self._run(["message", name, "--message", text], ACTION_TIMEOUT)

    def create(self, args: Sequence[str], cwd: str) -> subprocess.CompletedProcess:
        return self._run(["create", *args], ACTION_TIMEOUT, cwd=cwd)
