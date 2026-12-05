"""Agent-side gh client: `spare-change gh ARGS` (the gh wrapper on PATH).

It holds no GitHub token. It sends the call to the broker over the unix
socket with the caller's capability, the git remotes of the working
directory (for repo resolution), GH_REPO, and the contents of any files the
call names (--body-file, -F, gh api -F key=@file, --input). The broker
applies the guard policy and runs the real gh. stdout, stderr and the exit
code come back unchanged.

`gh repo clone` is not sent to the broker: the repos are public, so it runs
here as a plain https `git clone` through the local git guard.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
from pathlib import Path

from spare_change import protocol
from spare_change.protocol import ProtocolError

CONNECT_TIMEOUT = 10
IO_TIMEOUT = 300
GIT = "/usr/bin/git"


class ClientError(Exception):
    pass


def socket_path(env: dict[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    return env.get(protocol.SOCKET_ENV) or protocol.DEFAULT_SOCKET


def capability(env: dict[str, str] | None = None) -> str | None:
    """The agent's capability (env), else the read-only dispatcher one."""
    env = os.environ if env is None else env
    cap = env.get(protocol.CAP_ENV, "").strip()
    if cap:
        return cap
    path = env.get(protocol.DISPATCHER_CAP_ENV) or protocol.DEFAULT_DISPATCHER_CAP
    try:
        return Path(path).read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def remotes(cwd: str) -> list[list[str]]:
    """[[name, url], ...] from `git remote -v` (fetch lines) in cwd."""
    try:
        proc = subprocess.run(
            [GIT, "-C", cwd, "remote", "-v"],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    out: list[list[str]] = []
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and [parts[0], parts[1]] not in out:
            out.append([parts[0], parts[1]])
    return out[: protocol.MAX_REMOTES]


def collect_files(argv: list[str], cwd: str, stdin=None) -> dict[str, str]:
    """Contents of the files the call names, keyed as written in argv."""
    files: dict[str, str] = {}
    total = 0
    for ref in protocol.file_refs(argv):
        if ref.path in files:
            continue
        if len(files) >= protocol.MAX_FILES:
            raise ClientError(f"too many file arguments (max {protocol.MAX_FILES})")
        if ref.path == "-":
            stream = stdin if stdin is not None else sys.stdin
            data = stream.read(protocol.MAX_FILE_BYTES + 1)
            if isinstance(data, bytes):
                data = data.decode("utf-8", errors="replace")
        else:
            path = Path(cwd) / Path(ref.path).expanduser()
            try:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    data = fh.read(protocol.MAX_FILE_BYTES + 1)
            except OSError as exc:
                raise ClientError(f"cannot read {ref.path}: {exc.strerror}") from None
        size = len(data.encode("utf-8"))
        if size > protocol.MAX_FILE_BYTES:
            raise ClientError(f"{ref.path} is larger than {protocol.MAX_FILE_BYTES} bytes")
        total += size
        if total > protocol.MAX_FILES_BYTES:
            raise ClientError(f"files total more than {protocol.MAX_FILES_BYTES} bytes")
        files[ref.path] = data
    return files


def build_request(
    argv: list[str], cap: str, cwd: str, env: dict[str, str] | None = None, stdin=None
) -> dict:
    env = os.environ if env is None else env
    if len(argv) > protocol.MAX_ARGS:
        raise ClientError(f"too many arguments (max {protocol.MAX_ARGS})")
    if sum(len(a.encode("utf-8")) for a in argv) > protocol.MAX_ARGV_BYTES:
        raise ClientError(f"arguments exceed {protocol.MAX_ARGV_BYTES} bytes")
    req_env = {k: env[k] for k in protocol.ENV_ALLOWED if env.get(k)}
    return {
        "v": protocol.VERSION,
        "op": "gh",
        "cap": cap,
        "argv": list(argv),
        "cwd": cwd,
        "remotes": remotes(cwd),
        "env": req_env,
        "files": collect_files(argv, cwd, stdin),
    }


def send(request: dict, path: str | None = None) -> dict:
    """One request, one response."""
    data = protocol.encode(request)
    if len(data) > protocol.MAX_REQUEST_BYTES:
        raise ClientError(f"request exceeds {protocol.MAX_REQUEST_BYTES} bytes")
    path = path or socket_path()
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(CONNECT_TIMEOUT)
        try:
            sock.connect(path)
        except OSError as exc:
            raise ClientError(f"cannot reach the GitHub broker at {path}: {exc}") from None
        sock.settimeout(IO_TIMEOUT)
        try:
            sock.sendall(data)
            sock.shutdown(socket.SHUT_WR)
            raw = protocol.read_line(sock, protocol.MAX_RESPONSE_BYTES)
            return protocol.decode(raw)
        except (OSError, ProtocolError) as exc:
            raise ClientError(f"broker exchange failed: {exc}") from None
    finally:
        sock.close()


def run_gh(argv: list[str], cwd: str | None = None) -> subprocess.CompletedProcess:
    """Send one gh call; a CompletedProcess for code that used to run gh."""
    cap = capability()
    full = ["gh", *argv]
    if not cap:
        msg = "spare-change gh: no broker capability (SPARE_CHANGE_CAPABILITY) available\n"
        return subprocess.CompletedProcess(full, 2, "", msg)
    try:
        req = build_request(argv, cap, cwd or os.getcwd(), stdin=_NoStdin())
        resp = send(req)
    except ClientError as exc:
        return subprocess.CompletedProcess(full, 2, "", f"spare-change gh: {exc}\n")
    return subprocess.CompletedProcess(
        full, int(resp.get("exit", 1)), resp.get("stdout") or "", resp.get("stderr") or ""
    )


class _NoStdin:
    def read(self, _n: int) -> str:
        raise ClientError("stdin input ('-') is not available here")


def call(op: str, cap: str | None = None) -> dict:
    """whoami or info: returns the response's data object."""
    cap = cap or capability()
    if not cap:
        raise ClientError("no broker capability available")
    resp = send({"v": protocol.VERSION, "op": op, "cap": cap})
    if not resp.get("ok"):
        raise ClientError(resp.get("error") or resp.get("stderr") or "denied")
    return resp.get("data") or {}


# --- gh repo clone, locally ------------------------------------------------------


def clone_args(argv: list[str]) -> tuple[list[str] | None, str | None]:
    """`repo clone REPO [DIR] [-- GITFLAGS]` -> git clone args, or a reason."""
    from spare_change.guard import normalize_repo

    rest = argv[2:]
    gitflags: list[str] = []
    if "--" in rest:
        idx = rest.index("--")
        rest, gitflags = rest[:idx], rest[idx + 1 :]
    pos = []
    for tok in rest:
        if tok.startswith("-"):
            return None, f"gh repo clone {tok} is not supported here; use git clone"
        pos.append(tok)
    if not 1 <= len(pos) <= 2:
        return None, "gh repo clone needs OWNER/REPO and at most one directory"
    repo = normalize_repo(pos[0])
    if repo is None:
        return None, f"cannot read repo '{pos[0]}'; use OWNER/REPO"
    return ["clone", *gitflags, f"https://github.com/{repo}.git", *pos[1:]], None


def main(argv: list[str]) -> int:
    """Entry point of `spare-change gh ARGS`."""
    if argv[:2] == ["repo", "clone"]:
        args, err = clone_args(argv)
        if err or args is None:
            print(f"spare-change gh: {err}", file=sys.stderr)
            return 2
        from spare_change import guard

        return guard.run_guard("git", args)
    cap = capability()
    if not cap:
        print(
            "spare-change gh: no broker capability: SPARE_CHANGE_CAPABILITY is unset and the"
            " dispatcher capability file is missing",
            file=sys.stderr,
        )
        return 2
    try:
        req = build_request(argv, cap, os.getcwd())
        resp = send(req)
    except ClientError as exc:
        print(f"spare-change gh: {exc}", file=sys.stderr)
        return 2
    if resp.get("stdout"):
        sys.stdout.write(resp["stdout"])
        sys.stdout.flush()
    if resp.get("stderr"):
        sys.stderr.write(resp["stderr"])
    if not resp.get("ok") and resp.get("error") and not resp.get("stderr"):
        print(f"spare-change gh: {resp['error']}", file=sys.stderr)
    try:
        return int(resp.get("exit", 1))
    except (TypeError, ValueError):
        return 1
