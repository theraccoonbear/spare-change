from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from spare_change import guard
from spare_change.config import parse_config
from spare_change.guard import Context, check_gh, check_git, evaluate

# Broker, guard and task code stamps events and dates with the entry-point
# clock (spare_change.clock.now); a fixed time is injected for every test.
pytestmark = pytest.mark.usefixtures("fixed_clock")

REPOS = [
    {"name": "o/triage-only", "mode": "triage", "max_mode": "triage"},
    {"name": "o/commenty", "mode": "comment"},
    {"name": "o/drafty", "mode": "draft-pr"},
]


class FakeRunner:
    """Answers the guard's own gh/git queries."""

    def __init__(
        self,
        remote="https://github.com/o/drafty.git",
        head="origin/main",
        prs=None,
        pull_numbers=(),
        comments=None,
        remotes=None,
        login="me",
        labels=("bug", "docs", "question", "enhancement", "agent-ok"),
    ):
        self.remote = remote
        self.head = head
        self.prs = prs or {}
        self.pull_numbers = set(pull_numbers)
        self.comments = comments or {}
        self.remotes = remotes
        self.login = login
        self.labels = list(labels)
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        self.calls.append(argv)
        out, rc = "", 0
        if argv[0] == guard.REAL["git"] and "get-url" in argv:
            out, rc = (self.remote, 0) if self.remote else ("", 2)
        elif argv[0] == guard.REAL["git"] and argv[-2:] == ["remote", "-v"]:
            remotes = self.remotes if self.remotes is not None else [("origin", self.remote)]
            remotes = [(n, u) for n, u in remotes if u]
            out = "".join(f"{n}\t{u} (fetch)\n{n}\t{u} (push)\n" for n, u in remotes)
            rc = 0 if self.remote is not None or self.remotes is not None else 128
        elif argv[0] == guard.REAL["gh"] and argv[1] == "api" and "/comments/" in argv[2]:
            cid = int(argv[2].rsplit("/", 1)[1])
            out, rc = (json.dumps(self.comments[cid]), 0) if cid in self.comments else ("", 1)
        elif argv[0] == guard.REAL["gh"] and argv[1] == "api" and "/issues/" in argv[2]:
            n = int(argv[2].rsplit("/", 1)[1])
            data = {"number": n}
            if n in self.pull_numbers:
                data["pull_request"] = {"url": "x"}
            out = json.dumps(data)
        elif argv[0] == guard.REAL["git"] and "symbolic-ref" in argv:
            out, rc = (self.head, 0) if self.head else ("", 1)
        elif argv[0] == guard.REAL["gh"] and argv[1:3] == ["pr", "list"]:
            repo = argv[argv.index("-R") + 1]
            kind = "today" if "--search" in argv else "open"
            out = json.dumps(self.prs.get((repo, kind), []))
        elif argv[0] == guard.REAL["gh"] and argv[1:3] == ["pr", "view"]:
            out = json.dumps(self.prs.get("view", {}))
        elif argv[0] == guard.REAL["gh"] and argv[1:3] == ["api", "user"]:
            out = f"{self.login}\n"
        elif argv[0] == guard.REAL["gh"] and argv[1:3] == ["label", "list"]:
            out = json.dumps([{"name": n} for n in self.labels])
        return subprocess.CompletedProcess(argv, rc, out, "")


def ctx(mode="triage", tmp_path=None, cwd=None, runner=None, repos=None, env=None, cfg=None):
    repos = repos or REPOS
    cfg = cfg or parse_config({"autonomy": {"mode": mode}, "repos": repos})
    ws = (tmp_path or Path("/nonexistent")) / "workspace"
    return Context(
        cfg=cfg,
        cwd=cwd or ws / "repos" / "o__drafty",
        workspace=ws,
        runner=runner or FakeRunner(),
        today="2026-12-04",
        env=env or {},
    )


TRIAGE_GH_ALLOWED = [
    "issue list -R theraccoonbear/exprforge --limit 1",
    "issue view 12 -R o/drafty --comments",
    "repo view o/drafty",
    "repo clone o/drafty /x",
    "pr list -R o/drafty",
    "pr view 3",
    "label list -R o/drafty",
    "auth status",
    "api repos/o/drafty/issues",
    "api -X GET repos/o/drafty/labels",
    "api --method=get repos/o/drafty/labels --paginate",
    "--version",
]

