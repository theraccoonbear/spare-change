"""git -c allow-list: only exact hardening/display pairs, only with read-only
local subcommands, and no -C or --git-dir outside the workspace."""

from __future__ import annotations

import pytest

from spare_change.guard import CLAUDE_ALTERNATE_REFS_COMMAND, check_git
from test_guard import ctx

ALT = f"core.alternateRefsCommand={CLAUDE_ALTERNATE_REFS_COMMAND}"

ALLOWED_PAIRS = [
    "core.askPass=",
    "core.hooksPath=/dev/null",
    "core.fsmonitor=",
    "core.fsmonitor=false",
    "protocol.ext.allow=never",
    "protocol.file.allow=never",
    "submodule.recurse=false",
    "log.showSignature=false",
    "safe.bareRepository=explicit",
    "format.pretty=medium",
    "format.pretty=%H %s",
    "color.ui=never",
    "color.diff=auto",
    "color.status=always",
    "core.quotePath=false",
    "core.quotepath=true",
    "core.ignoreCase=true",
    "core.ignorecase=false",
    ALT,
    "log.mailmap=false",
    "gc.auto=0",
    "maintenance.auto=false",
    "diff.autoRefreshIndex=false",
    "hook.pre-commit.enabled=false",
    "hook.post-index-change.enabled=false",
]

DANGEROUS_PAIRS = [
    "core.sshCommand=evil",
    "core.pager=evil",
    "core.editor=evil",
    "credential.helper=!evil",
    "credential.helper=",
    "alias.st=!evil",
    "core.gitProxy=evil",
    "diff.external=evil",
    "diff.x.textconv=evil",
    "diff.x.command=evil",
    "merge.x.driver=evil",
    "filter.x.clean=evil",
    "core.fsmonitor=/tmp/evil",
    "core.hooksPath=/tmp/hooks",
    "core.askPass=/tmp/evil",
    "protocol.ext.allow=always",
    "format.pretty=!evil",
    "format.pretty=`evil`",
    "format.pretty=$(evil)",
    "color.ui=red",
    "core.quotePath=maybe",
    "core.ignoreCase=maybe",
    "core.ignoreCase=",
    "core.ignoreCase=1",
    "hook.pre-commit.enabled=true",
    "hook.pre-commit.command=evil",
    "gc.auto=1",
    "user.name=x",
    "safe.directory=*",
    "core.askPass",
]


def c(tmp_path, cwd=None):
    ws = tmp_path / "workspace"
    (ws / "repos" / "r").mkdir(parents=True, exist_ok=True)
    return ctx(tmp_path=tmp_path, cwd=cwd or ws / "repos" / "r")


@pytest.mark.parametrize("pair", ALLOWED_PAIRS)
def test_allowed_pairs_with_read_only_subcommand(tmp_path, pair):
    v = check_git(["-c", pair, "status", "--porcelain"], c(tmp_path))
    assert v.allowed, v.reason


@pytest.mark.parametrize("pair", DANGEROUS_PAIRS)
def test_dangerous_pairs_denied(tmp_path, pair):
    v = check_git(["-c", pair, "status"], c(tmp_path))
    assert not v.allowed
    assert v.reason == f"git -c {pair.split('=', 1)[0]} is not allowed"


def test_claude_code_full_option_set(tmp_path):
    """The whole list Claude Code sends on its background calls."""
    pairs = [
        "core.fsmonitor=", "core.hooksPath=/dev/null", "core.askPass=",
        "protocol.ext.allow=never", ALT, "submodule.recurse=false",
        "log.showSignature=false", "format.pretty=medium", "log.mailmap=false",
        "gc.auto=0", "maintenance.auto=false", "diff.autoRefreshIndex=false",
        "hook.pre-commit.enabled=false", "hook.fsmonitor-watchman.enabled=false",
    ]  # fmt: skip
    args = [x for p in pairs for x in ("-c", p)]
    for sub in (["status", "--porcelain"], ["log", "-1"], ["rev-parse", "HEAD"],
                ["diff", "--stat"], ["for-each-ref"], ["ls-files"]):  # fmt: skip
        v = check_git([*args, *sub], c(tmp_path))
        assert v.allowed, (sub, v.reason)
    lsf = ["-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=", "-c",
           "safe.bareRepository=explicit", "-c", "protocol.file.allow=never",
           "ls-files", "--error-unmatch", "--", ":(icase).claude/settings.local.json"]  # fmt: skip
    assert check_git(lsf, c(tmp_path)).allowed


