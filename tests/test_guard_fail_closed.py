"""Guard paths that must fail closed, and one-issue isolation.

Every case here is a denial that a flipped condition would turn into an
allow: `gh api` argument errors, network lookups that fail, `run_guard`
surprises, token-printing flags, and a one-issue identity writing outside
its issue while another repo is also in comment mode.
"""

from __future__ import annotations

import json
import subprocess

import pytest

from spare_change import guard
from spare_change.config import parse_config
from spare_change.guard import TRIAGE_MARKER, check_gh
from test_guard import FakeRunner, ctx

pytestmark = pytest.mark.usefixtures("fixed_clock")

# Two repos in comment mode: _mode_denial passes for both, so only the
# one-issue rule stands between an agent for o/open#1 and o/other.
TWO = parse_config(
    {
        "autonomy": {"mode": "comment"},
        "repos": [
            {"name": "o/open", "mode": "comment"},
            {"name": "o/other", "mode": "comment"},
        ],
    }
)
DRAFTY = parse_config(
    {"autonomy": {"mode": "draft-pr"}, "repos": [{"name": "o/drafty", "mode": "draft-pr"}]}
)


class Failing:
    """Delegates to a FakeRunner, but fails the calls `match` selects."""

    def __init__(self, base, match, rc=1, out="", err="HTTP 502"):
        self.base, self.match = base, match
        self.rc, self.out, self.err = rc, out, err

    def __call__(self, argv):
        if self.match(argv):
            return subprocess.CompletedProcess(argv, self.rc, self.out, self.err)
        return self.base(argv)


def _gh(*words):
    """Selects gh calls whose arguments start with WORDS."""
    return lambda argv: argv[0] == guard.REAL["gh"] and argv[1 : 1 + len(words)] == list(words)


def two(runner=None, only=None):
    c = ctx(cfg=TWO, runner=runner or FakeRunner(remote=None))
    c.only_issue = only
    return c


# --- gh api argument errors --------------------------------------------------------


@pytest.mark.parametrize(
    "args,reason",
    [
        (["api", "repos/o/open/issues/1/comments", "-f"], "gh api: -f needs a value"),
        (["api", "repos/o/open/issues/1/comments", "--method"], "gh api: --method needs a value"),
        (
            ["api", "repos/o/open/issues/1/comments", "-f", "body=x", "-X"],
            "gh api: -X needs a value",
        ),
        (["api"], "gh api needs an endpoint"),
        (["api", "-X", "POST"], "gh api needs an endpoint"),
        (["api", "-f", "body=x"], "gh api needs an endpoint"),
    ],
)
def test_api_argument_errors_denied(args, reason):
    v = check_gh(args, two())
    assert not v.allowed
    assert v.reason == reason


def test_api_argument_error_kind_is_unknown_write():
    assert guard.gh_call_kind(["api", "repos/o/open/issues/1/comments", "-X"]) == {
        "method": "unknown",
        "write": True,
    }


# --- token printing ----------------------------------------------------------------


@pytest.mark.parametrize(
    "args",
    [
        ["auth", "status", "--show-token=true"],
        ["auth", "status", "--show-token="],
        ["auth", "status", "--hostname", "github.com", "--show-token=1"],
        ["auth", "status", "-t"],
        ["auth", "status", "--show-token"],
    ],
)
def test_auth_status_show_token_denied(args):
    v = check_gh(args, two())
    assert not v.allowed
    assert v.reason == "printing tokens is never allowed"


def test_auth_status_without_token_flag_allowed():
    assert check_gh(["auth", "status", "--hostname", "github.com"], two()).allowed


# --- network checks that cannot read GitHub ----------------------------------------


def test_is_issue_lookup_failure_denied():
    runner = Failing(FakeRunner(remote=None), _gh("api", "repos/o/open/issues/1"))
    v = check_gh(["issue", "comment", "1", "-R", "o/open", "-b", "x"], two(runner))
    assert not v.allowed
    assert v.reason == (
        "cannot confirm that o/open#1 is an issue (gh api repos/o/open/issues/1 failed: HTTP 502)"
    )


def test_is_issue_bad_json_denied():
    runner = Failing(FakeRunner(remote=None), _gh("api", "repos/o/open/issues/1"), rc=0, out="{")
    v = check_gh(["issue", "comment", "1", "-R", "o/open", "-b", "x"], two(runner))
    assert not v.allowed
    assert "returned bad JSON" in v.reason