TRIAGE_GH_DENIED = [
    ("pr create --title x --body y", "needs mode draft-pr"),
    ("pr create --draft --title x --body y -R o/drafty", "needs mode draft-pr"),
    ("issue comment 1 --body hi -R o/drafty", "needs mode comment"),
    ("issue edit 1 --add-label bug -R o/drafty", "needs mode comment"),
    ("issue close 1 -c x -R o/drafty", "needs mode comment"),
    ("label create foo -R o/drafty", "creating labels is never allowed"),
    ("label clone o/commenty -R o/drafty", "copying labels between repos is never allowed"),
    ("pr merge 1", "merging (including --auto) is never allowed"),
    ("pr merge 1 --auto --squash", "never allowed"),
    ("pr ready 1", "marking a PR ready"),
    ("auth token", "printing tokens"),
    ("api -X POST repos/o/drafty/issues", "not on the allow list for writes"),
    ("api repos/o/drafty/issues -f title=x", "POST repos/o/drafty/issues is not on"),
    ("api --input body.json repos/o/drafty/issues", "POST repos/o/drafty/issues is not on"),
    ("api -X POST repos/o/drafty/issues/1/comments -f body=x", "needs mode comment"),
    ("api graphql -f query=x", "graphql"),
    ("repo delete o/drafty --yes", "never allowed"),
    ("secret set X", "never allowed"),
    ("gist create f", "not on the allow list"),
]


@pytest.mark.parametrize("cmd", TRIAGE_GH_ALLOWED)
def test_triage_gh_allowed(cmd):
    v = check_gh(cmd.split(), ctx())
    assert v.allowed, v.reason


@pytest.mark.parametrize("cmd,fragment", TRIAGE_GH_DENIED)
def test_triage_gh_denied(cmd, fragment):
    v = check_gh(cmd.split(), ctx())
    assert not v.allowed
    assert fragment in v.reason


def test_triage_git(tmp_path):
    ws = tmp_path / "workspace"
    (ws / "repos" / "o__drafty").mkdir(parents=True)
    c = ctx(tmp_path=tmp_path)
    ok = [
        "status",
        "log --oneline -5",
        "diff HEAD~1",
        "show HEAD",
        "fetch origin",
        "pull --ff-only",
        "checkout -b local-notes",
        "branch -a",
        "rev-parse --show-toplevel",
        "config --get remote.origin.url",
        "remote -v",
        "--version",
        f"clone https://github.com/o/drafty {ws}/repos/o__drafty2",
        f"-C {ws}/repos/o__drafty status",
        "-c core.askPass= -c protocol.ext.allow=never status --porcelain",
    ]
    for cmd in ok:
        v = check_git(cmd.split(), c)
        assert v.allowed, (cmd, v.reason)


@pytest.mark.parametrize(
    "cmd,fragment",
    [
        ("push", "git push is not supported"),
        ("push origin feature", "no Git credentials"),
        ("config user.name x", "may only read"),
        ("-c core.sshCommand=evil fetch", "-c core.sshCommand is not allowed"),
        ("-c alias.x=!sh status", "is not allowed"),
        ("--git-dir=/tmp/x status", "not allowed"),
        ("send-email x", "not allowed"),
        ("daemon", "not allowed"),
        ("clone --upload-pack=evil https://github.com/o/r", "--upload-pack"),
        ("clone -u evil https://github.com/o/r", "-u"),
        ("clone --template=/x https://github.com/o/r", "--template"),
        ("clone --config core.fsmonitor=evil https://github.com/o/r", "--config core.fsmonitor"),
        ("fetch --upload-pack=evil origin", "--upload-pack"),
        ("ls-remote --upload-pack evil origin", "--upload-pack"),
        ("archive --remote=x --exec=evil HEAD", "--exec"),
    ],
)
def test_triage_git_denied(tmp_path, cmd, fragment):
    (tmp_path / "workspace" / "repos" / "o__drafty").mkdir(parents=True)
    v = check_git(cmd.split(), ctx(tmp_path=tmp_path))
    assert not v.allowed
    assert fragment in v.reason


