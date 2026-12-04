from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from spare_change import guard
from spare_change.config import parse_config
from spare_change.guard import Context, check_gh, check_git, evaluate

REPOS = [
    {"name": "o/triage-only", "mode": "triage", "max_mode": "triage"},
    {"name": "o/commenty", "mode": "comment"},
    {"name": "o/drafty", "mode": "draft-pr"},
]


class FakeRunner:
    """Answers the guard's own gh/git queries."""

    def __init__(self, remote="https://github.com/o/drafty.git", head="origin/main", prs=None):
        self.remote = remote
        self.head = head
        self.prs = prs or {}
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        self.calls.append(argv)
        out, rc = "", 0
        if argv[0] == guard.REAL["git"] and "get-url" in argv:
            out, rc = (self.remote, 0) if self.remote else ("", 2)
        elif argv[0] == guard.REAL["git"] and "symbolic-ref" in argv:
            out, rc = (self.head, 0) if self.head else ("", 1)
        elif argv[0] == guard.REAL["gh"] and argv[1:3] == ["pr", "list"]:
            repo = argv[argv.index("-R") + 1]
            kind = "today" if "--search" in argv else "open"
            out = json.dumps(self.prs.get((repo, kind), []))
        elif argv[0] == guard.REAL["gh"] and argv[1:3] == ["pr", "view"]:
            out = json.dumps(self.prs.get("view", {}))
        elif argv[0] == guard.REAL["gh"] and argv[1:3] == ["api", "user"]:
            out = "me\n"
        return subprocess.CompletedProcess(argv, rc, out, "")


def ctx(mode="triage", tmp_path=None, cwd=None, runner=None, repos=None):
    if mode == "triage":
        repos = repos or REPOS
    else:
        repos = repos or [r for r in REPOS if r["name"] != "o/triage-only"]
    cfg = parse_config({"autonomy": {"mode": mode}, "repos": repos})
    ws = (tmp_path or Path("/nonexistent")) / "workspace"
    return Context(
        cfg=cfg,
        cwd=cwd or ws / "repos" / "o__drafty",
        workspace=ws,
        runner=runner or FakeRunner(),
        today="2026-12-04",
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
    ("issue edit 1 --add-label bug -R o/drafty", "not on the allow list"),
    ("label create foo -R o/drafty", "not on the allow list"),
    ("pr merge 1", "merging is never allowed"),
    ("pr ready 1", "marking a PR ready"),
    ("auth token", "printing tokens"),
    ("api -X POST repos/o/drafty/issues", "only GET"),
    ("api repos/o/drafty/issues -f title=x", "implies POST"),
    ("api --input body.json repos/o/drafty/issues", "implies POST"),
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
        "-c credential.helper= fetch",
    ]
    for cmd in ok:
        v = check_git(cmd.split(), c)
        assert v.allowed, (cmd, v.reason)


@pytest.mark.parametrize(
    "cmd,fragment",
    [
        ("push", "needs mode draft-pr"),
        ("push origin feature", "needs mode draft-pr"),
        ("commit -m x", "needs mode draft-pr"),
        ("add .", "needs mode draft-pr"),
        ("config user.name x", "may only read"),
        ("remote add evil https://x", "may only list"),
        ("-c core.sshCommand=evil fetch", "-c core.sshCommand is not allowed"),
        ("-c alias.x=!sh status", "is not allowed"),
        ("--git-dir=/tmp/x status", "not allowed"),
        ("filter-branch", "never allowed"),
        ("clone --upload-pack=evil https://github.com/o/r", "--upload-pack"),
        ("clone --config core.fsmonitor=evil https://github.com/o/r", "--config core.fsmonitor"),
        ("frobnicate", "not on the allow list"),
    ],
)
def test_triage_git_denied(tmp_path, cmd, fragment):
    (tmp_path / "workspace" / "repos" / "o__drafty").mkdir(parents=True)
    v = check_git(cmd.split(), ctx(tmp_path=tmp_path))
    assert not v.allowed
    assert fragment in v.reason


