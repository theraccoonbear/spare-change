"""Broker socket protocol, shared by the client (agent side) and the broker.

JSON lines over a unix socket, one request per connection:

    client -> broker  one JSON object, then "\\n"
    broker -> client  one JSON object, then "\\n"; the broker closes

Request fields (unknown fields are rejected):

    v        protocol version (1)
    op       "gh" (run a gh command), "whoami" (the caller's identity) or
             "info" (token expiry and broker state)
    cap      the caller's capability token
    argv     gh arguments, without "gh" (op gh)
    cwd      the client's working directory (op gh)
    remotes  [[name, url], ...] from `git remote -v` in cwd (op gh)
    env      {"GH_REPO": ...} only (op gh)
    files    {path as written in argv: content} for --body-file, -F/--body-file,
             gh api -F key=@path and --input; "-" is stdin (op gh)

Response fields: v, ok, exit, stdout, stderr, error, and for whoami/info a
data object. Size limits below apply to both directions.
"""

from __future__ import annotations

import json
import socket
from dataclasses import dataclass

VERSION = 1
SOCKET_ENV = "SPARE_CHANGE_BROKER_SOCKET"
DEFAULT_SOCKET = "/run/spare-change/broker.sock"
CAP_ENV = "SPARE_CHANGE_CAPABILITY"
DISPATCHER_CAP_ENV = "SPARE_CHANGE_DISPATCHER_CAP"
DEFAULT_DISPATCHER_CAP = "/run/spare-change/dispatcher.cap"
CAP_PREFIX = "sccap_"

MAX_REQUEST_BYTES = 2 * 1024 * 1024
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_FILE_BYTES = 512 * 1024
MAX_FILES_BYTES = 1024 * 1024
MAX_FILES = 8
MAX_ARGS = 200
MAX_ARGV_BYTES = 64 * 1024
MAX_STDOUT_CHARS = 4 * 1024 * 1024
MAX_STDERR_CHARS = 128 * 1024
MAX_REMOTES = 20
OPS = ("gh", "whoami", "info")
REQUEST_FIELDS = {"v", "op", "cap", "argv", "cwd", "remotes", "env", "files"}
ENV_ALLOWED = {"GH_REPO"}
DENIED_EXIT = 3


class ProtocolError(Exception):
    pass


class TooLarge(ProtocolError):
    pass


@dataclass(frozen=True)
class FileRef:
    """argv[index] == prefix + path; path "-" means stdin."""

    index: int
    prefix: str
    path: str


def file_refs(argv: list[str]) -> list[FileRef]:
    """Arguments of a gh call that name a local file gh would read.

    gh api: -F/--field key=@PATH and --input PATH. Other commands:
    -F/--body-file PATH. Value-taking flags are matched in their separate,
    --flag=value and -Fvalue spellings. Arguments after "--" are positional.
    """
    refs: list[FileRef] = []
    api = bool(argv) and argv[0] == "api"
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            break
        if api:
            if tok in ("-F", "--field") and i + 1 < len(argv):
                key, sep, val = argv[i + 1].partition("=")
                if sep and val.startswith("@"):
                    refs.append(FileRef(i + 1, f"{key}=@", val[1:]))
                i += 2
                continue
            for pre in ("--field=", "-F"):
                if tok.startswith(pre) and len(tok) > len(pre):
                    rest = tok[len(pre) :]
                    key, sep, val = rest.partition("=")
                    if sep and val.startswith("@"):
                        refs.append(FileRef(i, f"{pre}{key}=@", val[1:]))
                    break
            if tok == "--input" and i + 1 < len(argv):
                refs.append(FileRef(i + 1, "", argv[i + 1]))
                i += 2
                continue
            if tok.startswith("--input="):
                refs.append(FileRef(i, "--input=", tok[len("--input=") :]))
        else:
            if tok in ("-F", "--body-file") and i + 1 < len(argv):
                refs.append(FileRef(i + 1, "", argv[i + 1]))
                i += 2
                continue
            if tok.startswith("--body-file="):
                refs.append(FileRef(i, "--body-file=", tok[len("--body-file=") :]))
            elif tok.startswith("-F") and len(tok) > 2 and not tok.startswith("--"):
                refs.append(FileRef(i, "-F", tok[2:]))
        i += 1
    return refs


def encode(obj: dict) -> bytes:
    return json.dumps(obj, separators=(",", ":")).encode("utf-8") + b"\n"


def read_line(sock: socket.socket, limit: int) -> bytes:
    """Read up to and excluding the first newline; TooLarge past limit."""
    buf = bytearray()
    while True:
        chunk = sock.recv(65536)
        if not chunk:
            break
        nl = chunk.find(b"\n")
        if nl >= 0:
            buf += chunk[:nl]
            if len(buf) > limit:
                raise TooLarge(f"message exceeds {limit} bytes")
            return bytes(buf)
        buf += chunk
        if len(buf) > limit:
            raise TooLarge(f"message exceeds {limit} bytes")
    if not buf:
        raise ProtocolError("empty message")
    return bytes(buf)


def decode(raw: bytes) -> dict:
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ProtocolError("message is not JSON") from None
    if not isinstance(obj, dict):
        raise ProtocolError("message is not a JSON object")
    return obj


def response(ok: bool, exit: int = 0, stdout: str = "", stderr: str = "", **extra) -> dict:
    out = {"v": VERSION, "ok": ok, "exit": exit, "stdout": stdout, "stderr": stderr}
    out.update(extra)
    return out


def fit_response(resp: dict) -> bytes:
    """Encode, shrinking stdout until the response fits MAX_RESPONSE_BYTES."""
    data = encode(resp)
    while len(data) > MAX_RESPONSE_BYTES and resp.get("stdout"):
        resp["stdout"] = resp["stdout"][: len(resp["stdout"]) // 2]
        resp["stderr"] = (resp.get("stderr") or "") + "\n[spare-change broker: stdout truncated]"
        data = encode(resp)
    return data
