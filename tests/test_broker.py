"""GitHub broker: protocol, capabilities, policy evaluated broker-side, the
client wrapper, size limits and token expiry. gh is faked throughout."""

from __future__ import annotations

import io
import json
import socket
import subprocess
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest

from spare_change import agent, broker, client, guard, protocol
from spare_change.config import parse_config
from spare_change.guard import TRIAGE_MARKER

# Broker, guard and task code stamps events and dates with the entry-point
# clock (spare_change.clock.now); a fixed time is injected for every test.
pytestmark = pytest.mark.usefixtures("fixed_clock")

CFG = parse_config(
    {
        "autonomy": {"mode": "comment"},
        "repos": [
            {"name": "o/c", "mode": "comment"},
            {"name": "o/t", "mode": "triage", "max_mode": "triage"},
        ],
    }
)


@pytest.fixture(autouse=True)
def broker_state(tmp_path, monkeypatch):
    monkeypatch.setenv(broker.STATE_ENV, str(tmp_path / "broker"))
    monkeypatch.setenv("SPARE_CHANGE_ROLE", "broker")
    return tmp_path / "broker"


class FakeGh:
    """Answers gh calls the broker makes; records them."""

    def __init__(self, login="me", comments=None):
        self.calls: list[tuple[list[str], dict | None]] = []
        self.login = login
        self.comments = comments or {}
        self.files_seen: dict[str, str] = {}

    def __call__(self, argv, extra=None, cwd=None):
        self.calls.append((list(argv), extra))
        for a in argv:
            p = a.split("=@", 1)[-1]
            if p.startswith("/") and Path(p).is_file():
                self.files_seen[a] = Path(p).read_text()
        args = argv[1:]
        out = "ran\n"
        if args[:2] == ["api", "user"]:
            out = f"{self.login}\n"
        elif args[:1] == ["api"] and "/issues/comments/" in args[1]:
            cid = int(args[1].rsplit("/", 1)[1])
            if cid in self.comments and "PATCH" not in args:
                return subprocess.CompletedProcess(argv, 0, json.dumps(self.comments[cid]), "")
        elif args[:1] == ["api"] and "/issues/" in args[1] and args[1].count("/") == 4:
            out = json.dumps({"number": int(args[1].rsplit("/", 1)[1])})
        return subprocess.CompletedProcess(argv, 0, out, "")


def req(cap, argv, cwd="/home/agent/workspace", remotes=None, files=None, env=None, **extra):
    r = {
        "v": 1,
        "op": "gh",
        "cap": cap,
        "argv": argv,
        "cwd": cwd,
        "remotes": remotes or [],
        "env": env or {},
        "files": files or {},
    }
    r.update(extra)
    return json.dumps(r).encode()


def handle(raw, reg, gh=None):
    return broker.handle(raw, reg, load=lambda: CFG, gh_run=gh or FakeGh())


# --- registry ----------------------------------------------------------------------


def test_registry_stores_hashes_only(broker_state):
    reg = broker.Registry()
    cap = reg.register("sc-a", hold=True, one_issue="o/c#2")
    assert cap.startswith(protocol.CAP_PREFIX)
    text = (broker_state / "registry.json").read_text()
    assert cap not in text and broker._hash(cap) in text
    assert (broker_state / "registry.json").stat().st_mode & 0o077 == 0
    ident = reg.lookup(cap)
    assert ident == broker.Identity("sc-a", "agent", True, "o/c#2")


def test_register_replaces_and_revoke():
    reg = broker.Registry()
    old = reg.register("sc-a")
    new = reg.register("sc-a", hold=True)
    assert reg.lookup(old) is None
    assert reg.lookup(new).hold
    assert reg.revoke("sc-a") and reg.lookup(new) is None
    assert not reg.revoke("sc-a")


def test_lookup_rejects_garbage():
    reg = broker.Registry()
    reg.register("sc-a")
    for cap in ("", "x", protocol.CAP_PREFIX + "nope", 5, None):
        assert reg.lookup(cap) is None


def test_dispatcher_cap_is_reader_and_stable(tmp_path):
    reg = broker.Registry()
    path = tmp_path / "sock" / "dispatcher.cap"
    broker.ensure_dispatcher_cap(reg, path)
    cap = path.read_text().strip()
    assert reg.lookup(cap).role == "reader"
    broker.ensure_dispatcher_cap(reg, path)
    assert path.read_text().strip() == cap