def test_triage_git_local_ops_only_in_workspace(tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    c = ctx(tmp_path=tmp_path, cwd=outside)
    for cmd in ("checkout main", "branch x", "fetch", "clone https://github.com/o/r"):
        v = check_git(cmd.split(), c)
        assert not v.allowed, cmd
        assert "only allowed inside" in v.reason
    assert check_git(["status"], c).allowed
    v = check_git(["clone", "https://github.com/o/r", str(tmp_path / "workspace" / "r")], c)
    assert v.allowed


# --- comment mode ----------------------------------------------------------------


def test_comment_mode():
    c = ctx(mode="comment")
    assert check_gh(["issue", "comment", "1", "--body", "hi", "-R", "o/commenty"], c).allowed
    assert check_gh(["pr", "comment", "1", "--body", "hi", "-R", "o/drafty"], c).allowed
    v = check_gh(["issue", "comment", "1", "--body", "hi", "-R", "o/unlisted"], c)
    assert not v.allowed
    assert "effective mode for o/unlisted is triage" in v.reason
    v = check_gh(["pr", "create", "--draft", "--title", "x", "--body", "y", "-R", "o/drafty"], c)
    assert not v.allowed
    assert "needs mode draft-pr" in v.reason


def test_comment_mode_repo_from_origin():
    c = ctx(mode="comment", runner=FakeRunner(remote="git@github.com:o/commenty.git"))
    v = check_gh(["issue", "comment", "1", "--body", "hi"], c)
    assert v.allowed
    assert v.repo == "o/commenty"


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


def test_draft_pr_never_merge_or_ready():
    c = ctx(mode="draft-pr")
    assert not check_gh(["pr", "merge", "1", "-R", "o/drafty"], c).allowed
    assert not check_gh(["pr", "ready", "1", "-R", "o/drafty"], c).allowed


@pytest.mark.parametrize(
    "cmd,allowed,fragment",
    [
        ("push origin agent/issue-1-fix", True, ""),
        ("push -u origin agent/issue-1-fix", True, ""),
        ("push origin HEAD:refs/heads/agent/x", True, ""),
        ("push origin main", False, "default branch"),
        ("push origin master", False, "default branch"),
        ("push origin feature:trunk", False, "default branch"),
        ("push --force origin agent/x", False, "--force"),
        ("push -f origin agent/x", False, "-f"),
        ("push --force-with-lease origin agent/x", False, "--force-with-lease"),
        ("push origin +agent/x", False, "force push"),
        ("push origin :agent/x", False, "deleting"),
        ("push --delete origin agent/x", False, "--delete"),
        ("push --tags origin", False, "--tags"),
        ("push origin", False, "explicit remote"),
    ],
)
def test_draft_pr_push(tmp_path, cmd, allowed, fragment):
    (tmp_path / "workspace" / "repos" / "o__drafty").mkdir(parents=True)
    c = ctx(mode="draft-pr", tmp_path=tmp_path, runner=FakeRunner(head="origin/trunk"))
    v = check_git(cmd.split(), c)
    assert v.allowed is allowed, v.reason
    assert fragment in v.reason


def test_draft_pr_push_needs_draft_pr_repo(tmp_path):
    (tmp_path / "workspace" / "repos" / "o__drafty").mkdir(parents=True)
    runner = FakeRunner(remote="https://github.com/o/commenty")
    v = check_git(
        ["push", "origin", "agent/x"], ctx(mode="draft-pr", tmp_path=tmp_path, runner=runner)
    )
    assert not v.allowed
    assert "effective mode for o/commenty is comment" in v.reason


def test_draft_pr_local_ops(tmp_path):
    (tmp_path / "workspace" / "repos" / "o__drafty").mkdir(parents=True)
    c = ctx(mode="draft-pr", tmp_path=tmp_path)
    for cmd in ("add .", "commit -m x", "switch -c agent/x", "stash"):
        assert check_git(cmd.split(), c).allowed, cmd


# --- entry point -------------------------------------------------------------------


def test_run_guard_denies_with_message_and_event(make_config, capsys, events_lines):
    make_config(autonomy={"mode": "triage"})
    rc = guard.run_guard("gh", ["pr", "create", "--title", "x", "--body", "y"])
    assert rc == guard.DENIED_EXIT
    err = capsys.readouterr().err
    assert "spare-change guard: denied `gh pr create --title x --body y` (mode triage)" in err
    evs = [e for e in events_lines() if e["type"] == "guard.denied"]
    assert len(evs) == 1
    assert evs[0]["source"] == "guard"
    assert evs[0]["data"]["tool"] == "gh"
    assert "needs mode draft-pr" in evs[0]["data"]["reason"]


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
        guard.run_guard("gh", ["issue", "list", "-R", "o/r", "--limit", "1"])
    assert seen == {
        "path": "/usr/bin/gh",
        "argv": ["gh", "issue", "list", "-R", "o/r", "--limit", "1"],
    }


def test_redacts_tokens_in_denial(make_config, capsys, events_lines):
    make_config()
    token = "ghp_" + "A" * 36
    guard.run_guard("git", ["push", f"https://x:{token}@github.com/o/r", "main"])
    err = capsys.readouterr().err
    assert token not in err
    assert all(token not in json.dumps(e) for e in events_lines())


def test_evaluate_unknown_tool():
    assert not evaluate("curl", [], ctx()).allowed