def test_alternate_refs_command_must_match_exactly(tmp_path):
    assert check_git(["-c", ALT, "status"], c(tmp_path)).allowed
    for changed in (
        ALT + " ",
        ALT.replace("objectname", "refname"),
        ALT + "; evil",
        "core.alternateRefsCommand=evil",
        "core.alternateRefsCommand=",
    ):
        v = check_git(["-c", changed, "status"], c(tmp_path))
        assert not v.allowed and "core.alternateRefsCommand is not allowed" in v.reason


@pytest.mark.parametrize(
    "sub",
    [
        ["commit", "-m", "x"],
        ["push", "origin", "x"],
        ["fetch", "origin"],
        ["checkout", "main"],
        ["add", "."],
        ["clone", "https://github.com/o/r"],
        ["config", "core.pager", "x"],
        ["config", "--add", "x.y", "z"],
        ["branch", "new-branch"],
        ["branch", "-D", "x"],
        ["branch", "-m", "a", "b"],
        ["symbolic-ref", "HEAD", "refs/heads/x"],
        ["symbolic-ref", "--delete", "HEAD"],
        ["gc"],
    ],
)
def test_allowed_keys_with_write_subcommand_denied(tmp_path, sub):
    v = check_git(["-c", "core.askPass=", *sub], c(tmp_path))
    assert not v.allowed
    assert v.reason.startswith("git -c core.askPass is not allowed")


@pytest.mark.parametrize(
    "sub",
    [
        ["branch"],
        ["branch", "-a", "--format", "%(refname)"],
        ["branch", "--list", "agent/*"],
        ["symbolic-ref", "--short", "HEAD"],
        ["config", "--get", "remote.origin.url"],
        ["config", "--get-regexp", "remote"],
        ["config", "--list"],
        ["merge-base", "a", "b"],
        ["describe", "--tags"],
        ["blame", "f"],
        ["check-ignore", "x"],
        ["cat-file", "-p", "HEAD"],
        ["ls-tree", "HEAD"],
        ["rev-list", "-n1", "HEAD"],
        ["show", "HEAD"],
    ],
)
def test_read_only_subcommands_allowed_with_c(tmp_path, sub):
    v = check_git(["-c", "core.askPass=", *sub], c(tmp_path))
    assert v.allowed, v.reason


def test_global_options_that_escape_or_execute(tmp_path):
    ctxt = c(tmp_path)
    ws = tmp_path / "workspace"
    outside = tmp_path / "outside"
    outside.mkdir()
    v = check_git(["-C", str(outside), "-c", "core.askPass=", "status"], ctxt)
    assert not v.allowed and "outside the workspace" in v.reason
    assert check_git(["-C", str(ws / "repos" / "r"), "-c", "core.askPass=", "status"], ctxt).allowed
    assert not check_git(["--git-dir", str(outside), "status"], ctxt).allowed
    assert check_git([f"--git-dir={ws}/repos/r/.git", "for-each-ref"], ctxt).allowed
    v = check_git(["--exec-path=/tmp", "status"], ctxt)
    assert not v.allowed and "--exec-path" in v.reason
    v = check_git(["--config-env=core.pager=X", "status"], ctxt)
    assert not v.allowed and "--config-env" in v.reason