def test_git_local_ops_allowed_anywhere_without_credentials(tmp_path):
    """No credentials: local operations and clones are allowed in any mode and
    any directory; only network writes and config execution are denied."""
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    c = ctx(tmp_path=tmp_path, cwd=outside)
    for cmd in (
        "checkout main",
        "branch x",
        "fetch",
        "clone https://github.com/o/r",
        "commit -m x",
        "add .",
        "remote add other https://github.com/o/r",
        "filter-branch",
    ):
        v = check_git(cmd.split(), c)
        assert v.allowed, (cmd, v.reason)


# --- comment mode: see test_guard_modes.py ------------------------------------


# --- draft-pr mode ---------------------------------------------------------------


def test_draft_pr_requires_draft():
    c = ctx(mode="draft-pr")
    v = check_gh(["pr", "create", "--title", "x", "--body", "y", "-R", "o/drafty"], c)
    assert not v.allowed
    assert "requires --draft" in v.reason
    assert check_gh(
        ["pr", "create", "--draft", "--title", "x", "--body", "y", "-R", "o/drafty"], c
    ).allowed
    assert check_gh(
        ["pr", "create", "-d", "--title", "x", "--body", "y", "-R", "o/drafty"], c
    ).allowed


def test_draft_pr_repo_mode_limits():
    c = ctx(mode="draft-pr")
    v = check_gh(["pr", "create", "--draft", "--title", "x", "-R", "o/commenty"], c)
    assert not v.allowed
    assert "effective mode for o/commenty is comment" in v.reason


def test_draft_pr_open_limit():
    prs = {("o/drafty", "open"): [{"number": n, "isDraft": True} for n in (1, 2, 3)]}
    c = ctx(mode="draft-pr", runner=FakeRunner(prs=prs))
    v = check_gh(["pr", "create", "--draft", "--title", "x", "-R", "o/drafty"], c)
    assert not v.allowed
    assert "max_open_draft_prs = 3" in v.reason


def test_draft_pr_daily_limit():
    prs = {("o/commenty", "today"): [{"number": 1}], ("o/drafty", "today"): [{"number": 2}]}
    runner = FakeRunner(prs=prs)
    c = ctx(mode="draft-pr", runner=runner)
    v = check_gh(["pr", "create", "--draft", "--title", "x", "-R", "o/drafty"], c)
    assert not v.allowed
    assert "max_new_prs_per_day = 2" in v.reason
    searches = [a for a in runner.calls if "--search" in a]
    assert all("created:>=2026-12-04" in a for a in searches)


@pytest.mark.parametrize(
    "view,allowed",
    [
        ({"isDraft": True, "author": {"login": "me"}}, True),
        ({"isDraft": False, "author": {"login": "me"}}, False),
        ({"isDraft": True, "author": {"login": "someone"}}, False),
    ],
)
def test_draft_pr_edit_own_drafts_only(view, allowed):
    c = ctx(mode="draft-pr", runner=FakeRunner(prs={"view": view}))
    v = check_gh(["pr", "edit", "5", "--body", "x", "-R", "o/drafty"], c)
    assert v.allowed is allowed


@pytest.mark.parametrize(
    "cmd",
    [
        "pr merge 1 -R o/drafty",
        "pr merge 1 --auto -R o/drafty",
        "pr merge --auto --merge",
        "pr ready 1 -R o/drafty",
        "pr close 1 -R o/drafty",
        "repo edit o/drafty --enable-auto-merge",
        "repo delete o/drafty --yes",
        "api -X PUT repos/o/drafty/pulls/1/merge",
        "api -X PUT repos/o/drafty/branches/main/protection --input p.json",
        "api -X DELETE repos/o/drafty/branches/main/protection",
        "api -X DELETE repos/o/drafty/git/refs/heads/agent/x",
        "api -X PATCH repos/o/drafty -F allow_auto_merge=true",
        "api -X DELETE repos/o/drafty",
        "api graphql -f query=mutation{enablePullRequestAutoMerge}",
    ],
)
def test_draft_pr_never(cmd):
    v = check_gh(cmd.split(), ctx(mode="draft-pr"))
    assert not v.allowed
    assert "never allowed" in v.reason or "graphql" in v.reason