@pytest.mark.parametrize("out", ["[]", "null", '"x"', '{"title": "no number"}'])
def test_is_issue_unexpected_answer_denied(out):
    runner = Failing(FakeRunner(remote=None), _gh("api", "repos/o/open/issues/1"), rc=0, out=out)
    v = check_gh(["issue", "comment", "1", "-R", "o/open", "-b", "x"], two(runner))
    assert not v.allowed
    assert v.reason == "cannot confirm that o/open#1 is an issue"


def test_api_comment_is_issue_failure_denied():
    runner = Failing(FakeRunner(remote=None), _gh("api", "repos/o/open/issues/1"))
    v = check_gh(["api", "repos/o/open/issues/1/comments", "-f", "body=x"], two(runner))
    assert not v.allowed
    assert v.reason.startswith("cannot confirm that o/open#1 is an issue (")


def _pr_create(runner):
    args = ["pr", "create", "--draft", "-t", "x", "-b", "y", "-R", "o/drafty"]
    return check_gh(args, ctx(cfg=DRAFTY, runner=runner))


def test_open_draft_count_failure_denied():
    runner = Failing(
        FakeRunner(), lambda a: a[1:3] == ["pr", "list"] and "--search" not in a, err="boom"
    )
    v = _pr_create(runner)
    assert not v.allowed
    assert v.reason == "cannot count open draft PRs: gh pr list failed: boom"


def test_daily_pr_count_failure_denied():
    runner = Failing(
        FakeRunner(), lambda a: a[1:3] == ["pr", "list"] and "--search" in a, err="boom"
    )
    v = _pr_create(runner)
    assert not v.allowed
    assert v.reason == "cannot count today's PRs: gh pr list failed: boom"


def test_pr_counts_allowed_when_readable():
    """Control for the two above: the same call passes when gh answers."""
    v = _pr_create(FakeRunner())
    assert v.allowed, v.reason


OWN_DRAFT = {"isDraft": True, "author": {"login": "me"}}


def _pr_comment(runner):
    args = ["pr", "comment", "3", "-R", "o/drafty", "-b", "x"]
    return check_gh(args, ctx(cfg=DRAFTY, runner=runner))


def test_own_draft_pr_allowed_control():
    assert _pr_comment(FakeRunner(prs={"view": OWN_DRAFT})).allowed


def test_own_draft_pr_unreadable_pr_denied():
    runner = Failing(FakeRunner(prs={"view": OWN_DRAFT}), _gh("pr", "view"))
    v = _pr_comment(runner)
    assert not v.allowed
    assert v.reason == "cannot confirm the PR is an own draft"


def test_own_draft_pr_login_lookup_failure_denied():
    """A readable PR is not enough: the login must be known too."""
    runner = Failing(FakeRunner(prs={"view": OWN_DRAFT}), _gh("api", "user"))
    v = _pr_comment(runner)
    assert not v.allowed
    assert v.reason == "cannot confirm the PR is an own draft"


def test_own_draft_pr_empty_login_never_matches_empty_author():
    pr = {"isDraft": True, "author": {"login": ""}}
    v = _pr_comment(FakeRunner(prs={"view": pr}, login=""))
    assert not v.allowed
    assert v.reason == "cannot confirm the PR is an own draft"


MARKED_1 = {
    "body": f"{TRIAGE_MARKER}\nold",
    "user": {"login": "me"},
    "html_url": "https://github.com/o/open/issues/1#issuecomment-55",
}


def _patch(cfg_ctx, cid=55, repo="o/open"):
    args = ["api", "-X", "PATCH", f"repos/{repo}/issues/comments/{cid}"]
    return check_gh([*args, "-f", f"body={TRIAGE_MARKER} new"], cfg_ctx)


def test_own_triage_comment_unreadable_denied():
    runner = Failing(
        FakeRunner(remote=None, comments={55: MARKED_1}),
        _gh("api", "repos/o/open/issues/comments/55"),
    )
    v = _patch(two(runner))
    assert not v.allowed
    assert (
        v.reason
        == "cannot read comment 55 (gh api repos/o/open/issues/comments/55 failed: HTTP 502)"
    )