# --- protocol: malformed, unknown capability, whoami --------------------------------


@pytest.mark.parametrize(
    "raw,fragment",
    [
        (b"not json", "not JSON"),
        (b"[1,2]", "not a JSON object"),
        (json.dumps({"v": 2, "op": "gh", "cap": "x"}).encode(), "version"),
        (json.dumps({"v": 1, "op": "rm", "cap": "x"}).encode(), "unknown op"),
        (json.dumps({"v": 1, "op": "whoami", "cap": "x", "hold": False}).encode(), "unknown"),
        (req("x", "issue list"), "argv must be a list"),
        (req("x", ["issue", "list"], cwd="relative"), "absolute"),
        (req("x", ["issue", "list"], env={"GH_TOKEN": "x"}), "env may only carry"),
        (req("x", ["issue", "list"], remotes=[["origin"]]), "remotes"),
    ],
)
def test_malformed_requests(raw, fragment, events_lines):
    resp = handle(raw, broker.Registry())
    assert not resp["ok"] and fragment in resp["error"]
    assert events_lines()[-1]["type"] == "broker.denied"


def test_unknown_capability_denied(events_lines):
    gh = FakeGh()
    resp = handle(req(protocol.CAP_PREFIX + "forged", ["issue", "list"]), broker.Registry(), gh)
    assert not resp["ok"] and resp["exit"] == protocol.DENIED_EXIT
    assert "unknown capability" in resp["error"]
    assert gh.calls == []
    assert events_lines()[-1]["data"]["reason"] == "unknown capability"


def test_whoami_comes_from_registry_not_client():
    reg = broker.Registry()
    cap = reg.register("sc-a", hold=True, one_issue="o/c#2")
    resp = handle(json.dumps({"v": 1, "op": "whoami", "cap": cap}).encode(), reg)
    assert resp["data"] == {"name": "sc-a", "role": "agent", "hold": True, "one_issue": "o/c#2"}


# --- policy in the broker -----------------------------------------------------------


def test_read_allowed_and_repo_from_client_remotes(events_lines):
    reg = broker.Registry()
    cap = reg.register("sc-a")
    gh = FakeGh()
    resp = handle(
        req(cap, ["issue", "view", "2"], remotes=[["origin", "https://github.com/o/c.git"]]),
        reg,
        gh,
    )
    assert resp["ok"] and resp["exit"] == 0 and resp["stdout"] == "ran\n"
    argv, extra = gh.calls[-1]
    assert argv == [guard.REAL["gh"], "issue", "view", "2"]
    assert extra == {"GH_REPO": "o/c"}
    ev = events_lines()[-1]
    assert ev["type"] == "broker.allowed"
    assert ev["data"]["agent"] == "sc-a" and ev["data"]["command"] == "gh issue view"


def test_hold_is_enforced_by_broker(events_lines):
    reg = broker.Registry()
    cap = reg.register("sc-held", hold=True)
    gh = FakeGh()
    resp = handle(
        req(cap, ["issue", "comment", "2", "-R", "o/c", "-b", "secret body text"]), reg, gh
    )
    assert not resp["ok"] and resp["exit"] == protocol.DENIED_EXIT
    assert "held for owner review" in resp["stderr"]
    assert gh.calls == []
    ev = events_lines()[-1]
    assert ev["type"] == "broker.denied" and ev["data"]["agent"] == "sc-held"
    assert "secret body text" not in json.dumps(ev)


def test_client_cannot_claim_unheld(events_lines):
    """The request has no hold field; extra fields are rejected outright."""
    reg = broker.Registry()
    cap = reg.register("sc-held", hold=True)
    raw = req(cap, ["issue", "comment", "2", "-R", "o/c", "-b", "x"], hold=False)
    assert "unknown fields" in handle(raw, reg)["error"]


def test_unheld_agent_may_comment_in_comment_mode():
    reg = broker.Registry()
    cap = reg.register("sc-a")
    gh = FakeGh()
    resp = handle(req(cap, ["issue", "comment", "2", "-R", "o/c", "-b", "x"]), reg, gh)
    assert resp["ok"], resp
    assert gh.calls[-1][0][1:3] == ["issue", "comment"]