@pytest.mark.parametrize(
    "cmd",
    ["push origin agent/x", "push -u origin agent/x", "push --force origin main", "push"],
)
def test_git_push_never_supported_yet(tmp_path, cmd):
    """Pushes for draft PRs will go through the broker; until then all are denied."""
    v = check_git(cmd.split(), ctx(mode="draft-pr", tmp_path=tmp_path))
    assert not v.allowed
    assert "git push is not supported" in v.reason


def test_draft_pr_local_ops(tmp_path):
    (tmp_path / "workspace" / "repos" / "o__drafty").mkdir(parents=True)
    c = ctx(mode="draft-pr", tmp_path=tmp_path)
    for cmd in ("add .", "commit -m x", "switch -c agent/x", "stash"):
        assert check_git(cmd.split(), c).allowed, cmd


# --- entry point -------------------------------------------------------------------


def test_run_guard_denies_with_message_and_event(make_config, capsys, events_lines):
    make_config(autonomy={"mode": "triage"})
    rc = guard.run_guard("git", ["config", "core.pager", "x"])
    assert rc == guard.DENIED_EXIT
    err = capsys.readouterr().err
    assert "spare-change guard: denied `git config core.pager x` (mode triage)" in err
    evs = [e for e in events_lines() if e["type"] == "guard.denied"]
    assert len(evs) == 1
    assert evs[0]["source"] == "guard"
    assert evs[0]["data"]["tool"] == "git"
    assert "may only read" in evs[0]["data"]["reason"]


def test_run_guard_gh_goes_to_broker_client(make_config, monkeypatch):
    """Outside the broker, gh is never run locally: the call goes to the broker."""
    make_config()
    seen = {}
    monkeypatch.setattr(guard.os, "execv", lambda *a: seen.setdefault("execv", a))
    from spare_change import client

    monkeypatch.setattr(client, "main", lambda args: seen.setdefault("client", args) and 0)
    guard.run_guard("gh", ["issue", "list"])
    assert seen == {"client": ["issue", "list"]}


def test_run_guard_fails_closed_without_config(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SPARE_CHANGE_CONFIG", str(tmp_path / "missing.toml"))
    rc = guard.run_guard("git", ["status"])
    assert rc == guard.DENIED_EXIT
    assert "config unavailable" in capsys.readouterr().err


def test_run_guard_execs_real_binary_when_allowed(make_config, monkeypatch):
    make_config()
    seen = {}

    def fake_execv(path, argv):
        seen["path"], seen["argv"] = path, argv
        raise SystemExit(0)

    monkeypatch.setattr(guard.os, "execv", fake_execv)
    with pytest.raises(SystemExit):
        guard.run_guard("git", ["log", "--oneline", "-1"])
    assert seen == {"path": "/usr/bin/git", "argv": ["git", "log", "--oneline", "-1"]}


def test_redacts_tokens_in_denial(make_config, capsys, events_lines):
    make_config()
    token = "ghp_" + "A" * 36
    guard.run_guard("git", ["push", f"https://x:{token}@github.com/o/r", "main"])
    err = capsys.readouterr().err
    assert token not in err
    assert all(token not in json.dumps(e) for e in events_lines())


def test_evaluate_unknown_tool():
    assert not evaluate("curl", [], ctx()).allowed


def test_check_only_prints_verdict(make_config, capsys, events_lines):
    make_config(autonomy={"mode": "comment"}, repos=[{"name": "o/r", "mode": "comment"}])
    rc = guard.check_only("gh", ["issue", "comment", "1", "-b", "x", "-R", "o/r"], offline=True)
    out = capsys.readouterr().out
    assert rc == 0
    assert out.startswith("ALLOWED gh issue comment")
    assert "repo=o/r mode=comment" in out
    assert "skipped offline: is_issue" in out
    rc = guard.check_only("gh", ["issue", "comment", "1", "-b", "x", "-R", "o/other"], True)
    assert rc == guard.DENIED_EXIT
    assert "not in config" in capsys.readouterr().out
    assert events_lines() == []


def test_cli_guard_check(make_config, run_cli):
    make_config(repos=[{"name": "o/r"}])
    rc, out, _ = run_cli("guard", "--check", "--offline", "gh", "pr", "merge", "1", "--auto")
    assert rc == guard.DENIED_EXIT
    assert out.startswith("DENIED")