def test_own_triage_comment_login_failure_denied():
    runner = Failing(FakeRunner(remote=None, comments={55: MARKED_1}), _gh("api", "user"))
    v = _patch(two(runner))
    assert not v.allowed
    assert "only the agent's own triage comment" in v.reason


def test_own_triage_comment_not_an_object_denied():
    runner = Failing(
        FakeRunner(remote=None), _gh("api", "repos/o/open/issues/comments/55"), rc=0, out="[]"
    )
    v = _patch(two(runner))
    assert not v.allowed
    assert "only the agent's own triage comment" in v.reason


# --- one-issue isolation with a second comment-mode repo ---------------------------

ONLY = ("o/open", 1)


def test_one_issue_control_own_issue_allowed():
    """Without this, the denials below could come from something else."""
    c = two(only=ONLY)
    assert check_gh(["issue", "comment", "1", "-R", "o/open", "-b", "x"], c).allowed
    assert check_gh(["api", "repos/o/open/issues/1/comments", "-f", "body=x"], c).allowed
    # The same calls on o/other are allowed for an identity without the limit.
    assert check_gh(["issue", "comment", "1", "-R", "o/other", "-b", "x"], two()).allowed
    assert check_gh(["api", "repos/o/other/issues/1/comments", "-f", "body=x"], two()).allowed


@pytest.mark.parametrize(
    "args",
    [
        ["issue", "comment", "1", "-R", "o/other", "-b", "x"],
        ["issue", "comment", "https://github.com/o/other/issues/1", "-b", "x"],
        ["issue", "comment", "2", "-R", "o/open", "-b", "x"],
        ["issue", "comment", "https://github.com/o/open/issues/2", "-b", "x"],
        ["issue", "edit", "1", "-R", "o/other", "-t", "x"],
        ["issue", "edit", "1", "2", "-R", "o/open", "-t", "x"],
        ["issue", "close", "1", "-R", "o/other", "-c", "x", "-r", "not planned"],
    ],
)
def test_one_issue_gh_write_elsewhere_denied(args):
    v = check_gh(args, two(only=ONLY))
    assert not v.allowed
    label = f"gh issue {args[1]}"
    assert v.reason == f"{label}: this agent may write only to o/open#1"


@pytest.mark.parametrize(
    "path",
    [
        "repos/o/other/issues/1/comments",
        "repos/O/Other/issues/1/comments",
        "repos/o/open/issues/2/comments",
    ],
)
def test_one_issue_api_post_comment_elsewhere_denied(path):
    v = check_gh(["api", path, "-f", "body=x"], two(only=ONLY))
    assert not v.allowed
    assert v.reason == "gh api POST (comment on an issue): this agent may write only to o/open#1"


def test_one_issue_patch_own_comment_on_own_issue_allowed():
    runner = FakeRunner(remote=None, comments={55: MARKED_1})
    v = _patch(two(runner, only=ONLY))
    assert v.allowed, v.reason


def test_one_issue_patch_in_other_repo_denied_before_lookup():
    other = {**MARKED_1, "html_url": "https://github.com/o/other/issues/1#issuecomment-55"}
    runner = FakeRunner(remote=None, comments={55: other})
    v = _patch(two(runner, only=ONLY), repo="o/other")
    assert not v.allowed
    assert v.reason == (
        "gh api PATCH (update the agent's own triage comment): this agent may write only to"
        " o/open#1"
    )
    assert not [a for a in runner.calls if "comments/55" in " ".join(a)]


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/o/open/issues/2#issuecomment-55",
        "https://github.com/o/open/issues/12#issuecomment-55",
        "https://github.com/o/other/issues/1#issuecomment-55",
    ],
)
def test_one_issue_patch_own_comment_on_other_issue_denied(url):
    """The agent's own marked comment, but on another issue."""
    runner = FakeRunner(remote=None, comments={55: {**MARKED_1, "html_url": url}})
    v = _patch(two(runner, only=ONLY))
    assert not v.allowed
    assert v.reason == "this agent may edit only its comment on o/open#1"


def test_one_issue_patch_url_case_insensitive():
    url = "https://github.com/O/Open/issues/1#issuecomment-55"
    runner = FakeRunner(remote=None, comments={55: {**MARKED_1, "html_url": url}})
    assert _patch(two(runner, only=ONLY)).allowed


