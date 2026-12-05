"""Reading secrets: a *_FILE variable naming a file (podman secret) first,
then the plain environment variable as a fallback with a warning.

Values are never printed or logged; callers report set/unset and length only.
"""

from __future__ import annotations

import os
import sys

GH_TOKEN = "GH_TOKEN"
CLAUDE_TOKEN = "CLAUDE_CODE_OAUTH_TOKEN"

_warned: set[str] = set()


def read_secret(name: str, env: dict[str, str] | None = None, warn: bool = True) -> str | None:
    """Value of secret NAME: from the file in NAME_FILE, else env NAME.

    The env fallback prints a one-time warning to stderr. Returns None when
    neither is set or the file cannot be read.
    """
    env = os.environ if env is None else env
    path = env.get(f"{name}_FILE", "").strip()
    if path:
        try:
            with open(path, encoding="utf-8") as fh:
                value = fh.read().strip()
        except OSError:
            value = ""
        if value:
            return value
    value = env.get(name, "").strip()
    if value:
        if warn and name not in _warned:
            _warned.add(name)
            print(
                f"spare-change: warning: {name} comes from the environment; store it as a"
                " secret file instead (make secrets-import)",
                file=sys.stderr,
            )
        return value
    return None


def source(name: str, env: dict[str, str] | None = None) -> str:
    """'file', 'env' or 'unset', with the length, for status output."""
    env = os.environ if env is None else env
    path = env.get(f"{name}_FILE", "").strip()
    if path:
        try:
            with open(path, encoding="utf-8") as fh:
                n = len(fh.read().strip())
            if n:
                return f"set(file, {n} chars)"
        except OSError:
            return f"unreadable({path})"
    value = env.get(name, "").strip()
    return f"set(env, {len(value)} chars)" if value else "unset"