def test_reader_identity_is_read_only():
    reg = broker.Registry()
    path = Path(broker.state_dir()) / "d.cap"
    broker.ensure_dispatcher_cap(reg, path)
    cap = path.read_text().strip()
    gh = FakeGh()
    assert handle(req(cap, ["issue", "list", "-R", "o/c"]), reg, gh)["ok"]
    resp = handle(req(cap, ["issue", "comment", "2", "-R", "o/c", "-b", "x"]), reg, gh)
    assert not resp["ok"] and "read-only" in resp["stderr"]


def test_one_issue_target_enforced():
    reg = broker.Registry()
    cap = reg.register("sc-one", one_issue="o/c#2")
    gh = FakeGh()
    ok = handle(req(cap, ["issue", "comment", "2", "-R", "o/c", "-b", "x"]), reg, gh)
    assert ok["ok"], ok
    other = handle(req(cap, ["issue", "comment", "3", "-R", "o/c", "-b", "x"]), reg, gh)
    assert not other["ok"] and "only to o/c#2" in other["stderr"]
    api = handle(req(cap, ["api", "repos/o/c/issues/3/comments", "-f", "body=x"]), reg, gh)
    assert not api["ok"] and "only to o/c#2" in api["stderr"]


def test_triage_repo_write_denied():
    reg = broker.Registry()
    cap = reg.register("sc-a")
    resp = handle(req(cap, ["issue", "comment", "5", "-R", "o/t", "-b", "x"]), reg)
    assert not resp["ok"] and "needs mode comment" in resp["stderr"]


def test_body_file_is_sent_and_rewritten():
    reg = broker.Registry()
    cap = reg.register("sc-a")
    gh = FakeGh(
        comments={
            9: {
                "user": {"login": "me"},
                "body": TRIAGE_MARKER + " old",
                "html_url": "https://github.com/o/c/issues/2#issuecomment-9",
            }
        }
    )
    argv = ["api", "-X", "PATCH", "repos/o/c/issues/comments/9", "-F", "body=@draft.md"]
    resp = handle(req(cap, argv, files={"draft.md": TRIAGE_MARKER + "\nnew"}), reg, gh)
    assert resp["ok"], resp
    final = gh.calls[-1][0]
    body_arg = final[final.index("-F") + 1]
    assert body_arg.startswith("body=@") and body_arg != "body=@draft.md"
    assert gh.files_seen[body_arg] == TRIAGE_MARKER + "\nnew"
    assert not Path(body_arg[len("body=@") :]).exists()  # temp dir removed


def test_body_without_marker_denied_from_sent_file():
    reg = broker.Registry()
    cap = reg.register("sc-a")
    gh = FakeGh(
        comments={
            9: {
                "user": {"login": "me"},
                "body": TRIAGE_MARKER,
                "html_url": "https://github.com/o/c/issues/2#issuecomment-9",
            }
        }
    )
    argv = ["api", "-X", "PATCH", "repos/o/c/issues/comments/9", "-F", "body=@d.md"]
    resp = handle(req(cap, argv, files={"d.md": "no marker"}), reg, gh)
    assert not resp["ok"] and "keep the spare-change triage marker" in resp["stderr"]


def test_missing_file_denied():
    reg = broker.Registry()
    cap = reg.register("sc-a")
    resp = handle(req(cap, ["issue", "comment", "2", "-R", "o/c", "-F", "x.md"]), reg)
    assert not resp["ok"] and "was not sent" in resp["stderr"]


@pytest.mark.parametrize(
    "argv,fragment",
    [
        (["repo", "clone", "o/c"], "plain https git clone"),
        (["api", "-F", "x=@/run/secrets/spare-change-gh-token", "user"], "secret or state"),
        (["auth", "status", "--show-token"], "printing tokens"),
        (["auth", "token"], "printing tokens"),
        (["api", "https://example.com/x"], "only api.github.com"),
        (["api", "--hostname", "evil.example", "user"], "only api.github.com"),
    ],
)
def test_broker_specific_denials(argv, fragment):
    reg = broker.Registry()
    cap = reg.register("sc-a")
    files = {"/run/secrets/spare-change-gh-token": "x"} if "x=@" in " ".join(argv) else None
    resp = handle(req(cap, argv, files=files), reg)
    assert not resp["ok"] and fragment in resp["stderr"], resp


def test_output_is_redacted(monkeypatch):
    reg = broker.Registry()
    cap = reg.register("sc-a")
    leaked = "ghp_" + "a" * 36

    def gh(argv, extra=None, cwd=None):
        return subprocess.CompletedProcess(argv, 0, f"token {leaked}\n", "")

    resp = handle(req(cap, ["issue", "list", "-R", "o/c"]), reg, gh)
    assert leaked not in resp["stdout"] and "[REDACTED]" in resp["stdout"]