# --- run_guard and check_only fail closed ------------------------------------------


@pytest.fixture
def no_exec(monkeypatch):
    seen = []
    monkeypatch.setattr(guard.os, "execv", lambda *a: seen.append(a))
    return seen


def test_run_guard_unknown_tool(capsys, no_exec):
    assert guard.run_guard("curl", ["https://example.com"]) == 2
    assert capsys.readouterr().err == "spare-change guard: unknown tool curl\n"
    assert no_exec == []


def test_run_guard_parse_surprise_fails_closed(
    make_config, monkeypatch, capsys, no_exec, events_lines
):
    make_config(autonomy={"mode": "comment"})

    def boom(tool, args, ctx):
        raise ValueError("surprise")

    monkeypatch.setattr(guard, "evaluate", boom)
    rc = guard.run_guard("git", ["status"])
    assert rc == guard.DENIED_EXIT
    assert no_exec == []
    err = capsys.readouterr().err
    assert (
        "denied `git status` (mode comment): guard error, failing closed: ValueError: surprise"
        in err
    )
    ev = [e for e in events_lines() if e["type"] == "guard.denied"]
    assert ev and ev[-1]["data"]["reason"] == "guard error, failing closed: ValueError: surprise"


def test_run_guard_gh_in_broker_evaluates_locally(make_config, monkeypatch, capsys, no_exec):
    """Inside the broker, gh is judged here; a parse surprise denies it."""
    make_config()
    monkeypatch.setenv("SPARE_CHANGE_ROLE", "broker")
    monkeypatch.setattr(guard, "evaluate", lambda *a: 1 / 0)
    assert guard.run_guard("gh", ["issue", "list"]) == guard.DENIED_EXIT
    assert "ZeroDivisionError" in capsys.readouterr().err
    assert no_exec == []


def test_run_guard_config_error_message(tmp_path, monkeypatch, capsys, no_exec):
    bad = tmp_path / "bad.toml"
    bad.write_text("[autonomy\n")
    monkeypatch.setenv("SPARE_CHANGE_CONFIG", str(bad))
    assert guard.run_guard("git", ["status"]) == guard.DENIED_EXIT
    err = capsys.readouterr().err
    assert "(mode unknown): config unavailable, failing closed (" in err
    assert no_exec == []


def test_run_guard_exec_failure(make_config, monkeypatch, capsys):
    make_config()

    def fail(path, argv):
        raise OSError("no such file")

    monkeypatch.setattr(guard.os, "execv", fail)
    assert guard.run_guard("git", ["status"]) == 127
    assert capsys.readouterr().err == "spare-change guard: cannot run /usr/bin/git: no such file\n"


def test_check_only_unknown_tool(capsys):
    assert guard.check_only("curl", []) == 2
    assert capsys.readouterr().err == "spare-change guard: unknown tool curl\n"


def test_check_only_config_error(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("SPARE_CHANGE_CONFIG", str(tmp_path / "missing.toml"))
    assert guard.check_only("git", ["status"]) == guard.DENIED_EXIT
    assert capsys.readouterr().out.startswith("DENIED  config unavailable (")


def test_check_only_exception_fails_closed(make_config, monkeypatch, capsys):
    make_config()
    monkeypatch.setattr(guard, "evaluate", lambda *a: {}["x"])
    assert guard.check_only("git", ["status"], offline=True) == guard.DENIED_EXIT
    out = capsys.readouterr().out
    assert out.startswith("DENIED  git status")
    assert "guard error, failing closed: KeyError" in out


def test_gh_json_helpers_round_trip():
    """_gh_json raises on failure and bad JSON, returns parsed data otherwise."""
    c = two(Failing(FakeRunner(remote=None), _gh("x"), rc=0, out=json.dumps({"a": 1})))
    assert guard._gh_json(c, ["x", "y"]) == {"a": 1}
    c = two(Failing(FakeRunner(remote=None), _gh("x"), rc=0, out=""))
    assert guard._gh_json(c, ["x", "y"]) is None
    c = two(Failing(FakeRunner(remote=None), _gh("x"), rc=4, err="  nope  "))
    with pytest.raises(RuntimeError, match=r"^gh x y failed: nope$"):
        guard._gh_json(c, ["x", "y", "z"])
