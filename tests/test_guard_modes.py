"""Per-repo enforcement in comment mode, against the committed config.toml and
small synthetic configs. Every write must resolve to one repo and is judged by
that repo's effective mode."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from spare_change.config import load_config, parse_config
from spare_change.guard import TRIAGE_MARKER, check_gh, check_git
from test_guard import FakeRunner, ctx

ROOT = Path(__file__).resolve().parent.parent
COMMITTED = load_config(ROOT / "config.toml", env={})

EXPR = "theraccoonbear/exprforge"
FBR = "theraccoonbear/FunBunRun"
SIMC = "theraccoonbear/Simcockify"
SSG = "theraccoonbear/Super-Spaceguy-Shooter"
SELF = "theraccoonbear/spare-change"
UNLISTED = "theraccoonbear/some-other-repo"


def real(runner=None, env=None, cwd=None):
    return ctx(cfg=COMMITTED, runner=runner or FakeRunner(remote=None), env=env, cwd=cwd)


def test_committed_effective_modes():
    assert COMMITTED.autonomy.mode == "comment"
    assert {r.name: COMMITTED.effective_mode(r) for r in COMMITTED.repos} == {
        EXPR: "comment",
        FBR: "comment",
        SIMC: "comment",
        SELF: "comment",
        SSG: "triage",
    }
    assert COMMITTED.effective_mode(UNLISTED) == "triage"
    assert COMMITTED.autonomy.max_open_draft_prs == 3
    assert COMMITTED.autonomy.max_new_prs_per_day == 2


COMMENT_ALLOWED = [
    "issue comment 4 -R {r} --body-file /tmp/c.md",
    "issue comment https://github.com/{r}/issues/4 -b hi",
    "issue edit 4 -R {r} --add-label bug,docs --remove-label question",
    "issue edit 4 5 -R {r} --add-label bug",
    "issue edit 4 -R {r} --title New --body-file /tmp/b.md",
    "issue close 4 -R {r} --reason not_planned_placeholder -c Duplicate",
    "issue close 4 -R {r} --duplicate-of 2 -c Duplicate",
    "api -X POST repos/{r}/issues/4/comments -f body=hi",
]


def _split(cmd: str, repo: str) -> list[str]:
    args = cmd.format(r=repo).split()
    return ["not planned" if a == "not_planned_placeholder" else a for a in args]


@pytest.mark.parametrize("repo", [EXPR, FBR, SIMC])
@pytest.mark.parametrize("cmd", COMMENT_ALLOWED)
def test_comment_repos_allowed(repo, cmd):
    v = check_gh(_split(cmd, repo), real())
    assert v.allowed, v.reason
    assert v.repo == repo
    assert v.mode == "comment"


@pytest.mark.parametrize("repo", [SSG, UNLISTED])
@pytest.mark.parametrize("cmd", COMMENT_ALLOWED)
def test_triage_and_unlisted_repos_denied_writes(repo, cmd):
    v = check_gh(_split(cmd, repo), real())
    assert not v.allowed
    assert "needs mode comment" in v.reason
    assert f"effective mode for {repo} is triage" in v.reason
    if repo == UNLISTED:
        assert "not in config" in v.reason


@pytest.mark.parametrize("repo", [EXPR, SSG, UNLISTED])
@pytest.mark.parametrize(
    "cmd",
    [
        "issue list -R {r}",
        "issue view 4 -R {r} --comments",
        "label list -R {r}",
        "pr view 2 -R {r}",
        "api repos/{r}/issues/4/comments --paginate",
        "api -X GET repos/{r}/labels",
    ],
)
def test_reads_allowed_for_any_repo(repo, cmd):
    assert check_gh(_split(cmd, repo), real()).allowed


@pytest.mark.parametrize("repo", [EXPR, SSG])
@pytest.mark.parametrize(
    "cmd,fragment",
    [
        ("pr create --draft -t x -b y -R {r}", "needs mode draft-pr"),
        ("pr comment 2 -b hi -R {r}", "needs mode draft-pr"),
        ("pr edit 2 -b hi -R {r}", "needs mode draft-pr"),
        ("pr merge 2 --auto -R {r}", "never allowed"),
        ("pr ready 2 -R {r}", "never allowed"),
        ("issue create -t x -b y -R {r}", "not on the allow list"),
        ("issue reopen 4 -R {r}", "not on the allow list"),
        ("label delete bug -R {r}", "never allowed"),
        ("label edit bug -R {r}", "never allowed"),
        ("repo edit {r} --enable-auto-merge", "never allowed"),
        ("api -X PUT repos/{r}/pulls/2/merge", "merging is never allowed"),
        ("api -X PUT repos/{r}/branches/main/protection", "branch protection"),
        ("api -X DELETE repos/{r}/git/refs/heads/x", "never allowed"),
        ("api -X POST repos/{r}/issues/4/labels -f labels[]=bug", "not on the allow list"),
        ("api -X PATCH repos/{r}/issues/4 -f state=closed", "not on the allow list"),
    ],
)
def test_never_or_higher_mode(repo, cmd, fragment):
    v = check_gh(_split(cmd, repo), real())
    assert not v.allowed
    assert fragment in v.reason


def test_git_push_denied_in_comment_mode(tmp_path):
    ws = tmp_path / "workspace"
    (ws / "repos" / "x").mkdir(parents=True)
    c = ctx(
        cfg=COMMITTED,
        tmp_path=tmp_path,
        cwd=ws / "repos" / "x",
        runner=FakeRunner(remote=f"https://github.com/{EXPR}"),
    )
    v = check_git(["push", "origin", "agent/x"], c)
    assert not v.allowed
    assert "git push is not supported" in v.reason


# --- repo resolution ------------------------------------------------------------

CFG = parse_config(
    {
        "autonomy": {"mode": "comment"},
        "repos": [
            {"name": "o/open", "mode": "comment", "label": "agent-ok"},
            {"name": "o/closed", "mode": "triage", "max_mode": "triage"},
        ],
    }
)


def c2(**kw):
    kw.setdefault("runner", FakeRunner(remote=None))
    return ctx(cfg=CFG, **kw)


def test_repo_from_repo_flag_forms():
    for flag in (["-R", "o/open"], ["--repo", "o/open"], ["--repo=o/open"], ["-Ro/open"]):
        v = check_gh(["issue", "comment", "1", "-b", "x", *flag], c2())
        assert v.allowed, (flag, v.reason)
    for value in ("github.com/o/open", "https://github.com/o/open", "O/OPEN"):
        assert check_gh(["issue", "comment", "1", "-b", "x", "-R", value], c2()).allowed


def test_repo_flag_other_host_denied():
    v = check_gh(["issue", "comment", "1", "-b", "x", "-R", "ghe.example.com/o/open"], c2())
    assert not v.allowed
    assert "cannot read repo" in v.reason


def test_repo_from_url_argument():
    v = check_gh(["issue", "comment", "https://github.com/o/open/issues/7", "-b", "x"], c2())
    assert v.allowed and v.repo == "o/open"
    v = check_gh(["issue", "comment", "https://github.com/o/closed/issues/7", "-b", "x"], c2())
    assert not v.allowed
    assert "effective mode for o/closed is triage" in v.reason


def test_url_and_repo_flag_must_agree():
    args = ["issue", "comment", "https://github.com/o/closed/issues/7", "-b", "x", "-R", "o/open"]
    v = check_gh(args, c2())
    assert not v.allowed
    assert "the URL is in o/closed but --repo says o/open" in v.reason


def test_urls_in_two_repos_denied():
    args = [
        "issue",
        "edit",
        "https://github.com/o/open/issues/1",
        "https://github.com/o/closed/issues/2",
        "--add-label",
        "bug",
    ]
    v = check_gh(args, c2())
    assert not v.allowed
    assert "more than one repo" in v.reason


def test_pr_url_for_issue_command_denied():
    v = check_gh(["issue", "comment", "https://github.com/o/open/pull/7", "-b", "x"], c2())
    assert not v.allowed
    assert "is a pull request" in v.reason


def test_issue_number_that_is_a_pr_denied():
    runner = FakeRunner(remote=None, pull_numbers={9})
    v = check_gh(["issue", "comment", "9", "-b", "x", "-R", "o/open"], c2(runner=runner))
    assert not v.allowed
    assert "o/open#9 is a pull request" in v.reason


def test_repo_from_gh_repo_env():
    v = check_gh(["issue", "comment", "1", "-b", "x"], c2(env={"GH_REPO": "o/open"}))
    assert v.allowed and v.repo == "o/open"
    v = check_gh(["issue", "comment", "1", "-b", "x"], c2(env={"GH_REPO": "o/closed"}))
    assert not v.allowed


def test_repo_from_cwd_remote():
    runner = FakeRunner(remote="git@github.com:o/open.git")
    v = check_gh(["issue", "comment", "1", "-b", "x"], c2(runner=runner))
    assert v.allowed and v.repo == "o/open"
    runner = FakeRunner(remote="https://github.com/o/closed")
    assert not check_gh(["issue", "comment", "1", "-b", "x"], c2(runner=runner)).allowed


def test_ambiguous_cwd_remotes_denied():
    runner = FakeRunner(
        remotes=[("origin", "https://github.com/o/open"), ("upstream", "https://github.com/x/y")]
    )
    v = check_gh(["issue", "comment", "1", "-b", "x"], c2(runner=runner))
    assert not v.allowed
    assert "cannot determine the target repo" in v.reason


def test_unknown_repo_denied():
    v = check_gh(["issue", "comment", "1", "-b", "x"], c2(runner=FakeRunner(remote=None)))
    assert not v.allowed
    assert "cannot determine the target repo" in v.reason


# --- comment mode flags and checks ------------------------------------------------


@pytest.mark.parametrize(
    "extra,fragment",
    [
        (["--edit-last"], "--edit-last is not allowed"),
        (["--web"], "--web is not allowed"),
        (["-e"], "-e is not allowed"),
    ],
)
def test_issue_comment_flags(extra, fragment):
    v = check_gh(["issue", "comment", "1", "-b", "x", "-R", "o/open", *extra], c2())
    assert not v.allowed
    assert fragment in v.reason


@pytest.mark.parametrize(
    "extra,fragment",
    [
        (["--add-assignee", "me"], "--add-assignee is not allowed"),
        (["--milestone", "v1"], "--milestone is not allowed"),
        (["--add-project", "p"], "--add-project is not allowed"),
        (["--add-label", "bug,agent-ok"], "opt-in label 'agent-ok'"),
        (["--remove-label", "AGENT-OK"], "opt-in label 'agent-ok'"),
    ],
)
def test_issue_edit_limits(extra, fragment):
    v = check_gh(["issue", "edit", "1", "-R", "o/open", *extra], c2())
    assert not v.allowed
    assert fragment in v.reason


@pytest.mark.parametrize(
    "extra,allowed,fragment",
    [
        (["--reason", "not planned", "--comment", "Out of scope."], True, ""),
        (["-r", "not planned", "-c", "x"], True, ""),
        (["--duplicate-of", "3", "-c", "Duplicate of #3."], True, ""),
        (["--reason", "not planned"], False, "needs --comment"),
        (["--reason", "not planned", "-c", " "], False, "needs --comment"),
        (["--reason", "completed", "-c", "done"], False, "only with --reason 'not planned'"),
        (["-c", "done"], False, "only with --reason 'not planned'"),
        (["--reason", "not planned", "-c", "x", "--attach", "a.png"], False, "not allowed"),
        (["--duplicate-of", "3", "-r", "completed", "-c", "x"], False, "no other --reason"),
        (["--duplicate-of", "#3", "-r", "duplicate", "-c", "x"], True, ""),
        (["--duplicate-of", "https://github.com/o/open/issues/3", "-c", "x"], True, ""),
        (["--duplicate-of", "https://github.com/o/other/issues/3", "-c", "x"], False, "same repo"),
        (["--duplicate-of", "https://github.com/o/open/pull/3", "-c", "x"], False, "same repo"),
        (["--reason", "duplicate", "-c", "x"], False, "--duplicate-of N"),
    ],
)
def test_issue_close(extra, allowed, fragment):
    v = check_gh(["issue", "close", "1", "-R", "o/open", *extra], c2())
    assert v.allowed is allowed, v.reason
    assert fragment in v.reason


# --- labels: agents never create them, in any mode ---------------------------------

LABEL_CREATES = [
    ["label", "create", "needs-repro", "-R", "o/open"],
    ["label", "create", "needs-repro", "-R", "o/open", "--color", "ededed", "-d", "x"],
    ["label", "create", "bug", "--force", "-R", "o/open"],
    ["label", "create", "spare-change", "-R", "o/open"],
    ["label", "create", "x", "-R", "o/closed"],
    ["label", "create", "x"],
    ["label", "clone", "o/closed", "-R", "o/open"],
    ["label", "clone", "o/closed", "-R", "o/open", "--force"],
]

LABEL_API_WRITES = [
    ["api", "-X", "POST", "repos/o/open/labels", "-f", "name=x", "-f", "color=ededed"],
    ["api", "repos/o/open/labels", "-f", "name=x"],
    ["api", "--input", "l.json", "repos/o/open/labels"],
    ["api", "-X", "PATCH", "repos/o/open/labels/bug", "-f", "new_name=x"],
    ["api", "-X", "DELETE", "repos/o/open/labels/bug"],
    ["api", "-X", "POST", "repos/o/open/issues/1/labels", "-f", "labels[]=new-one"],
    ["api", "repos/o/open/issues/1/labels", "-f", "labels[]=new-one"],
    ["api", "-X", "PUT", "repos/o/open/issues/1/labels", "-f", "labels[]=new-one"],
    ["api", "-X", "PATCH", "repos/o/open/issues/1", "-f", "labels[]=new-one"],
    ["api", "-X", "POST", "repos/o/open/issues", "-f", "title=x", "-f", "labels[]=new"],
    ["api", "-X", "POST", "repos/{owner}/{repo}/issues/1/labels", "-f", "labels[]=n"],
    ["api", "-X", "POST", "https://api.github.com/repos/o/open/labels", "-f", "name=x"],
    ["api", "-X", "POST", "repos/o/open/pulls/1/labels", "-f", "labels[]=x"],
]

LABEL_CFGS = {
    mode: parse_config({"autonomy": {"mode": mode}, "repos": [{"name": "o/open", "mode": mode}]})
    for mode in ("triage", "comment", "draft-pr")
}


def _label_contexts():
    for mode, cfg in LABEL_CFGS.items():
        yield mode, ctx(cfg=cfg, runner=FakeRunner(remote="https://github.com/o/open"))
        held = ctx(cfg=cfg, runner=FakeRunner(remote=None), env=HOLD)
        yield f"{mode}-held", held
        ro = ctx(cfg=cfg, runner=FakeRunner(remote=None))
        ro.read_only = True
        yield f"{mode}-read-only", ro
        one = ctx(cfg=cfg, runner=FakeRunner(remote=None))
        one.only_issue = ("o/open", 1)
        yield f"{mode}-one-issue", one


@pytest.mark.parametrize("args", LABEL_CREATES)
def test_label_create_never_allowed_in_any_mode(args):
    for name, c in _label_contexts():
        v = check_gh(args, c)
        assert not v.allowed, (name, args)
        assert "never allowed" in v.reason, (name, v.reason)
        assert not c.runner.calls, (name, "a never-allowed call must not reach GitHub")


@pytest.mark.parametrize("args", LABEL_API_WRITES)
def test_label_api_writes_denied_in_any_mode(args):
    for name, c in _label_contexts():
        v = check_gh(args, c)
        assert not v.allowed, (name, args, v.reason)


def test_add_label_must_exist():
    runner = FakeRunner(remote=None, labels=("bug", "Docs"))
    v = check_gh(
        ["issue", "edit", "1", "-R", "o/open", "--add-label", "bug,docs"], c2(runner=runner)
    )
    assert v.allowed, v.reason
    v = check_gh(["issue", "edit", "1", "-R", "o/open", "--add-label", "bug,new-one"], c2())
    assert not v.allowed
    assert "label 'new-one' does not exist in o/open; agents never create labels" in v.reason
    v = check_gh(["issue", "edit", "1", "-R", "o/open", "--remove-label", "gone"], c2())
    assert v.allowed, v.reason


def test_add_label_unreadable_label_list_denied():
    class Failing(FakeRunner):
        def __call__(self, argv):
            if argv[1:3] == ["label", "list"]:
                self.calls.append(argv)
                return subprocess.CompletedProcess(argv, 1, "", "boom")
            return super().__call__(argv)

    v = check_gh(["issue", "edit", "1", "-R", "o/open", "--add-label", "bug"], c2(runner=Failing()))
    assert not v.allowed
    assert "cannot confirm that the labels exist" in v.reason


def test_pr_labels_must_exist():
    cfg = LABEL_CFGS["draft-pr"]
    runner = FakeRunner(remote=None, prs={"view": {"isDraft": True, "author": {"login": "me"}}})
    c = ctx(cfg=cfg, runner=runner)
    v = check_gh(["pr", "create", "--draft", "-t", "x", "-R", "o/open", "-l", "nope"], c)
    assert not v.allowed and "'nope' does not exist" in v.reason
    v = check_gh(["pr", "edit", "2", "-R", "o/open", "--add-label", "nope"], c)
    assert not v.allowed and "'nope' does not exist" in v.reason
    v = check_gh(["pr", "edit", "2", "-R", "o/open", "--add-label", "bug"], c)
    assert v.allowed, v.reason


def test_pr_comment_denied_in_comment_mode():
    v = check_gh(["pr", "comment", "2", "-b", "x", "-R", "o/open"], c2())
    assert not v.allowed
    assert "needs mode draft-pr" in v.reason


def test_pr_comment_own_draft_only_in_draft_pr_mode():
    cfg = parse_config(
        {"autonomy": {"mode": "draft-pr"}, "repos": [{"name": "o/d", "mode": "draft-pr"}]}
    )
    own = FakeRunner(remote=None, prs={"view": {"isDraft": True, "author": {"login": "me"}}})
    args = ["pr", "comment", "2", "-b", "x", "-R", "o/d"]
    assert check_gh(args, ctx(cfg=cfg, runner=own)).allowed
    other = FakeRunner(remote=None, prs={"view": {"isDraft": False, "author": {"login": "you"}}})
    v = check_gh(args, ctx(cfg=cfg, runner=other))
    assert not v.allowed and "own draft PRs" in v.reason


# --- gh api: the triage comment update ---------------------------------------------

MARKED = {
    "body": f"{TRIAGE_MARKER}\nold",
    "user": {"login": "me"},
    "html_url": "https://github.com/o/open/issues/4#issuecomment-55",
}


def _patch(tmp_path, body, comments, **kw):
    f = tmp_path / "c.md"
    f.write_text(body)
    runner = FakeRunner(remote=None, comments=comments, **kw)
    args = ["api", "-X", "PATCH", "repos/o/open/issues/comments/55", "-F", f"body=@{f}"]
    return check_gh(args, c2(runner=runner))


def test_api_patch_own_marked_comment(tmp_path):
    v = _patch(tmp_path, f"{TRIAGE_MARKER}\nnew", {55: MARKED})
    assert v.allowed, v.reason
    assert v.repo == "o/open"


@pytest.mark.parametrize(
    "comment,body,login,fragment",
    [
        ({**MARKED, "body": "a human comment"}, TRIAGE_MARKER, "me", "own triage comment"),
        ({**MARKED, "user": {"login": "you"}}, TRIAGE_MARKER, "me", "own triage comment"),
        (
            {**MARKED, "html_url": "https://github.com/o/open/pull/4#issuecomment-55"},
            TRIAGE_MARKER,
            "me",
            "own triage comment",
        ),
        (MARKED, "marker removed", "me", "must keep the spare-change triage marker"),
    ],
)
def test_api_patch_denials(tmp_path, comment, body, login, fragment):
    v = _patch(tmp_path, body, {55: comment}, login=login)
    assert not v.allowed
    assert fragment in v.reason


def test_api_patch_other_forms():
    runner = FakeRunner(remote=None, comments={55: MARKED})
    base = ["api", "-X", "PATCH", "repos/o/open/issues/comments/55"]
    assert check_gh([*base, "-f", f"body={TRIAGE_MARKER} x"], c2(runner=runner)).allowed
    v = check_gh([*base, "--input", "b.json"], c2(runner=runner))
    assert not v.allowed and "not --input" in v.reason
    v = check_gh([*base, "-F", "body=@-"], c2(runner=runner))
    assert not v.allowed and "marker" in v.reason
    v = check_gh(
        ["api", "-X", "PATCH", "repos/o/closed/issues/comments/55", "-f", f"body={TRIAGE_MARKER}"],
        c2(runner=runner),
    )
    assert not v.allowed and "effective mode for o/closed is triage" in v.reason


def test_api_method_and_path_forms():
    # The last -X wins, as in gh.
    v = check_gh(["api", "-X", "GET", "-X", "POST", "repos/o/closed/issues/1/comments"], c2())
    assert not v.allowed
    assert check_gh(
        ["api", "--method", "post", "/repos/o/open/issues/1/comments", "-f", "body=x"], c2()
    ).allowed
    url = "https://api.github.com/repos/o/open/issues/1/comments"
    assert check_gh(["api", url, "-f", "body=x"], c2()).allowed
    v = check_gh(["api", "https://evil.example/repos/o/open/issues/1/comments", "-f", "b=x"], c2())
    assert not v.allowed and "only api.github.com" in v.reason
    v = check_gh(
        ["api", "--hostname", "ghe.example", "repos/o/open/issues/1/comments", "-f", "body=x"], c2()
    )
    assert not v.allowed


def test_api_placeholders_resolve_to_cwd_repo():
    args = ["api", "repos/{owner}/{repo}/issues/1/comments", "-f", "body=x"]
    v = check_gh(args, c2(runner=FakeRunner(remote="https://github.com/o/open")))
    assert v.allowed and v.repo == "o/open"
    v = check_gh(args, c2(runner=FakeRunner(remote="https://github.com/o/closed")))
    assert not v.allowed
    v = check_gh(args, c2(runner=FakeRunner(remote=None)))
    assert not v.allowed and "cannot determine" in v.reason


def test_offline_skips_network_checks():
    c = c2(runner=FakeRunner(remote=None, pull_numbers={9}))
    c.network = False
    v = check_gh(["issue", "comment", "9", "-b", "x", "-R", "o/open"], c)
    assert v.allowed
    assert v.skipped == ["is_issue"]


def test_api_method_override_header_denied():
    args = ["api", "repos/o/open/pulls/1/merge", "-H", "X-HTTP-Method-Override: PUT"]
    v = check_gh(args, c2())
    assert not v.allowed
    assert "method override" in v.reason


@pytest.mark.parametrize(
    "path",
    ["repos/o/open/issues/1/../../../closed/issues/1/comments", "repos/o/op%65n/issues/1/comments"],
)
def test_api_write_path_tricks_denied(path):
    v = check_gh(["api", path, "-f", "body=x"], c2())
    assert not v.allowed
    assert "path segments" in v.reason


# --- hold mode: every GitHub write is denied ------------------------------------

HOLD = {"SPARE_CHANGE_HOLD_WRITES": "1"}

HELD_WRITES = [
    ["issue", "comment", "6", "-R", EXPR, "--body-file", "/tmp/c.md"],
    ["issue", "edit", "6", "-R", EXPR, "--add-label", "enhancement"],
    ["issue", "close", "6", "-R", EXPR, "--reason", "not planned", "-c", "x"],
    ["api", "-X", "POST", f"repos/{EXPR}/issues/6/comments", "-f", "body=hi"],
    ["api", "-X", "PATCH", f"repos/{EXPR}/issues/comments/5", "-F", "body=@c.md"],
    ["api", f"repos/{EXPR}/issues/6/comments", "-f", "body=hi"],
]


@pytest.mark.parametrize("args", HELD_WRITES)
def test_hold_denies_every_write(args):
    runner = FakeRunner(remote=None)
    v = check_gh(args, real(runner=runner, env=HOLD))
    assert not v.allowed
    assert "held for owner review" in v.reason
    assert v.mode == "held"
    # Denied before any GitHub lookup.
    assert runner.calls == []


@pytest.mark.parametrize(
    "args",
    [
        ["issue", "view", "6", "-R", EXPR, "--comments"],
        ["label", "list", "-R", EXPR, "--limit", "200"],
        ["api", "user", "--jq", ".login"],
        ["api", f"repos/{EXPR}/issues/6/comments", "--paginate"],
        ["repo", "clone", EXPR, "/tmp/x"],
    ],
)
def test_hold_allows_reads(args):
    v = check_gh(args, real(env=HOLD))
    assert v.allowed, v.reason


def test_hold_off_values():
    for value in ("", "0", "false", "no"):
        env = {"SPARE_CHANGE_HOLD_WRITES": value}
        assert check_gh(HELD_WRITES[0], real(env=env)).allowed


def test_git_push_denied_held_or_not(tmp_path):
    repo = tmp_path / "workspace" / "repos" / "x"
    repo.mkdir(parents=True)
    cfg = parse_config(
        {"autonomy": {"mode": "draft-pr"}, "repos": [{"name": "o/d", "mode": "draft-pr"}]}
    )
    runner = FakeRunner(remote="https://github.com/o/d.git")
    args = ["push", "origin", "agent/x"]
    for env in (None, HOLD):
        v = check_git(args, ctx(cfg=cfg, tmp_path=tmp_path, cwd=repo, runner=runner, env=env))
        assert not v.allowed and "git push is not supported" in v.reason