def test_file_size_limit():
    reg = broker.Registry()
    cap = reg.register("sc-a")
    big = "x" * (protocol.MAX_FILE_BYTES + 1)
    raw = req(cap, ["issue", "comment", "2", "-R", "o/c", "-F", "b.md"], files={"b.md": big})
    resp = handle(raw, reg)
    assert not resp["ok"] and "exceeds" in resp["error"]


# --- socket server ------------------------------------------------------------------


@pytest.fixture
def server(tmp_path, monkeypatch):
    gh = FakeGh()
    monkeypatch.setattr(broker, "_gh_run", gh)
    monkeypatch.setattr(broker, "load_config", lambda: CFG)
    path = str(tmp_path / "b.sock")
    reg = broker.Registry()
    srv = broker.Server(path, reg)
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    yield path, reg, gh
    srv.shutdown()
    srv.server_close()


def _raw_exchange(path, data: bytes) -> dict:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(10)
    s.connect(path)
    try:
        s.sendall(data)
        s.shutdown(socket.SHUT_WR)
        return protocol.decode(protocol.read_line(s, protocol.MAX_RESPONSE_BYTES))
    finally:
        s.close()


def test_socket_round_trip_and_rejections(server):
    path, reg, _ = server
    cap = reg.register("sc-a")
    resp = client.send(
        {"v": 1, "op": "gh", "cap": cap, "argv": ["issue", "list", "-R", "o/c"], "cwd": "/"},
        path,
    )
    assert resp["ok"] and resp["stdout"] == "ran\n"
    assert _raw_exchange(path, b"{garbage\n")["error"].startswith("malformed")
    bad = {"v": 1, "op": "gh", "cap": protocol.CAP_PREFIX + "x", "argv": [], "cwd": "/"}
    assert _raw_exchange(path, protocol.encode(bad))["error"] == "unknown capability"
    assert Path(path).stat().st_mode & 0o077 == 0


def test_socket_request_size_limit(server):
    path, _, _ = server
    data = b"{" + b" " * (protocol.MAX_REQUEST_BYTES + 10) + b"}\n"
    resp = _raw_exchange(path, data)
    assert "exceeds" in resp["error"]


def test_client_refuses_oversize_request():
    big = {"v": 1, "x": "y" * (protocol.MAX_REQUEST_BYTES + 1)}
    with pytest.raises(client.ClientError, match="exceeds"):
        client.send(big, "/nonexistent.sock")


def test_response_fits_limit():
    resp = protocol.response(True, stdout="x" * (protocol.MAX_RESPONSE_BYTES + 100))
    assert len(protocol.fit_response(resp)) <= protocol.MAX_RESPONSE_BYTES


# --- client wrapper -----------------------------------------------------------------


def test_file_refs():
    refs = protocol.file_refs(["issue", "comment", "1", "-F", "a.md"])
    assert [(r.index, r.prefix, r.path) for r in refs] == [(4, "", "a.md")]
    refs = protocol.file_refs(["issue", "edit", "1", "--body-file=b.md", "-Fc.md"])
    assert [(r.prefix, r.path) for r in refs] == [("--body-file=", "b.md"), ("-F", "c.md")]
    refs = protocol.file_refs(["api", "x", "-F", "body=@d.md", "-F", "n=3", "--input", "e.json"])
    assert [(r.prefix, r.path) for r in refs] == [("body=@", "d.md"), ("", "e.json")]
    assert protocol.file_refs(["api", "x", "-f", "body=@not-a-file"]) == []


def test_collect_files_and_limits(tmp_path):
    (tmp_path / "a.md").write_text("hello")
    files = client.collect_files(["issue", "comment", "1", "-F", "a.md"], str(tmp_path))
    assert files == {"a.md": "hello"}
    files = client.collect_files(["issue", "comment", "1", "-F", "-"], str(tmp_path),
                                 io.StringIO("from stdin"))  # fmt: skip
    assert files == {"-": "from stdin"}
    (tmp_path / "big.md").write_text("x" * (protocol.MAX_FILE_BYTES + 1))
    with pytest.raises(client.ClientError, match="larger than"):
        client.collect_files(["issue", "comment", "1", "-F", "big.md"], str(tmp_path))
    with pytest.raises(client.ClientError, match="cannot read"):
        client.collect_files(["issue", "comment", "1", "-F", "missing.md"], str(tmp_path))