def test_without_c_relaxed_rules_still_apply(tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    assert check_git(["-C", str(outside), "status"], c(tmp_path)).allowed
    assert check_git(["commit", "-m", "x"], c(tmp_path)).allowed


def test_gh_auth_token_still_denied():
    from spare_change.guard import check_gh

    v = check_gh(["auth", "token"], ctx())
    assert not v.allowed and "printing tokens" in v.reason


REMOTE_READ = [
    ["remote"],
    ["remote", "-v"],
    ["remote", "--verbose"],
    ["remote", "get-url", "origin"],
    ["remote", "get-url", "--push", "origin"],
    ["remote", "get-url", "--all", "origin"],
    ["remote", "get-url", "--push", "--all", "origin"],
    ["remote", "show", "-n", "origin"],
]
REMOTE_MUTATING = [
    ["remote", "add", "x", "https://example.com/r"],
    ["remote", "remove", "origin"],
    ["remote", "rm", "origin"],
    ["remote", "rename", "origin", "o"],
    ["remote", "set-url", "origin", "https://example.com/r"],
    ["remote", "set-url", "--add", "origin", "https://example.com/r"],
    ["remote", "set-head", "origin", "main"],
    ["remote", "set-branches", "origin", "main"],
    ["remote", "prune", "origin"],
    ["remote", "update"],
    ["remote", "show", "origin"],
    ["remote", "get-url"],
    ["remote", "get-url", "--bogus", "origin"],
    ["remote", "show", "-n"],
    ["remote", "-v", "add", "x", "y"],
]


@pytest.mark.parametrize("sub", REMOTE_READ)
def test_remote_read_forms_allowed_with_c(tmp_path, sub):
    v = check_git(["-c", "core.askPass=", *sub], c(tmp_path))
    assert v.allowed, v.reason


@pytest.mark.parametrize("sub", REMOTE_MUTATING)
def test_remote_mutating_forms_denied_with_c(tmp_path, sub):
    v = check_git(["-c", "core.askPass=", *sub], c(tmp_path))
    assert not v.allowed
    assert v.reason.startswith("git -c core.askPass is not allowed")


def test_git_denial_event_logs_full_argv(tmp_path, monkeypatch):
    from spare_change import events, guard

    seen = []
    monkeypatch.setattr(events, "emit", lambda kind, data, source="": seen.append((kind, data)))
    args = ["-c", "core.askPass=", "config", "--blob", "x" * 1000, "--flag-at-the-end"]
    verdict = guard.Verdict(False, "nope")
    assert guard._deny("git", args, verdict, "comment") == guard.DENIED_EXIT
    kind, data = seen[-1]
    assert kind == "guard.denied"
    assert data["args"] == " ".join(args)
    long_args = ["log", "y" * 5000]
    guard._deny("git", long_args, verdict, "comment")
    assert len(seen[-1][1]["args"]) == guard.GIT_ARGS_LOG_MAX
    guard._deny("gh", long_args, verdict, "comment")
    assert len(seen[-1][1]["args"]) == 300


CONFIG_KEY_ALLOWED = [
    ["config", "user.name"],
    ["config", "--local", "core.bare"],
    ["config", "--show-origin", "user.email"],
    ["config", "--type=bool", "--default", "false", "core.bare"],
    ["config", "remote.origin.url"],
    ["config", "--show-origin", "--get", "user.name"],
    ["config", "--list", "--show-origin"],
    ["config", "--get-regexp", r"^remote\."],
    ["config", "get", "user.name"],
    ["config", "list"],
    ["config", "get", "--all", "user.name"],
    ["config", "--get-urlmatch", "http", "https://x.example"],
    ["config", "--local", "--includes", "-z", "--list"],
    ["config", "--worktree", "--includes", "-z", "--list"],
    ["config", "--no-includes", "--null", "--list"],
    ["config", "--includes", "--get-regexp", r"^remote\."],
    ["config", "--includes", "user.name"],
]
CONFIG_KEY_DENIED = [
    ["config", "--show-origin", "a.b", "value"],
    ["config", "--show-scope", "a.b", "value"],
    ["config", "--global", "--show-origin", "user.name", "Bob"],
    ["config", "--name-only", "a.b", "c"],
    ["config", "--list", "a.b"],
    ["config", "--get", "a", "b", "c"],
    ["config", "get"],
    ["config", "list", "a.b"],
    ["config", "user.name", "Bob"],
    ["config", "--unset", "user.name"],
    ["config", "--file", "x", "user.name"],
    ["config", "-e"],
    ["config", "set", "user.name", "x"],
    ["config", "--add", "a.b", "c"],
    ["config", "set"],
    ["config", "edit"],
    ["config", "--global", "user.name", "Bob"],
    ["config", "--blob", "x", "user.name"],
    ["config", "--includes", "a.b", "value"],
    ["config", "--local", "--includes", "-z"],
    ["config", "--includes", "--unset", "a.b"],
    ["config", "--includes", "--add", "a.b", "c"],
    ["config", "--includes", "--replace-all", "a.b", "c"],
    ["config", "--includes", "--list", "a.b"],
]


@pytest.mark.parametrize("sub", CONFIG_KEY_ALLOWED)
@pytest.mark.parametrize("pairs", [[], ["-c", "core.askPass=", "-c", "gc.auto=0"]])
def test_config_single_key_read_allowed(tmp_path, sub, pairs):
    v = check_git([*pairs, *sub], c(tmp_path))
    assert v.allowed, v.reason


@pytest.mark.parametrize("sub", CONFIG_KEY_DENIED)
@pytest.mark.parametrize("pairs", [[], ["-c", "core.askPass=", "-c", "gc.auto=0"]])
def test_config_single_key_write_denied(tmp_path, sub, pairs):
    v = check_git([*pairs, *sub], c(tmp_path))
    assert not v.allowed


# The exact argv Claude Code sent in the first live run (2026-12-05 17:03:40Z
# and 17:28:05-17:28:11Z), denied then as "git -c core.askPass is not allowed
# with git config (read-only subcommands only)".
LIVE_RUN_C_PAIRS = [
    "core.askPass=",
    "protocol.ext.allow=never",
    ALT,
    "submodule.recurse=false",
    "log.showSignature=false",
    "format.pretty=medium",
    "log.mailmap=false",
    "gc.auto=0",
    "maintenance.auto=false",
    "diff.autoRefreshIndex=false",
    *(
        f"hook.{h}.enabled=false"
        for h in (
            "applypatch-msg",
            "pre-applypatch",
            "post-applypatch",
            "pre-commit",
            "pre-merge-commit",
            "prepare-commit-msg",
            "commit-msg",
            "post-commit",
            "pre-rebase",
            "post-checkout",
            "post-merge",
            "pre-push",
            "pre-receive",
            "update",
            "proc-receive",
            "post-receive",
            "post-update",
            "reference-transaction",
            "push-to-checkout",
            "pre-auto-gc",
            "post-rewrite",
            "sendemail-validate",
            "fsmonitor-watchman",
            "p4-changelist",
            "p4-prepare-changelist",
            "p4-post-changelist",
            "p4-pre-submit",
            "post-index-change",
        )
    ),
    "core.hooksPath=/dev/null",
    "core.fsmonitor=",
    "safe.bareRepository=explicit",
    "protocol.file.allow=never",
    "core.hooksPath=/dev/null",
    "core.fsmonitor=",
]


@pytest.mark.parametrize("scope", ["--local", "--worktree"])
def test_live_run_config_list_allowed(tmp_path, scope):
    args = [x for pair in LIVE_RUN_C_PAIRS for x in ("-c", pair)]
    args += ["config", scope, "--includes", "-z", "--list"]
    v = check_git(args, c(tmp_path))
    assert v.allowed, v.reason
