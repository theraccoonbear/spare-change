"""GitHub broker: the only process that holds GH_TOKEN.

`spare-change broker serve` runs in the `broker` compose service. It listens
on a unix socket in a volume shared with the `spare-change` service and
answers one JSON-lines request per connection (see spare_change.protocol).

Identity: every request carries a capability. The broker keeps only the
sha256 of each capability, with the policy registered for it:

    name       agent name (for logs)
    role       "agent", or "reader" (read-only: every write is denied)
    hold       every GitHub write is denied (held for owner review)
    one_issue  OWNER/REPO#N: writes only to that issue

The client's own claims (env, flags) never change the policy. Unknown
capabilities are denied. Capabilities are created by the owner inside the
broker container (`spare-change broker register`, called by
scripts/agent-create.sh), so an agent cannot register itself. The broker
creates one read-only capability for the dispatcher at start and writes it
next to the socket.

Owner actions (`spare-change task post`) run inside the broker container
and call gh directly; they never go through the socket.

Every gh decision is logged as broker.allowed or broker.denied with the
agent name, the command and the repo; never bodies or tokens. Each event
also has a boolean `write` and, for `gh api`, `method`: the effective HTTP
method as the guard parsed it (see guard.gh_call_kind).
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import secrets
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from spare_change import clock, events, ghexec, guard, paths, protocol, tasks, tokens
from spare_change.config import Config, ConfigError, load_config
from spare_change.protocol import ProtocolError

STATE_ENV = "SPARE_CHANGE_BROKER_STATE"
DEFAULT_STATE = "/var/lib/spare-change/broker"
READ_TIMEOUT = 30
EXPIRY_CHECK_SECONDS = 6 * 3600
EXPIRING_DAYS = 14
ROLES = ("agent", "reader")
DISPATCHER_NAME = "dispatcher"
_EXPIRY_HEADER = re.compile(r"^github-authentication-token-expiration:\s*(.+?)\s*$", re.I | re.M)

GhRun = Callable[..., subprocess.CompletedProcess]


class BrokerError(Exception):
    pass


def state_dir() -> Path:
    return Path(os.environ.get(STATE_ENV) or DEFAULT_STATE)


def _hash(cap: str) -> str:
    return hashlib.sha256(cap.encode("utf-8")).hexdigest()


def new_capability() -> str:
    return protocol.CAP_PREFIX + secrets.token_urlsafe(32)


# --- registry ----------------------------------------------------------------------


@dataclass(frozen=True)
class Identity:
    name: str
    role: str = "agent"
    hold: bool = False
    one_issue: str | None = None

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "role": self.role,
            "hold": self.hold,
            "one_issue": self.one_issue,
        }


class Registry:
    """registry.json in the broker state dir (mode 0600): hash -> identity."""

    def __init__(self, root: Path | None = None):
        self.root = root or state_dir()
        self.path = self.root / "registry.json"

    def _load(self) -> dict:
        data = paths.read_json(self.path, {})
        return data if isinstance(data, dict) else {}

    def _save(self, data: dict) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        paths.write_json(self.path, data)

    def register(
        self, name: str, role: str = "agent", hold: bool = False, one_issue: str | None = None
    ) -> str:
        """Create a capability for NAME, replacing any earlier one."""
        if role not in ROLES:
            raise BrokerError(f"role must be one of {', '.join(ROLES)}")
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name):
            raise BrokerError(f"invalid agent name '{name}'")
        data = {h: v for h, v in self._load().items() if v.get("name") != name}
        cap = new_capability()
        data[_hash(cap)] = {
            "name": name,
            "role": role,
            "hold": bool(hold),
            "one_issue": one_issue,
            "created": events.now_iso(),
        }
        self._save(data)
        return cap

    def revoke(self, name: str) -> bool:
        data = self._load()
        kept = {h: v for h, v in data.items() if v.get("name") != name}
        if len(kept) == len(data):
            return False
        self._save(kept)
        return True

    def lookup(self, cap: str) -> Identity | None:
        if not isinstance(cap, str) or not cap.startswith(protocol.CAP_PREFIX) or len(cap) > 200:
            return None
        rec = self._load().get(_hash(cap))
        if not isinstance(rec, dict) or rec.get("role") not in ROLES:
            return None
        return Identity(
            name=str(rec.get("name")),
            role=rec["role"],
            hold=bool(rec.get("hold")),
            one_issue=rec.get("one_issue") or None,
        )

    def entries(self) -> list[dict]:
        out = []
        for rec in self._load().values():
            out.append({k: rec.get(k) for k in ("name", "role", "hold", "one_issue", "created")})
        return sorted(out, key=lambda r: str(r["name"]))


def ensure_dispatcher_cap(registry: Registry, path: Path) -> None:
    """A read-only capability for the dispatcher, written next to the socket.
    It may be read by agents too; it allows reads only."""
    try:
        cap = path.read_text(encoding="utf-8").strip()
    except OSError:
        cap = ""
    ident = registry.lookup(cap) if cap else None
    if ident is not None and ident.role == "reader":
        return
    cap = registry.register(DISPATCHER_NAME, role="reader")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(cap + "\n")
    os.replace(tmp, path)


# --- request handling --------------------------------------------------------------


class RequestRunner:
    """The guard's runner inside the broker: git questions are answered from
    the remotes the client sent; gh runs for real with the token."""

    def __init__(self, remotes: list[list[str]], gh_run: GhRun, workdir: str):
        self.remotes = remotes
        self.gh_run = gh_run
        self.workdir = workdir

    def __call__(self, argv: list[str]) -> subprocess.CompletedProcess:
        if argv and argv[0] == guard.REAL["git"]:
            if argv[-2:] == ["remote", "-v"]:
                out = "".join(f"{n}\t{u} (fetch)\n{n}\t{u} (push)\n" for n, u in self.remotes)
                return subprocess.CompletedProcess(argv, 0 if self.remotes else 128, out, "")
            if len(argv) >= 2 and argv[-2] == "get-url":
                for n, u in self.remotes:
                    if n == argv[-1]:
                        return subprocess.CompletedProcess(argv, 0, u + "\n", "")
            return subprocess.CompletedProcess(argv, 1, "", "not available in the broker")
        if argv and argv[0] == guard.REAL["gh"]:
            return self.gh_run(argv, None, self.workdir)
        return subprocess.CompletedProcess(argv, 127, "", "not available in the broker")


def _validate(req: dict) -> None:
    unknown = set(req) - protocol.REQUEST_FIELDS
    if unknown:
        raise ProtocolError(f"unknown fields: {', '.join(sorted(unknown))}")
    if req.get("v") != protocol.VERSION:
        raise ProtocolError(f"unsupported protocol version {req.get('v')!r}")
    if req.get("op") not in protocol.OPS:
        raise ProtocolError(f"unknown op {req.get('op')!r}")
    if not isinstance(req.get("cap"), str):
        raise ProtocolError("cap must be a string")
    if req["op"] != "gh":
        return
    argv = req.get("argv")
    if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
        raise ProtocolError("argv must be a list of strings")
    if len(argv) > protocol.MAX_ARGS or sum(len(a) for a in argv) > protocol.MAX_ARGV_BYTES:
        raise ProtocolError("argv is too large")
    if any("\x00" in a for a in argv):
        raise ProtocolError("argv contains NUL")
    cwd = req.get("cwd")
    if not isinstance(cwd, str) or not cwd.startswith("/") or len(cwd) > 4096:
        raise ProtocolError("cwd must be an absolute path")
    remotes = req.get("remotes", [])
    if (
        not isinstance(remotes, list)
        or len(remotes) > protocol.MAX_REMOTES
        or not all(
            isinstance(r, list) and len(r) == 2 and all(isinstance(x, str) for x in r)
            for r in remotes
        )
    ):
        raise ProtocolError("remotes must be a list of [name, url] pairs")
    env = req.get("env", {})
    if not isinstance(env, dict) or not all(
        k in protocol.ENV_ALLOWED and isinstance(v, str) for k, v in env.items()
    ):
        raise ProtocolError(f"env may only carry {', '.join(sorted(protocol.ENV_ALLOWED))}")
    files = req.get("files", {})
    if not isinstance(files, dict) or len(files) > protocol.MAX_FILES:
        raise ProtocolError("files must be an object with few entries")
    total = 0
    for k, v in files.items():
        if not isinstance(k, str) or not isinstance(v, str):
            raise ProtocolError("files must map paths to strings")
        size = len(v.encode("utf-8"))
        if size > protocol.MAX_FILE_BYTES:
            raise protocol.TooLarge(f"file {k[:80]} exceeds {protocol.MAX_FILE_BYTES} bytes")
        total += size
    if total > protocol.MAX_FILES_BYTES:
        raise protocol.TooLarge(f"files exceed {protocol.MAX_FILES_BYTES} bytes")


def command_label(argv: list[str]) -> str:
    """'gh issue view', 'gh api repos/o/r/issues/1': no flag values or bodies."""
    words = [a for a in argv if not a.startswith("-")][:2]
    if argv and argv[0] == "api":
        endpoint = next((a for a in argv[1:] if not a.startswith("-") and "/" in a), "")
        words = ["api", endpoint.split("?", 1)[0][:120]]
    return " ".join(["gh", *words]).strip()


def _precheck(argv: list[str]) -> str | None:
    if argv[:2] == ["repo", "clone"]:
        return (
            "gh repo clone runs on the agent side as a plain https git clone; the gh"
            " wrapper does this itself"
        )
    protected = ("/run/secrets", str(state_dir()))
    for a in argv:
        if any(p in a for p in protected):
            return "arguments may not name the broker's secret or state paths"
    return None


def _rewrite_files(argv: list[str], files: dict[str, str], tmpdir: Path) -> tuple[list, str | None]:
    out = list(argv)
    written: dict[str, str] = {}
    for n, ref in enumerate(protocol.file_refs(argv)):
        if ref.path not in files:
            return out, f"file {ref.path[:80]} was not sent with the request"
        if ref.path not in written:
            dest = tmpdir / f"f{n}"
            dest.write_text(files[ref.path], encoding="utf-8")
            written[ref.path] = str(dest)
        out[ref.index] = ref.prefix + written[ref.path]
    return out, None


def _redact(text: str) -> str:
    text = events.redact(text or "")
    token = tokens.read_secret(tokens.GH_TOKEN, warn=False)
    if token and len(token) >= 8:
        text = text.replace(token, "[REDACTED]")
    return text


def _log(kind: str, data: dict) -> None:
    events.emit(f"broker.{kind}", data, source="broker")
    fields = " ".join(f'{k}="{v}"' for k, v in data.items() if v is not None)
    print(f"timestamp={events.now_iso()} broker.{kind} {_redact(fields)}", flush=True)


def _denied(ident_name: str, argv: list[str], reason: str, mode: str, repo=None) -> dict:
    reason = _redact(reason)[:300]
    _log(
        "denied",
        {
            "agent": ident_name,
            "command": command_label(argv),
            **guard.gh_call_kind(argv),
            "repo": repo,
            "reason": reason,
        },
    )
    v = guard.Verdict(False, reason, mode, repo)
    return protocol.response(
        False,
        exit=protocol.DENIED_EXIT,
        stderr=guard.denial_message("gh", argv, v, mode),
        error="denied",
    )


def handle_gh(req: dict, ident: Identity, cfg: Config, gh_run: GhRun) -> dict:
    argv = req["argv"]
    pre = _precheck(argv)
    if pre:
        return _denied(ident.name, argv, pre, cfg.autonomy.mode)
    tmp_root = state_dir() / "tmp"
    tmp_root.mkdir(parents=True, exist_ok=True)
    tmpdir = Path(tempfile.mkdtemp(prefix="req-", dir=tmp_root))
    try:
        argv2, err = _rewrite_files(argv, req.get("files") or {}, tmpdir)
        if err:
            return _denied(ident.name, argv, err, cfg.autonomy.mode)
        ctx_env: dict[str, str] = {}
        client_repo = (req.get("env") or {}).get("GH_REPO")
        if client_repo:
            ctx_env["GH_REPO"] = client_repo
        if ident.hold:
            ctx_env[guard.HOLD_ENV] = "1"
        only = tasks.parse_issue_ref(ident.one_issue) if ident.one_issue else None
        runner = RequestRunner(req.get("remotes") or [], gh_run, str(tmpdir))
        ctx = guard.Context(
            cfg=cfg,
            cwd=Path(req["cwd"]),
            workspace=Path("/home/agent/workspace"),
            runner=runner,
            env=ctx_env,
            read_only=ident.role == "reader",
            only_issue=only,
        )
        try:
            verdict = guard.evaluate("gh", argv2, ctx)
        except Exception as exc:  # fail closed
            verdict = guard.Verdict(False, f"guard error, failing closed: {type(exc).__name__}")
        if not verdict.allowed:
            shown = (
                verdict.mode
                if verdict.repo or verdict.mode in ("held", "read-only")
                else (cfg.autonomy.mode)
            )
            return _denied(ident.name, argv, verdict.reason, shown, verdict.repo)
        extra: dict[str, str] = {}
        default_repo, _ = guard._default_repo(ctx)
        if default_repo:
            extra["GH_REPO"] = default_repo
        proc = gh_run([guard.REAL["gh"], *argv2], extra, str(tmpdir))
        _log(
            "allowed",
            {
                "agent": ident.name,
                "command": command_label(argv),
                **guard.gh_call_kind(argv2),
                "repo": verdict.repo or default_repo,
                "mode": verdict.mode if verdict.repo else None,
                "exit": proc.returncode,
            },
        )
        stdout = _redact(proc.stdout or "")[: protocol.MAX_STDOUT_CHARS]
        stderr = _redact(proc.stderr or "")[: protocol.MAX_STDERR_CHARS]
        return protocol.response(True, exit=proc.returncode, stdout=stdout, stderr=stderr)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def handle(
    raw: bytes,
    registry: Registry,
    load: Callable[[], Config] | None = None,
    gh_run: GhRun | None = None,
) -> dict:
    """One request (without the trailing newline) -> one response object."""
    gh_run = gh_run or _gh_run
    load = load or load_config
    try:
        req = protocol.decode(raw)
        _validate(req)
    except ProtocolError as exc:
        _log("denied", {"agent": None, "command": None, "reason": f"malformed: {exc}"[:200]})
        return protocol.response(False, exit=2, error=f"malformed request: {exc}")
    ident = registry.lookup(req["cap"])
    if ident is None:
        _log("denied", {"agent": None, "command": req["op"], "reason": "unknown capability"})
        return protocol.response(
            False,
            exit=protocol.DENIED_EXIT,
            error="unknown capability",
            stderr="spare-change broker: denied: unknown capability\n",
        )
    if req["op"] == "whoami":
        return protocol.response(True, data=ident.as_dict())
    if req["op"] == "info":
        return protocol.response(True, data={**ident.as_dict(), "token": expiry_info()})
    try:
        cfg = load()
    except ConfigError as exc:
        reason = f"config unavailable, failing closed ({exc})".replace("\n", " ")
        return _denied(ident.name, req["argv"], reason, "unknown")
    return handle_gh(req, ident, cfg, gh_run)


def _gh_run(argv: list[str], extra: dict | None, cwd: str | None) -> subprocess.CompletedProcess:
    return ghexec.direct_run(argv, extra_env=extra, cwd=cwd)


# --- token expiry ------------------------------------------------------------------


def _expiry_path() -> Path:
    return state_dir() / "token.json"


def parse_expiry(headers: str) -> datetime | None:
    m = _EXPIRY_HEADER.search(headers or "")
    if not m:
        return None
    raw = m.group(1).replace(" UTC", " +0000")
    for fmt in ("%Y-%m-%d %H:%M:%S %z", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(raw, fmt)
            return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
        except ValueError:
            continue
    d = re.match(r"(\d{4}-\d{2}-\d{2})", raw)
    return datetime.strptime(d.group(1), "%Y-%m-%d").replace(tzinfo=UTC) if d else None


def check_expiry(gh_run: GhRun | None = None, now: datetime | None = None) -> dict:
    """Read the token's expiry from GitHub's response header, store it, and
    emit token.expiring once per UTC day when fewer than 14 days remain."""
    gh_run = gh_run or _gh_run
    now = now or datetime.fromtimestamp(clock.now(), UTC)
    proc = gh_run([guard.REAL["gh"], "api", "-i", "user"], None, None)
    state = paths.read_json(_expiry_path(), {})
    state["checked_at"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    if proc.returncode != 0:
        state["error"] = _redact((proc.stderr or "").strip())[:200] or f"exit {proc.returncode}"
    else:
        head = (proc.stdout or "").split("\r\n\r\n", 1)[0].split("\n\n", 1)[0]
        exp = parse_expiry(head)
        state["error"] = None
        state["expires"] = exp.strftime("%Y-%m-%dT%H:%M:%SZ") if exp else None
        state["header_present"] = exp is not None
    info = _days(state, now)
    today = now.strftime("%Y-%m-%d")
    if (
        info.get("days_left") is not None
        and info["days_left"] < EXPIRING_DAYS
        and state.get("last_warned") != today
    ):
        events.emit(
            "token.expiring",
            {"expires": state["expires"][:10], "days_left": info["days_left"]},
            source="broker",
        )
        state["last_warned"] = today
    state_dir().mkdir(parents=True, exist_ok=True)
    paths.write_json(_expiry_path(), state)
    return info


def _days(state: dict, now: datetime) -> dict:
    out = {
        "expires": state.get("expires"),
        "checked_at": state.get("checked_at"),
        "error": state.get("error"),
        "days_left": None,
    }
    if state.get("expires"):
        exp = datetime.strptime(state["expires"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
        out["days_left"] = int((exp - now).total_seconds() // 86400)
    return out


def expiry_info(now: datetime | None = None) -> dict:
    return _days(
        paths.read_json(_expiry_path(), {}), now or datetime.fromtimestamp(clock.now(), UTC)
    )


# --- server ------------------------------------------------------------------------


class _Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        sock: socket.socket = self.request
        sock.settimeout(READ_TIMEOUT)
        try:
            raw = protocol.read_line(sock, protocol.MAX_REQUEST_BYTES)
            resp = handle(raw, self.server.registry)  # type: ignore[attr-defined]
        except protocol.TooLarge as exc:
            _log("denied", {"agent": None, "command": None, "reason": f"malformed: {exc}"})
            resp = protocol.response(False, exit=2, error=f"malformed request: {exc}")
        except (ProtocolError, OSError) as exc:
            resp = protocol.response(False, exit=2, error=f"malformed request: {exc}")
        except Exception as exc:  # never kill the server on one request
            resp = protocol.response(False, exit=1, error=f"broker error: {type(exc).__name__}")
        with contextlib.suppress(OSError):
            sock.sendall(protocol.fit_response(resp))


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, path: str, registry: Registry):
        self.registry = registry
        if os.path.exists(path):
            os.unlink(path)
        old = os.umask(0o077)
        try:
            super().__init__(path, _Handler)
        finally:
            os.umask(old)


def serve(socket_path: str | None = None) -> int:
    path = socket_path or os.environ.get(protocol.SOCKET_ENV) or protocol.DEFAULT_SOCKET
    if not ghexec.is_broker():
        print("spare-change broker serve: needs SPARE_CHANGE_ROLE=broker", file=sys.stderr)
        return 2
    token = tokens.read_secret(tokens.GH_TOKEN)
    print(
        f"timestamp={events.now_iso()} broker starting socket={path}"
        f" GH_TOKEN={tokens.source(tokens.GH_TOKEN)}",
        flush=True,
    )
    if not token:
        print("broker: warning: no GitHub token; gh calls will be unauthenticated", flush=True)
    registry = Registry()
    cap_file = Path(os.environ.get(protocol.DISPATCHER_CAP_ENV) or protocol.DEFAULT_DISPATCHER_CAP)
    ensure_dispatcher_cap(registry, cap_file)
    server = Server(path, registry)
    stop = threading.Event()

    def expiry_loop() -> None:
        while not stop.is_set():
            try:
                info = check_expiry()
                print(
                    f"timestamp={events.now_iso()} broker token expires="
                    f"{(info.get('expires') or 'unknown')[:10]} days_left={info.get('days_left')}"
                    f" error={'yes' if info.get('error') else 'no'}",
                    flush=True,
                )
            except Exception as exc:
                print(f"broker: expiry check failed: {type(exc).__name__}", flush=True)
            stop.wait(EXPIRY_CHECK_SECONDS)

    def on_signal(_signum, _frame):
        stop.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    threading.Thread(target=expiry_loop, daemon=True).start()
    events.emit("broker.started", {}, source="broker")
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        with contextlib.suppress(OSError):
            os.unlink(path)
    print(f"timestamp={events.now_iso()} broker stopped", flush=True)
    return 0