def test_build_request_only_passes_gh_repo(tmp_path):
    env = {"GH_REPO": "o/c", "GH_TOKEN": "nope", "SPARE_CHANGE_HOLD_WRITES": "0"}
    r = client.build_request(["issue", "list"], "cap", str(tmp_path), env=env)
    assert r["env"] == {"GH_REPO": "o/c"}
    assert set(r) <= protocol.REQUEST_FIELDS


def test_capability_falls_back_to_dispatcher_file(tmp_path):
    f = tmp_path / "d.cap"
    f.write_text("sccap_disp\n")
    assert client.capability({protocol.DISPATCHER_CAP_ENV: str(f)}) == "sccap_disp"
    assert client.capability(
        {protocol.CAP_ENV: "sccap_a", protocol.DISPATCHER_CAP_ENV: str(f)}
    ) == ("sccap_a")
    assert client.capability({protocol.DISPATCHER_CAP_ENV: str(tmp_path / "none")}) is None


def test_client_main_without_broker(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv(protocol.CAP_ENV, "sccap_x")
    monkeypatch.setenv(protocol.SOCKET_ENV, str(tmp_path / "missing.sock"))
    assert client.main(["issue", "list"]) == 2
    assert "cannot reach the GitHub broker" in capsys.readouterr().err


def test_client_main_relays_output(server, monkeypatch, capsys):
    path, reg, _ = server
    monkeypatch.setenv(protocol.CAP_ENV, reg.register("sc-a"))
    monkeypatch.setenv(protocol.SOCKET_ENV, path)
    assert client.main(["issue", "list", "-R", "o/c"]) == 0
    # The in-process broker's log line shares stdout here; gh's output comes last.
    assert capsys.readouterr().out.endswith("ran\n")
    assert client.main(["pr", "merge", "1", "-R", "o/c"]) == protocol.DENIED_EXIT
    assert "never allowed" in capsys.readouterr().err


def test_repo_clone_translates_to_https_git_clone():
    args, err = client.clone_args(["repo", "clone", "o/c", "/w/repos/o__c", "--", "--depth", "50"])
    assert err is None
    assert args == ["clone", "--depth", "50", "https://github.com/o/c.git", "/w/repos/o__c"]
    assert client.clone_args(["repo", "clone", "o/c", "-u", "up"])[1]
    assert client.clone_args(["repo", "clone"])[1]


# --- token expiry -------------------------------------------------------------------


HEADERS = (
    "HTTP/2.0 200 OK\r\nContent-Type: application/json\r\n"
    "Github-Authentication-Token-Expiration: 2027-01-10 12:00:00 -0600\r\n\r\n"
    '{"login": "me"}'
)


def test_parse_expiry():
    exp = broker.parse_expiry(HEADERS)
    assert exp.astimezone(UTC).strftime("%Y-%m-%d %H") == "2027-01-10 18"
    assert broker.parse_expiry("HTTP/2.0 200 OK\r\n\r\n") is None
    assert broker.parse_expiry("github-authentication-token-expiration: 2027-02-01 00:00:00 UTC")


def test_token_expiring_once_per_day(events_lines):
    def gh(argv, extra=None, cwd=None):
        return subprocess.CompletedProcess(argv, 0, HEADERS, "")

    now = datetime(2027, 1, 1, 12, tzinfo=UTC)
    info = broker.check_expiry(gh, now)
    assert info["days_left"] == 9
    broker.check_expiry(gh, now.replace(hour=18))
    broker.check_expiry(gh, datetime(2027, 1, 2, 1, tzinfo=UTC))
    warned = [e for e in events_lines() if e["type"] == "token.expiring"]
    assert len(warned) == 2
    assert warned[0]["data"] == {"expires": "2027-01-10", "days_left": 9}
    far = datetime(2026, 10, 1, tzinfo=UTC)
    assert broker.check_expiry(gh, far)["days_left"] > 14
    assert broker.expiry_info(now)["expires"].startswith("2027-01-10")


def test_info_op_reports_expiry():
    reg = broker.Registry()
    cap = reg.register("sc-a")

    def gh(argv, extra=None, cwd=None):
        return subprocess.CompletedProcess(argv, 0, HEADERS, "")

    broker.check_expiry(gh, datetime(2026, 12, 1, tzinfo=UTC))
    resp = handle(json.dumps({"v": 1, "op": "info", "cap": cap}).encode(), reg)
    assert resp["data"]["token"]["expires"].startswith("2027-01-10")


# --- agent create checks the capability ---------------------------------------------


def test_verify_capability(monkeypatch, make_config):
    from spare_change.config import load_config

    make_config(repos=[{"name": "o/c", "mode": "comment"}])
    cfg = load_config()
    monkeypatch.delenv(protocol.CAP_ENV, raising=False)
    with pytest.raises(client.ClientError, match="is unset"):
        agent.verify_capability(cfg, "sc-a", None, False)
    monkeypatch.setenv(protocol.CAP_ENV, "sccap_x")
    ident = {"name": "sc-a", "role": "agent", "hold": True, "one_issue": "o/c#2"}
    monkeypatch.setattr(client, "call", lambda op, cap=None: dict(ident))
    assert agent.verify_capability(cfg, "sc-a", "o/c#2", True)["name"] == "sc-a"
    with pytest.raises(client.ClientError, match="hold"):
        agent.verify_capability(cfg, "sc-a", "o/c#2", False)
    with pytest.raises(client.ClientError, match="one_issue"):
        agent.verify_capability(cfg, "sc-a", None, True)
    with pytest.raises(client.ClientError, match="registered name"):
        agent.verify_capability(cfg, "sc-b", "o/c#2", True)


def test_create_args_pass_capability_not_gh_token():
    env = {"CLAUDE_CODE_OAUTH_TOKEN": "x", "GH_TOKEN": "y", protocol.CAP_ENV: "sccap_z"}
    args = agent.create_args(CFG, env, "sc-a")
    passed = [args[i + 1] for i, a in enumerate(args) if a == "--pass-env"]
    assert "GH_TOKEN" not in passed
    assert protocol.CAP_ENV in passed and "CLAUDE_CODE_OAUTH_TOKEN" in passed
    assert "sccap_z" not in " ".join(args) and "y" not in args


def test_protect_env_files(tmp_path):
    d = tmp_path / ".mngr" / "agents" / "agent-1"
    d.mkdir(parents=True)
    (d / "env").write_text("X=1\n")
    (d / "env").chmod(0o644)
    agent.protect_env_files(tmp_path)
    assert (d / "env").stat().st_mode & 0o777 == 0o600


def test_task_post_refused_outside_broker(run_cli, make_config, monkeypatch):
    make_config(repos=[{"name": "o/c", "mode": "comment"}])
    monkeypatch.delenv("SPARE_CHANGE_ROLE")
    rc, _, err = run_cli("task", "post", "--repo", "o/c", "--issue", "2")
    assert rc == 2 and "broker container" in err


# --- method and write in broker events ----------------------------------------------


@pytest.mark.parametrize(
    "argv,kind",
    [
        (["api", "repos/o/c/issues/1", "--jq", ".body"], {"method": "GET", "write": False}),
        (
            ["api", "-X", "GET", "repos/o/c/issues", "-f", "state=open"],
            {"method": "GET", "write": False},
        ),
        (["api", "repos/o/c/issues/1/comments", "-f", "body=x"], {"method": "POST", "write": True}),
        (
            ["api", "repos/o/c/issues/1/comments", "--input", "f.json"],
            {"method": "POST", "write": True},
        ),
        (
            ["api", "--method=patch", "repos/o/c/issues/comments/9"],
            {"method": "PATCH", "write": True},
        ),
        (["api", "-XDELETE", "repos/o/c/labels/x"], {"method": "DELETE", "write": True}),
        (["api", "-X", "GET", "-X", "POST", "repos/o/c"], {"method": "POST", "write": True}),
        (["api", "repos/o/c", "-X"], {"method": "unknown", "write": True}),
        (["issue", "view", "2"], {"write": False}),
        (["issue", "comment", "2", "-b", "x"], {"write": True}),
        (["auth", "status"], {"write": False}),
        ([], {"write": False}),
    ],
)
def test_gh_call_kind(argv, kind):
    assert guard.gh_call_kind(argv) == kind


def test_allowed_api_event_has_method(events_lines):
    reg = broker.Registry()
    cap = reg.register("sc-held", hold=True)
    resp = handle(req(cap, ["api", "repos/o/c/issues/1", "--jq", ".body"]), reg, FakeGh())
    assert resp["ok"], resp
    ev = events_lines()[-1]
    assert ev["type"] == "broker.allowed"
    assert ev["data"]["method"] == "GET" and ev["data"]["write"] is False


def test_denied_api_event_has_method(events_lines):
    reg = broker.Registry()
    cap = reg.register("sc-held", hold=True)
    gh = FakeGh()
    argv = ["api", "-X", "PATCH", "repos/o/c/issues/comments/9", "-f", "body=secret text"]
    resp = handle(req(cap, argv), reg, gh)
    assert not resp["ok"] and gh.calls == []
    ev = events_lines()[-1]
    assert ev["type"] == "broker.denied"
    assert ev["data"]["method"] == "PATCH" and ev["data"]["write"] is True
    assert "secret text" not in json.dumps(ev)


def test_non_api_events_have_write_only(events_lines):
    reg = broker.Registry()
    cap = reg.register("sc-held", hold=True)
    handle(req(cap, ["issue", "view", "2", "-R", "o/c"]), reg, FakeGh())
    ev = events_lines()[-1]
    assert ev["data"]["write"] is False and "method" not in ev["data"]
    handle(req(cap, ["issue", "comment", "2", "-R", "o/c", "-b", "x"]), reg, FakeGh())
    ev = events_lines()[-1]
    assert ev["type"] == "broker.denied"
    assert ev["data"]["write"] is True and "method" not in ev["data"]


# --- fail closed ---------------------------------------------------------------------


def test_config_error_fails_closed(events_lines):
    reg = broker.Registry()
    cap = reg.register("sc-a")
    gh = FakeGh()

    def broken():
        raise broker.ConfigError("config.toml: bad\nline")

    raw = req(cap, ["issue", "comment", "2", "-R", "o/c", "-b", "x"])
    resp = broker.handle(raw, reg, load=broken, gh_run=gh)
    assert not resp["ok"] and resp["exit"] == protocol.DENIED_EXIT
    assert resp["error"] == "denied"
    assert (
        "(mode unknown): config unavailable, failing closed (config.toml: bad line)"
        in (resp["stderr"])
    )
    assert gh.calls == []
    ev = events_lines()[-1]
    assert ev["type"] == "broker.denied" and ev["data"]["agent"] == "sc-a"
    assert ev["data"]["reason"].startswith("config unavailable, failing closed")


def test_config_error_denies_reads_too():
    reg = broker.Registry()
    cap = reg.register("sc-a")
    gh = FakeGh()

    def broken():
        raise broker.ConfigError("missing")

    resp = broker.handle(req(cap, ["issue", "list", "-R", "o/c"]), reg, load=broken, gh_run=gh)
    assert not resp["ok"] and resp["exit"] == protocol.DENIED_EXIT
    assert gh.calls == []


@pytest.mark.parametrize(
    "argv", [["issue", "list", "-R", "o/c"], ["issue", "comment", "2", "-b", "x"]]
)
def test_guard_exception_fails_closed(monkeypatch, events_lines, argv):
    reg = broker.Registry()
    cap = reg.register("sc-a")
    gh = FakeGh()

    def boom(tool, args, ctx):
        raise RuntimeError("detail that is not shown")

    monkeypatch.setattr(guard, "evaluate", boom)
    resp = handle(req(cap, argv), reg, gh)
    assert not resp["ok"] and resp["exit"] == protocol.DENIED_EXIT
    assert "guard error, failing closed: RuntimeError." in resp["stderr"]
    assert "detail that is not shown" not in resp["stderr"]
    assert gh.calls == []
    ev = events_lines()[-1]
    assert ev["type"] == "broker.denied"
    assert ev["data"]["reason"] == "guard error, failing closed: RuntimeError"


def _gh_req(**fields) -> bytes:
    r = {"v": 1, "op": "gh", "cap": "x", "argv": ["issue", "list"], "cwd": "/w"}
    r.update(fields)
    return json.dumps(r).encode()


@pytest.mark.parametrize(
    "raw,fragment",
    [
        (_gh_req(cap=5), "cap must be a string"),
        (_gh_req(cap=None), "cap must be a string"),
        (json.dumps({"v": 1, "op": "whoami"}).encode(), "cap must be a string"),
        (_gh_req(argv=["x"] * (protocol.MAX_ARGS + 1)), "argv is too large"),
        (_gh_req(argv=["x" * (protocol.MAX_ARGV_BYTES + 1)]), "argv is too large"),
        (_gh_req(argv=["issue", "li\x00st"]), "argv contains NUL"),
        (_gh_req(argv=["issue", 5]), "argv must be a list of strings"),
        (_gh_req(cwd="/" + "x" * 4096), "cwd must be an absolute path"),
        (_gh_req(cwd=None), "cwd must be an absolute path"),
        (_gh_req(remotes=[["o", "u"]] * (protocol.MAX_REMOTES + 1)), "remotes"),
        (_gh_req(remotes={"origin": "u"}), "remotes"),
        (_gh_req(remotes=[["o", 5]]), "remotes"),
        (_gh_req(env=["GH_REPO"]), "env may only carry"),
        (_gh_req(env={"GH_REPO": 5}), "env may only carry"),
        (_gh_req(files=["a"]), "files must be an object"),
        (_gh_req(files={str(i): "" for i in range(protocol.MAX_FILES + 1)}), "few entries"),
        (_gh_req(files={"a": 5}), "files must map paths to strings"),
        (_gh_req(files={"a": "x" * (protocol.MAX_FILE_BYTES + 1)}), "exceeds"),
        (
            _gh_req(files={str(i): "x" * protocol.MAX_FILE_BYTES for i in range(3)}),
            f"files exceed {protocol.MAX_FILES_BYTES} bytes",
        ),
    ],
)
def test_validation_rejects(raw, fragment, events_lines):
    gh = FakeGh()
    resp = broker.handle(raw, broker.Registry(), load=lambda: CFG, gh_run=gh)
    assert not resp["ok"] and resp["exit"] == 2
    assert resp["error"].startswith("malformed request: ") and fragment in resp["error"]
    assert gh.calls == []
    assert events_lines()[-1]["type"] == "broker.denied"


@pytest.mark.parametrize(
    "fields",
    [
        {"argv": ["x"] * protocol.MAX_ARGS},
        {"argv": ["x" * protocol.MAX_ARGV_BYTES]},
        {"cwd": "/" + "x" * 4095},
        {"remotes": [["o", "u"]] * protocol.MAX_REMOTES},
        {"files": {str(i): "" for i in range(protocol.MAX_FILES)}},
        {"files": {"a": "x" * protocol.MAX_FILE_BYTES, "b": "x" * protocol.MAX_FILE_BYTES}},
    ],
)
def test_validation_limits_are_inclusive(fields):
    """At exactly each limit the request is valid (it fails later on the cap)."""
    resp = broker.handle(_gh_req(**fields), broker.Registry(), load=lambda: CFG, gh_run=FakeGh())
    assert resp["error"] == "unknown capability"


def test_literal_token_value_redacted(tmp_path, monkeypatch, events_lines):
    """The token from the secret file is redacted even when no pattern matches it."""
    token = "plainTOK"  # 8 characters, no ghp_ prefix: only the literal match catches it
    secret = tmp_path / "gh-token"
    secret.write_text(token + "\n")
    monkeypatch.setenv("GH_TOKEN_FILE", str(secret))
    monkeypatch.delenv("GH_TOKEN", raising=False)
    reg = broker.Registry()
    cap = reg.register("sc-a")

    def gh(argv, extra=None, cwd=None):
        return subprocess.CompletedProcess(argv, 1, f"out {token} end\n", f"err {token}\n")

    resp = handle(req(cap, ["issue", "list", "-R", "o/c"]), reg, gh)
    assert resp["stdout"] == "out [REDACTED] end\n"
    assert resp["stderr"] == "err [REDACTED]\n"
    # A denial reason that names the token is redacted in the response and the log.
    resp = handle(req(cap, ["issue", "comment", f"x{token}", "-R", "o/c", "-b", "y"]), reg, gh)
    assert not resp["ok"]
    assert token not in json.dumps(events_lines()[-1])
    assert token not in resp["stderr"].split("):", 1)[1]


def test_short_token_value_not_used_for_redaction(tmp_path, monkeypatch):
    """A value under 8 characters would redact ordinary words; it is ignored."""
    secret = tmp_path / "gh-token"
    secret.write_text("issue7\n")
    monkeypatch.setenv("GH_TOKEN_FILE", str(secret))
    assert broker._redact("issue7 list") == "issue7 list"
    secret.write_text("issue78x\n")
    assert broker._redact("issue78x list") == "[REDACTED] list"
