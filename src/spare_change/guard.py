"""Guard for gh and git: wrappers in /opt/spare-change/bin call
`spare-change guard gh|git ARGS...`, which checks the effective mode and then
execs the real binary by absolute path.

The rules are data (GH_RULES, GH_NEVER, GIT_RULES). Each allowed operation
names the lowest mode that permits it and optional checks. Modes are ordered
triage < comment < draft-pr; the effective mode for a repo is
min(autonomy.mode, repo.mode), and repos not in the config get triage.

This is a convenience layer, not a sandbox: the agent can call /usr/bin/gh or
/usr/bin/git directly. The real backstop is the scope of GH_TOKEN.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from spare_change import events, paths
from spare_change.config import Config, ConfigError, load_config, mode_at_least

REAL = {"gh": "/usr/bin/gh", "git": "/usr/bin/git"}
DENIED_EXIT = 3

Runner = Callable[[list[str]], subprocess.CompletedProcess]


def default_runner(argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        argv, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60, check=False
    )


@dataclass
class Verdict:
    allowed: bool
    reason: str = ""
    mode: str = "triage"
    repo: str | None = None


@dataclass(frozen=True)
class Rule:
    min_mode: str
    needs_repo: bool = False
    checks: tuple[str, ...] = ()


@dataclass
class Context:
    cfg: Config
    cwd: Path = field(default_factory=Path.cwd)
    workspace: Path = field(default_factory=paths.workspace_dir)
    runner: Runner = default_runner
    today: str = field(default_factory=lambda: datetime.now(UTC).strftime("%Y-%m-%d"))


# --- gh rules ------------------------------------------------------------------

GH_RULES: dict[tuple[str, str | None], Rule] = {
    # triage: read only
    ("issue", "list"): Rule("triage"),
    ("issue", "view"): Rule("triage"),
    ("repo", "view"): Rule("triage"),
    ("repo", "clone"): Rule("triage"),
    ("pr", "list"): Rule("triage"),
    ("pr", "view"): Rule("triage"),
    ("label", "list"): Rule("triage"),
    ("auth", "status"): Rule("triage"),
    ("api", None): Rule("triage", checks=("api_get_only",)),
    ("version", None): Rule("triage"),
    ("--version", None): Rule("triage"),
    # comment: comments on in-scope issues and PRs
    ("issue", "comment"): Rule("comment", needs_repo=True),
    ("pr", "comment"): Rule("comment", needs_repo=True),
    # draft-pr: draft PRs within limits, edits to own drafts only
    ("pr", "create"): Rule(
        "draft-pr",
        needs_repo=True,
        checks=("require_draft", "open_draft_limit", "daily_pr_limit"),
    ),
    ("pr", "edit"): Rule("draft-pr", needs_repo=True, checks=("own_draft_pr",)),
}

GH_NEVER: dict[tuple[str, str | None], str] = {
    ("pr", "merge"): "merging is never allowed; a human decides what merges",
    ("pr", "ready"): "marking a PR ready for review is never allowed; a human decides",
    ("pr", "close"): "closing PRs is never allowed",
    ("issue", "close"): "closing issues is never allowed",
    ("issue", "delete"): "deleting issues is never allowed",
    ("repo", "delete"): "deleting repos is never allowed",
    ("repo", "edit"): "editing repo settings is never allowed",
    ("repo", "archive"): "archiving repos is never allowed",
    ("auth", "token"): "printing tokens is never allowed",
    ("auth", "login"): "changing gh auth is never allowed",
    ("auth", "logout"): "changing gh auth is never allowed",
    ("secret", None): "managing secrets is never allowed",
    ("release", None): "releases are never allowed",
    ("workflow", None): "running or changing workflows is never allowed",
}

_GH_VALUE_FLAGS = {"-R", "--repo", "-X", "--method", "-H", "--header", "-q", "--jq"}
_GH_VALUE_FLAGS |= {"-t", "--template", "--cache", "-p", "--preview", "--hostname"}
_API_BODY_FLAGS = ("-f", "-F", "--field", "--raw-field", "--input")


def _flag_value(args: list[str], short: str | None, long: str) -> str | None:
    for i, tok in enumerate(args):
        if tok == long or (short and tok == short):
            return args[i + 1] if i + 1 < len(args) else ""
        if tok.startswith(long + "="):
            return tok.split("=", 1)[1]
        if short and tok.startswith(short) and len(tok) > len(short) and not tok.startswith("--"):
            return tok[len(short) :]
    return None


def _gh_positionals(args: list[str]) -> list[str]:
    out, skip = [], False
    for tok in args:
        if skip:
            skip = False
            continue
        if tok in _GH_VALUE_FLAGS:
            skip = True
            continue
        if tok.startswith("-"):
            continue
        out.append(tok)
    return out


_REMOTE = re.compile(r"github\.com[:/]+([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$")


def repo_from_url(url: str) -> str | None:
    m = _REMOTE.search(url.strip())
    return f"{m.group(1)}/{m.group(2)}" if m else None


def _origin_repo(ctx: Context, cwd: Path, remote: str = "origin") -> str | None:
    proc = ctx.runner([REAL["git"], "-C", str(cwd), "remote", "get-url", remote])
    if proc.returncode != 0:
        return None
    return repo_from_url(proc.stdout)


def _gh_repo(args: list[str], ctx: Context) -> str | None:
    repo = _flag_value(args, "-R", "--repo")
    if repo:
        return repo.removeprefix("https://github.com/").strip("/")
    return _origin_repo(ctx, ctx.cwd)


def _gh_json(ctx: Context, argv: list[str]) -> list:
    proc = ctx.runner([REAL["gh"], *argv])
    if proc.returncode != 0:
        raise RuntimeError(f"gh {' '.join(argv[:2])} failed: {proc.stderr.strip()[:160]}")
    try:
        return json.loads(proc.stdout or "[]")
    except ValueError:
        raise RuntimeError(f"gh {' '.join(argv[:2])} returned bad JSON") from None


def _check(name: str, args: list[str], ctx: Context, repo: str | None) -> str | None:
    """Return a denial reason, or None when the check passes."""
    if name == "api_get_only":
        pos = _gh_positionals(args[1:])
        if pos and pos[0] == "graphql":
            return "gh api graphql is not allowed (it can mutate); use REST GET endpoints"
        method = _flag_value(args, "-X", "--method")
        if method is not None and method.upper() != "GET":
            return f"gh api with method {method.upper()} is not allowed; only GET"
        for tok in args:
            if tok in _API_BODY_FLAGS or any(tok.startswith(f + "=") for f in _API_BODY_FLAGS):
                return "gh api with request fields is not allowed (it implies POST); only GET"
        return None
    if name == "require_draft":
        if "--draft" in args or "-d" in args:
            return None
        return "gh pr create requires --draft"
    if name == "open_draft_limit":
        limit = ctx.cfg.autonomy.max_open_draft_prs
        try:
            count = 0
            for r in ctx.cfg.repos:
                prs = _gh_json(
                    ctx,
                    [
                        "pr",
                        "list",
                        "-R",
                        r.name,
                        "--author",
                        "@me",
                        "--state",
                        "open",
                        "--json",
                        "number,isDraft",
                    ],
                )
                count += sum(1 for p in prs if p.get("isDraft"))
        except RuntimeError as exc:
            return f"cannot count open draft PRs: {exc}"
        if count >= limit:
            return f"{count} open draft PRs already (max_open_draft_prs = {limit})"
        return None
    if name == "daily_pr_limit":
        limit = ctx.cfg.autonomy.max_new_prs_per_day
        try:
            count = 0
            for r in ctx.cfg.repos:
                prs = _gh_json(
                    ctx,
                    [
                        "pr",
                        "list",
                        "-R",
                        r.name,
                        "--author",
                        "@me",
                        "--state",
                        "all",
                        "--search",
                        f"created:>={ctx.today}",
                        "--json",
                        "number",
                    ],
                )
                count += len(prs)
        except RuntimeError as exc:
            return f"cannot count today's PRs: {exc}"
        if count >= limit:
            return f"{count} PRs opened today already (max_new_prs_per_day = {limit})"
        return None
    if name == "own_draft_pr":
        pos = _gh_positionals(args[2:])
        ref = pos[0] if pos else ""
        try:
            argv = ["pr", "view", *([ref] if ref else []), "--json", "author,isDraft"]
            if repo:
                argv += ["-R", repo]
            proc = ctx.runner([REAL["gh"], *argv])
            pr = json.loads(proc.stdout) if proc.returncode == 0 else None
            user = ctx.runner([REAL["gh"], "api", "user", "--jq", ".login"])
            login = user.stdout.strip() if user.returncode == 0 else ""
        except ValueError:
            pr, login = None, ""
        if not pr or not login:
            return "cannot confirm the PR is an own draft"
        if not pr.get("isDraft") or (pr.get("author") or {}).get("login") != login:
            return "only own draft PRs may be edited"
        return None
    return f"unknown check {name}"


def check_gh(args: list[str], ctx: Context) -> Verdict:
    cfg = ctx.cfg
    if not args or args[0] in ("help", "--help", "-h"):
        return Verdict(True, "help")
    cmd = args[0]
    sub = args[1] if len(args) > 1 and not args[1].startswith("-") else None
    for key in ((cmd, sub), (cmd, None)):
        if key in GH_NEVER:
            return Verdict(False, GH_NEVER[key])
    rule = GH_RULES.get((cmd, sub)) or GH_RULES.get((cmd, None))
    label = f"gh {cmd}{' ' + sub if sub else ''}"
    if rule is None:
        return Verdict(False, f"{label} is not on the allow list")
    repo = None
    mode = "triage"
    if not mode_at_least(cfg.autonomy.mode, rule.min_mode):
        return Verdict(
            False, f"{label} needs mode {rule.min_mode}; autonomy.mode is {cfg.autonomy.mode}"
        )
    if rule.needs_repo or rule.min_mode != "triage":
        repo = _gh_repo(args, ctx)
        if repo is None:
            return Verdict(False, f"{label} needs a known repo (-R OWNER/REPO)")
        mode = cfg.effective_mode(repo)
        if not mode_at_least(mode, rule.min_mode):
            return Verdict(
                False,
                f"{label} needs mode {rule.min_mode}; effective mode for {repo} is {mode}",
                mode,
                repo,
            )
    for name in rule.checks:
        reason = _check(name, args, ctx, repo)
        if reason:
            return Verdict(False, reason, mode, repo)
    return Verdict(True, "allowed", mode, repo)


# --- git rules -----------------------------------------------------------------

# Read-only subcommands, allowed anywhere in any mode.
GIT_READ = {
    "log", "diff", "show", "status", "rev-parse", "ls-files", "blame", "grep",
    "shortlog", "describe", "cat-file", "rev-list", "for-each-ref", "ls-remote",
    "show-ref", "merge-base", "version", "help", "ls-tree", "name-rev",
}  # fmt: skip
# Local operations allowed in triage, only inside ~/workspace.
GIT_LOCAL_TRIAGE = {"clone", "fetch", "pull", "checkout", "branch"}
# More local operations for draft-pr, only inside ~/workspace.
GIT_LOCAL_DRAFT = {
    "add", "commit", "switch", "restore", "stash", "reset", "rebase", "merge",
    "cherry-pick", "rm", "mv", "init", "worktree", "tag", "apply",
}  # fmt: skip
GIT_NEVER = {
    "filter-branch": "history rewriting is never allowed",
    "gc": "not allowed",
    "daemon": "not allowed",
    "send-email": "not allowed",
}
GIT_CONFIG_READ_FLAGS = {"--get", "--get-all", "--get-regexp", "--list", "-l", "--show-origin"}
GIT_REMOTE_READ = {"-v", "--verbose", "show", "get-url"}
# `git -c key=value` is allowed only for keys that cannot run commands.
GIT_C_ALLOWED = re.compile(
    r"^(credential\.|color\.|advice\.|user\.(name|email)$|init\.defaultbranch$|"
    r"safe\.directory$|protocol\.version$|core\.quotepath$|http\.extraheader$)",
    re.IGNORECASE,
)
_GIT_GLOBAL_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}
_PUSH_DENY_FLAGS = {
    "-f", "--force", "--force-if-includes", "--mirror", "--all", "--tags", "--delete",
    "-d", "--prune", "-o", "--push-option", "--receive-pack", "--exec",
}  # fmt: skip
_CLONE_VALUE_FLAGS = {
    "-b", "--branch", "-o", "--origin", "--depth", "--filter", "--reference", "-j",
    "--jobs", "--shallow-since", "--shallow-exclude", "--separate-git-dir", "-c", "--config",
}  # fmt: skip
_CLONE_DENY_FLAGS = {"-u", "--upload-pack", "--template"}
PROTECTED_BRANCHES = {"main", "master"}


def _under(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _parse_git_globals(args: list[str], ctx: Context) -> tuple[Path, list[str], str | None]:
    """Return (effective cwd, remaining args, denial reason)."""
    cwd = ctx.cwd
    i = 0
    while i < len(args):
        tok = args[i]
        if not tok.startswith("-"):
            break
        if tok in ("--version", "--help", "-h"):
            return cwd, ["version"], None
        if tok == "-C":
            if i + 1 >= len(args):
                return cwd, [], "git -C needs a path"
            cwd = (cwd / args[i + 1]).resolve()
            i += 2
            continue
        if tok == "-c":
            if i + 1 >= len(args):
                return cwd, [], "git -c needs key=value"
            key = args[i + 1].split("=", 1)[0]
            if not GIT_C_ALLOWED.match(key):
                return cwd, [], f"git -c {key} is not allowed"
            i += 2
            continue
        if tok in ("--git-dir", "--work-tree", "--exec-path") or tok.startswith(
            ("--git-dir=", "--work-tree=", "--exec-path=")
        ):
            return cwd, [], f"git {tok.split('=')[0]} is not allowed"
        if tok in _GIT_GLOBAL_VALUE:
            i += 2
            continue
        i += 1
    return cwd, args[i:], None


def _clone_dest(rest: list[str], cwd: Path) -> tuple[Path | None, str | None]:
    pos, skip = [], False
    for tok in rest[1:]:
        if skip:
            skip = False
            continue
        if tok in _CLONE_DENY_FLAGS or tok.startswith(tuple(f + "=" for f in _CLONE_DENY_FLAGS)):
            return None, f"git clone {tok.split('=')[0]} is not allowed"
        if tok in _CLONE_VALUE_FLAGS:
            skip = True
            continue
        if tok == "--":
            continue
        if tok.startswith("-"):
            continue
        pos.append(tok)
    for i, tok in enumerate(rest):
        key = None
        if tok in ("-c", "--config") and i + 1 < len(rest):
            key = rest[i + 1].split("=", 1)[0]
        elif tok.startswith("--config="):
            key = tok.split("=", 2)[1]
        if key is not None and not GIT_C_ALLOWED.match(key):
            return None, f"git clone --config {key} is not allowed"
    if not pos:
        return None, "git clone needs a repository"
    if len(pos) >= 2:
        return (cwd / pos[1]).resolve(), None
    name = pos[0].rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1].removesuffix(".git")
    return (cwd / name).resolve(), None


def _default_branch(ctx: Context, cwd: Path, remote: str) -> set[str]:
    out = set(PROTECTED_BRANCHES)
    proc = ctx.runner(
        [REAL["git"], "-C", str(cwd), "symbolic-ref", "--short", f"refs/remotes/{remote}/HEAD"]
    )
    if proc.returncode == 0 and proc.stdout.strip():
        out.add(proc.stdout.strip().split("/", 1)[-1])
    return out


def _check_push(rest: list[str], cwd: Path, ctx: Context) -> Verdict:
    if not mode_at_least(ctx.cfg.autonomy.mode, "draft-pr"):
        return Verdict(
            False, f"git push needs mode draft-pr; autonomy.mode is {ctx.cfg.autonomy.mode}"
        )
    pos = []
    for tok in rest[1:]:
        base = tok.split("=", 1)[0]
        if base in _PUSH_DENY_FLAGS or tok.startswith("--force-with-lease"):
            return Verdict(False, f"git push {base} is never allowed")
        if tok.startswith("-"):
            continue
        pos.append(tok)
    if len(pos) != 2:
        return Verdict(
            False, "git push needs an explicit remote and one branch: git push origin BRANCH"
        )
    remote, refspec = pos
    if refspec.startswith("+"):
        return Verdict(False, "force push (+refspec) is never allowed")
    src, sep, dst = refspec.partition(":")
    if sep and not src:
        return Verdict(False, "deleting remote branches is never allowed")
    dst = (dst or src).removeprefix("refs/heads/")
    repo = _origin_repo(ctx, cwd, remote)
    if repo is None:
        return Verdict(False, f"cannot tell which GitHub repo remote '{remote}' is")
    mode = ctx.cfg.effective_mode(repo)
    if not mode_at_least(mode, "draft-pr"):
        return Verdict(
            False, f"git push needs mode draft-pr; effective mode for {repo} is {mode}", mode, repo
        )
    if dst in _default_branch(ctx, cwd, remote) or dst == "HEAD":
        return Verdict(False, f"pushing to the default branch ({dst}) is never allowed", mode, repo)
    return Verdict(True, "allowed", mode, repo)


def check_git(args: list[str], ctx: Context) -> Verdict:
    cwd, rest, err = _parse_git_globals(args, ctx)
    if err:
        return Verdict(False, err)
    if not rest:
        return Verdict(True, "help")
    sub = rest[0]
    if sub in GIT_NEVER:
        return Verdict(False, f"git {sub}: {GIT_NEVER[sub]}")
    if sub == "push":
        return _check_push(rest, cwd, ctx)
    if sub in GIT_READ:
        return Verdict(True, "read")
    if sub == "config":
        if any(t in GIT_CONFIG_READ_FLAGS for t in rest[1:]):
            return Verdict(True, "read")
        return Verdict(False, "git config may only read (--get, --list)")
    if sub == "remote":
        if len(rest) == 1 or rest[1] in GIT_REMOTE_READ:
            return Verdict(True, "read")
        return Verdict(False, "git remote may only list or show remotes")
    if sub in GIT_LOCAL_TRIAGE or sub in GIT_LOCAL_DRAFT:
        if sub not in GIT_LOCAL_TRIAGE and not mode_at_least(ctx.cfg.autonomy.mode, "draft-pr"):
            return Verdict(False, f"git {sub} needs mode draft-pr; mode is {ctx.cfg.autonomy.mode}")
        target = cwd
        if sub == "clone":
            target, reason = _clone_dest(rest, cwd)
            if reason:
                return Verdict(False, reason)
        if not _under(target, ctx.workspace):
            return Verdict(False, f"git {sub} is only allowed inside {ctx.workspace}")
        return Verdict(True, "local")
    return Verdict(False, f"git {sub} is not on the allow list")


# --- entry point ---------------------------------------------------------------


def _deny(tool: str, args: list[str], verdict: Verdict, mode: str) -> int:
    shown = " ".join([tool, *args])
    shown = events.redact(shown if len(shown) <= 200 else shown[:200] + "...")
    print(
        f"spare-change guard: denied `{shown}` (mode {mode}): {verdict.reason}.\n"
        "spare-change guard: this agent runs with limited GitHub permissions; record the"
        " intended action in your notes instead.",
        file=sys.stderr,
    )
    events.emit(
        "guard.denied",
        {
            "tool": tool,
            "args": events.redact(" ".join(args))[:300],
            "mode": mode,
            "repo": verdict.repo,
            "reason": verdict.reason,
            "cwd": str(Path.cwd()),
        },
        source="guard",
    )
    return DENIED_EXIT


def evaluate(tool: str, args: list[str], ctx: Context) -> Verdict:
    if tool == "gh":
        return check_gh(args, ctx)
    if tool == "git":
        return check_git(args, ctx)
    return Verdict(False, f"unknown tool {tool}")


def run_guard(tool: str, args: list[str]) -> int:
    if tool not in REAL:
        print(f"spare-change guard: unknown tool {tool}", file=sys.stderr)
        return 2
    try:
        cfg = load_config()
    except ConfigError as exc:
        verdict = Verdict(False, f"config unavailable, failing closed ({exc})".replace("\n", " "))
        return _deny(tool, args, verdict, "unknown")
    try:
        verdict = evaluate(tool, args, Context(cfg=cfg))
    except Exception as exc:  # fail closed on any parsing surprise
        verdict = Verdict(False, f"guard error, failing closed: {type(exc).__name__}: {exc}")
    if not verdict.allowed:
        return _deny(tool, args, verdict, cfg.autonomy.mode)
    real = REAL[tool]
    try:
        os.execv(real, [tool, *args])
    except OSError as exc:
        print(f"spare-change guard: cannot run {real}: {exc}", file=sys.stderr)
        return 127
    return 0  # not reached
