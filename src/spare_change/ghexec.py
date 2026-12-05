"""Where gh calls go.

In the broker container (env SPARE_CHANGE_ROLE=broker) gh runs directly, with
the token from GH_TOKEN_FILE in a minimal environment whose gh config dir is
the broker's own. Everywhere else (the dispatcher and agent container), gh
calls go to the broker over its socket (spare_change.client), and this
process never holds a GitHub token.
"""

from __future__ import annotations

import os
import subprocess

from spare_change import tokens

GH = "/usr/bin/gh"
ROLE_ENV = "SPARE_CHANGE_ROLE"
GH_TIMEOUT = 120


def is_broker(env: dict[str, str] | None = None) -> bool:
    return (os.environ if env is None else env).get(ROLE_ENV, "") == "broker"


def gh_env(token: str | None, extra: dict[str, str] | None = None) -> dict[str, str]:
    """Minimal environment for gh in the broker. Nothing from the caller
    except the validated extras (GH_REPO)."""
    home = os.environ.get("HOME", "/tmp")
    env = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": home,
        "GH_CONFIG_DIR": os.environ.get("GH_CONFIG_DIR") or f"{home}/.config/gh",
        "XDG_CONFIG_HOME": f"{home}/.config",
        "LANG": "C.UTF-8",
        "GH_PROMPT_DISABLED": "1",
        "GH_NO_UPDATE_NOTIFIER": "1",
        "GH_NO_EXTENSION_UPDATE_NOTIFIER": "1",
        "GH_SPINNER_DISABLED": "1",
        "NO_COLOR": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }
    if token:
        env["GH_TOKEN"] = token
    env.update(extra or {})
    return env


def direct_run(
    argv: list[str],
    extra_env: dict[str, str] | None = None,
    cwd: str | None = None,
    timeout: int = GH_TIMEOUT,
) -> subprocess.CompletedProcess:
    """Run gh (argv[0] is the gh path) with the token. Broker only."""
    token = tokens.read_secret(tokens.GH_TOKEN)
    try:
        return subprocess.run(
            argv,
            capture_output=True,
            text=True,
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
            env=gh_env(token, extra_env),
            cwd=cwd or os.environ.get("HOME") or "/",
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", f"gh timed out after {timeout}s\n")


def run(argv: list[str], timeout: int = GH_TIMEOUT) -> subprocess.CompletedProcess:
    """Run a gh or other command. gh goes to the broker unless this is the
    broker; anything else runs locally."""
    if argv and argv[0] == GH:
        if is_broker():
            return direct_run(argv, timeout=timeout)
        from spare_change import client

        return client.run_gh(argv[1:])
    return subprocess.run(
        argv, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=timeout, check=False
    )
