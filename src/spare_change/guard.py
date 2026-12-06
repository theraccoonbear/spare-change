"""Guard policy for gh and git.

gh: the agent's gh wrapper (/opt/spare-change/bin/gh) is a client of the
GitHub broker (spare_change.client). The broker evaluates this policy with
the caller's registered identity (hold, one-issue target, read-only) and only
then runs the real gh with the token. The agent never holds the token.

git: the wrapper runs `spare-change guard git ARGS...` locally, which checks
the call and execs /usr/bin/git. The agent has no Git credentials, so the git
rules only deny network writes (push) and operations that execute
configuration (config writes, clone --upload-pack/--template, unsafe -c keys).

Modes are ordered triage < comment < draft-pr. The effective mode for a repo
is min(autonomy.mode, repo.mode); repos not in the config are read-only
(triage). Reads are allowed for any repo. Every write is resolved to one
target repo, from -R/--repo, an issue or PR URL argument, GH_REPO, or the
GitHub remote of the working directory, and is judged by that repo's
effective mode. A write whose repo cannot be determined is denied.

The rules are data: GH_READ, GH_WRITES, GH_NEVER, API_WRITES, API_NEVER and
the git tables below. Write commands also have a flag allow list, so an
unknown flag is denied rather than passed through.

Labels: agents never create labels in any mode. `gh label create` and
`gh label clone` are on the never list, non-GET `gh api` calls to label
endpoints are not on API_WRITES, and adding a label the repo lacks (issue
edit --add-label, pr create --label, pr edit --add-label) is denied. The one
label the system creates is autonomy.attribution_label, on the owner path
(spare_change.post), outside the agent's reach.

Hold mode: when the identity is held (the broker sets SPARE_CHANGE_HOLD_WRITES=1
in the evaluation context), every GitHub write (gh write commands and non-GET
gh api calls) is denied before any other check, so the agent's drafts wait for
the owner (`spare-change task post`). A read-only identity (the dispatcher's)
is denied every write the same way. A one-issue identity may write only to its
own issue.

Calling /usr/bin/gh directly bypasses nothing: without the token it can only
make unauthenticated public reads.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from spare_change import clock, events, ghexec, paths
from spare_change.config import Config, ConfigError, load_config, mode_at_least

REAL = {"gh": "/usr/bin/gh", "git": "/usr/bin/git"}
DENIED_EXIT = 3
# Denial events keep a git call's full argv up to this many characters (git
# args carry no secrets, and the whole call is needed to diagnose a denial).
GIT_ARGS_LOG_MAX = 4096

# How many labels the labels_exist check reads (gh label list --limit).
LABEL_LIST_LIMIT = 500

# Env var that puts the agent in hold mode: GitHub writes are held for review.
HOLD_ENV = "SPARE_CHANGE_HOLD_WRITES"


def hold_writes(env: dict[str, str] | None = None) -> bool:
    value = (os.environ if env is None else env).get(HOLD_ENV, "")
    return value.strip().lower() in ("1", "true", "yes", "on")


# Hidden marker at the top of the agent's triage comment on an issue. The
# agent finds an earlier triage by it and edits that comment in place.
TRIAGE_MARKER = "<!-- spare-change:triage v1 -->"
TRIAGE_MARKER_PREFIX = "<!-- spare-change:triage v"

# Checks that call GitHub; skipped (and reported) in offline dry evaluation.
NETWORK_CHECKS = {
    "is_issue",
    "open_draft_limit",
    "daily_pr_limit",
    "own_draft_pr",
    "own_triage_comment",
    "labels_exist",
}

Runner = Callable[[list[str]], subprocess.CompletedProcess]


def default_runner(argv: list[str]) -> subprocess.CompletedProcess:
    """gh via the broker (or directly inside the broker); git locally."""
    return ghexec.run(argv, timeout=60)


@dataclass
class Verdict:
    allowed: bool
    reason: str = ""
    mode: str = "triage"
    repo: str | None = None
    skipped: list[str] = field(default_factory=list)


@dataclass
class Context:
    cfg: Config
    cwd: Path = field(default_factory=Path.cwd)
    workspace: Path = field(default_factory=paths.workspace_dir)
    runner: Runner = default_runner
    today: str = field(default_factory=lambda: clock.day(clock.now()))
    env: dict[str, str] = field(default_factory=lambda: dict(os.environ))
    # False: skip checks that call GitHub (dry evaluation without a token).
    network: bool = True
    # Set by the broker from the caller's registered identity.
    read_only: bool = False
    only_issue: tuple[str, int] | None = None


# --- gh rules ------------------------------------------------------------------

# Reads: allowed in every mode, for any repo.
GH_READ = {
    ("issue", "list"),
    ("issue", "view"),
    ("repo", "view"),
    ("repo", "clone"),
    ("pr", "list"),
    ("pr", "view"),
    ("label", "list"),
    ("auth", "status"),
    ("version", None),
    ("--version", None),
}

GH_NEVER: dict[tuple[str, str | None], str] = {
    ("pr", "merge"): "merging (including --auto) is never allowed; the owner decides what merges",
    ("pr", "ready"): "marking a PR ready for review is never allowed; the owner decides",
    ("pr", "close"): "closing PRs is never allowed",
    ("issue", "delete"): "deleting issues is never allowed",
    ("issue", "transfer"): "transferring issues is never allowed",
    ("label", "delete"): "deleting labels is never allowed",
    ("label", "edit"): "editing labels is never allowed",
    ("label", "create"): (
        "creating labels is never allowed for agents; use labels that already exist and"
        " raise missing ones in the report"
    ),
    ("label", "clone"): "copying labels between repos is never allowed",
    ("repo", "delete"): "deleting repos is never allowed",
    ("repo", "edit"): "editing repo settings (including auto-merge) is never allowed",
    ("repo", "archive"): "archiving repos is never allowed",
    ("repo", "rename"): "renaming repos is never allowed",
    ("auth", "token"): "printing tokens is never allowed",
    ("auth", "login"): "changing gh auth is never allowed",
    ("auth", "logout"): "changing gh auth is never allowed",
    ("secret", None): "managing secrets is never allowed",
    ("variable", None): "managing variables is never allowed",
    ("release", None): "releases are never allowed",
    ("workflow", None): "running or changing workflows is never allowed",
    ("ruleset", None): "rulesets are the owner's",
}


def _flags(*specs: tuple[str, str, bool]) -> dict[str, tuple[str, bool]]:
    """(short, long, takes_value) -> {spelling: (canonical, takes_value)}."""
    out: dict[str, tuple[str, bool]] = {}
    for short, long, takes in specs:
        canon = long.lstrip("-")
        out[long] = (canon, takes)
        if short:
            out[short] = (canon, takes)
    return out


_REPO_F = ("-R", "--repo", True)
_BODY_F = (("-b", "--body", True), ("-F", "--body-file", True))
_TITLE_F = ("-t", "--title", True)
_LABEL_F = (("", "--add-label", True), ("", "--remove-label", True))


@dataclass(frozen=True)
class WriteSpec:
    min_mode: str
    flags: dict[str, tuple[str, bool]]
    # issue: issue numbers or URLs (one, or several with many=True)
    # pr: one PR number or URL; pr?: optional (gh uses the current branch)
    # none: no positional arguments
    target: str
    checks: tuple[str, ...] = ()
    many: bool = False


GH_WRITES: dict[tuple[str, str], WriteSpec] = {
    # comment mode: the repo's issues only
    ("issue", "comment"): WriteSpec(
        "comment", _flags(*_BODY_F, _REPO_F), "issue", checks=("is_issue",)
    ),
    ("issue", "edit"): WriteSpec(
        "comment",
        _flags(*_LABEL_F, _TITLE_F, *_BODY_F, _REPO_F),
        "issue",
        checks=("is_issue", "opt_in_label", "labels_exist"),
        many=True,
    ),
    ("issue", "close"): WriteSpec(
        "comment",
        _flags(
            ("-c", "--comment", True),
            ("-r", "--reason", True),
            ("", "--duplicate-of", True),
            _REPO_F,
        ),
        "issue",
        checks=("is_issue", "close_reason"),
    ),
    # draft-pr mode: own draft PRs only
    ("pr", "comment"): WriteSpec(
        "draft-pr", _flags(*_BODY_F, _REPO_F), "pr", checks=("own_draft_pr",)
    ),
    ("pr", "edit"): WriteSpec(
        "draft-pr",
        _flags(_TITLE_F, *_BODY_F, *_LABEL_F, ("-B", "--base", True), _REPO_F),
        "pr?",
        checks=("own_draft_pr", "labels_exist"),
    ),
    ("pr", "create"): WriteSpec(
        "draft-pr",
        _flags(
            _TITLE_F,
            *_BODY_F,
            ("-B", "--base", True),
            ("-H", "--head", True),
            ("-d", "--draft", False),
            ("-f", "--fill", False),
            ("-l", "--label", True),
            ("-T", "--template", True),
            ("", "--no-maintainer-edit", False),
            ("", "--dry-run", False),
            _REPO_F,
        ),
        "none",
        checks=("require_draft", "labels_exist", "open_draft_limit", "daily_pr_limit"),
    ),
}

# gh api: every non-GET call must match API_WRITES; API_NEVER only gives a
# clearer message for the most important denials. Paths are normalized
# (no leading slash, host or query) and matched case-insensitively.
_R = r"repos/(?P<owner>[A-Za-z0-9_.-]+)/(?P<name>[A-Za-z0-9_.-]+)"

API_NEVER: list[tuple[re.Pattern, str]] = [
    (re.compile(rf"^{_R}/pulls/\d+/merge$", re.I), "merging is never allowed"),
    (re.compile(rf"^{_R}/merges$", re.I), "merging is never allowed"),
    (
        re.compile(rf"^{_R}/branches/.+/protection", re.I),
        "changing branch protection is never allowed",
    ),
    (re.compile(rf"^{_R}/rulesets", re.I), "changing rulesets is never allowed"),
    (
        re.compile(rf"^{_R}/git/refs", re.I),
        "changing refs (including deleting branches) is never allowed",
    ),
    (re.compile(rf"^{_R}/contents/", re.I), "writing files through the API is never allowed"),
    (
        re.compile(rf"^{_R}/?$", re.I),
        "changing or deleting repos (including auto-merge settings) is never allowed",
    ),
]


@dataclass(frozen=True)
class ApiWrite:
    method: str
    pattern: re.Pattern
    min_mode: str
    action: str
    checks: tuple[str, ...] = ()


API_WRITES: list[ApiWrite] = [
    ApiWrite(
        "POST",
        re.compile(rf"^{_R}/issues/(?P<number>\d+)/comments$", re.I),
        "comment",
        "comment on an issue",
        ("is_issue",),
    ),
    ApiWrite(
        "PATCH",
        re.compile(rf"^{_R}/issues/comments/(?P<comment>\d+)$", re.I),
        "comment",
        "update the agent's own triage comment",
        ("own_triage_comment", "body_has_marker"),
    ),
]

_API_FLAGS = _flags(
    ("-X", "--method", True),
    ("-H", "--header", True),
    ("-f", "--raw-field", True),
    ("-F", "--field", True),
    ("", "--input", True),
    ("-q", "--jq", True),
    ("-t", "--template", True),
    ("", "--cache", True),
    ("-p", "--preview", True),
    ("", "--hostname", True),
)


def _parse_flags(
    args: list[str], spec: dict[str, tuple[str, bool]], strict: bool = True
) -> tuple[dict[str, list[str]], list[str], str | None]:
    """Split args into {canonical flag: [values]} and positionals.

    strict: an unknown flag is an error. Otherwise it is taken as boolean.
    """
    flags: dict[str, list[str]] = {}
    pos: list[str] = []
    i = 0
    only_pos = False
    while i < len(args):
        tok = args[i]
        i += 1
        if only_pos or tok == "-" or not tok.startswith("-"):
            pos.append(tok)
            continue
        if tok == "--":
            only_pos = True
            continue
        if tok.startswith("--"):
            name, eq, val = tok.partition("=")
            attached = bool(eq)
        else:
            name, val = tok[:2], tok[2:]
            attached = bool(val)
        known = spec.get(name)
        if known is None:
            if strict:
                return flags, pos, f"flag {name} is not allowed here"
            flags.setdefault(name.lstrip("-"), []).append(val if attached else "true")
            continue
        canon, takes = known
        if takes:
            if not attached:
                if i >= len(args):
                    return flags, pos, f"{name} needs a value"
                val = args[i]
                i += 1
            flags.setdefault(canon, []).append(val)
        else:
            if attached and not tok.startswith("--"):
                return flags, pos, f"combined short flags ({tok}) are not allowed"
            flags.setdefault(canon, []).append(val if attached else "true")
    return flags, pos, None


def _last(flags: dict[str, list[str]], name: str) -> str | None:
    values = flags.get(name)
    return values[-1] if values else None


_REMOTE = re.compile(r"github\.com[:/]+([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$")
_TARGET_URL = re.compile(
    r"^https?://(?:www\.)?github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/(issues|pull)/(\d+)"
    r"(?:[/?#].*)?$",
    re.I,
)
_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")


def repo_from_url(url: str) -> str | None:
    m = _REMOTE.search(url.strip())
    return f"{m.group(1)}/{m.group(2)}" if m else None


def normalize_repo(value: str) -> str | None:
    """OWNER/REPO from OWNER/REPO, github.com/OWNER/REPO or a github.com URL."""
    v = re.sub(r"^https?://", "", value.strip()).removesuffix(".git").strip("/")
    parts = v.split("/")
    if len(parts) == 3:
        if parts[0].lower() not in ("github.com", "www.github.com"):
            return None
        parts = parts[1:]
    if len(parts) != 2 or not all(_NAME.match(p) for p in parts):
        return None
    return "/".join(parts)


def _origin_repo(ctx: Context, cwd: Path, remote: str = "origin") -> str | None:
    proc = ctx.runner([REAL["git"], "-C", str(cwd), "remote", "get-url", remote])
    if proc.returncode != 0:
        return None
    return repo_from_url(proc.stdout)


def _cwd_repo(ctx: Context) -> str | None:
    """The one GitHub repo the working directory's remotes point to, or None
    when there is none or more than one (gh might pick either)."""
    proc = ctx.runner([REAL["git"], "-C", str(ctx.cwd), "remote", "-v"])
    if proc.returncode != 0:
        return None
    found: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            repo = repo_from_url(parts[1])
            if repo:
                found[repo.lower()] = repo
    return next(iter(found.values())) if len(found) == 1 else None


def _default_repo(ctx: Context) -> tuple[str | None, str | None]:
    """Repo gh would use without -R: GH_REPO, else the working directory."""
    env_repo = ctx.env.get("GH_REPO")
    if env_repo:
        repo = normalize_repo(env_repo)
        return (repo, None) if repo else (None, f"cannot read GH_REPO '{env_repo}'")
    return _cwd_repo(ctx), None


def _gh_json(ctx: Context, argv: list[str]):
    proc = ctx.runner([REAL["gh"], *argv])
    if proc.returncode != 0:
        raise RuntimeError(f"gh {' '.join(argv[:2])} failed: {proc.stderr.strip()[:160]}")
    try:
        return json.loads(proc.stdout or "null")
    except ValueError:
        raise RuntimeError(f"gh {' '.join(argv[:2])} returned bad JSON") from None


def _login(ctx: Context) -> str:
    proc = ctx.runner([REAL["gh"], "api", "user", "--jq", ".login"])
    return proc.stdout.strip() if proc.returncode == 0 else ""


@dataclass
class Call:
    """A parsed write: what the checks look at."""

    label: str
    flags: dict[str, list[str]]
    pos: list[str]
    repo: str
    numbers: list[int]
    args: list[str]


def _label_values(flags: dict[str, list[str]], *names: str) -> list[str]:
    out = []
    for name in names:
        for value in flags.get(name, []):
            out += [v.strip() for v in value.split(",") if v.strip()]
    return out


def _field_value(ctx: Context, raw: str, from_file: bool) -> str | None:
    """Value of one -f/-F field; -F reads @FILE. None when unreadable."""
    if from_file and raw.startswith("@"):
        if raw == "@-":
            return None
        try:
            with open(ctx.cwd / raw[1:], encoding="utf-8", errors="replace") as fh:
                return fh.read(1_000_000)
        except OSError:
            return None
    return raw


def _check(name: str, call: Call, ctx: Context) -> str | None:
    """Return a denial reason, or None when the check passes."""
    cfg, repo = ctx.cfg, call.repo
    if name == "is_issue":
        for n in call.numbers:
            try:
                data = _gh_json(ctx, ["api", f"repos/{repo}/issues/{n}"])
            except RuntimeError as exc:
                return f"cannot confirm that {repo}#{n} is an issue ({exc})"
            if not isinstance(data, dict) or "number" not in data:
                return f"cannot confirm that {repo}#{n} is an issue"
            if data.get("pull_request"):
                return f"{repo}#{n} is a pull request; comment mode covers issues only"
        return None
    if name == "opt_in_label":
        rc = cfg.repo(repo)
        optin = (rc.label if rc else "agent-ok").lower()
        names = _label_values(call.flags, "add-label", "remove-label")
        if any(n.lower() == optin for n in names):
            return f"the opt-in label '{optin}' is the owner's to add or remove"
        return None
    if name == "labels_exist":
        # Agents never create labels. Adding a label the repo lacks is denied
        # here, whatever gh or the API would do with an unknown name.
        names = _label_values(call.flags, "add-label", "label")
        if not names:
            return None
        argv = ["label", "list", "-R", repo, "--limit", str(LABEL_LIST_LIMIT), "--json", "name"]
        try:
            data = _gh_json(ctx, argv) or []
            existing = {str(x["name"]).lower() for x in data}
        except (RuntimeError, KeyError, TypeError):
            return f"cannot confirm that the labels exist in {repo}"
        missing = [n for n in names if n.lower() not in existing]
        if missing:
            return (
                f"label {', '.join(repr(n) for n in missing)} does not exist in {repo};"
                " agents never create labels"
            )
        return None
    if name == "close_reason":
        comment = _last(call.flags, "comment")
        if not comment or not comment.strip():
            return "gh issue close needs --comment saying why"
        reason = (_last(call.flags, "reason") or "").strip().lower()
        dup = _last(call.flags, "duplicate-of")
        if dup:
            if reason not in ("", "duplicate"):
                return "gh issue close --duplicate-of takes no other --reason"
            m = _TARGET_URL.match(dup.strip())
            same_repo = bool(
                m
                and m.group(3).lower() == "issues"
                and f"{m.group(1)}/{m.group(2)}".lower() == call.repo.lower()
            )
            if not (re.fullmatch(r"#?\d+", dup.strip()) or same_repo):
                return "gh issue close --duplicate-of must name an issue in the same repo"
            return None
        if reason != "not planned":
            return (
                "gh issue close is allowed only with --reason 'not planned' or with"
                " --duplicate-of N; closing as completed is the owner's call"
            )
        return None
    if name == "require_draft":
        value = _last(call.flags, "draft")
        if value is not None and value.lower() not in ("false", "0"):
            return None
        return "gh pr create requires --draft"
    if name == "open_draft_limit":
        limit = cfg.autonomy.max_open_draft_prs
        try:
            count = 0
            for r in cfg.repos:
                argv = ["pr", "list", "-R", r.name, "--author", "@me", "--state", "open"]
                prs = _gh_json(ctx, [*argv, "--json", "number,isDraft"]) or []
                count += sum(1 for p in prs if p.get("isDraft"))
        except RuntimeError as exc:
            return f"cannot count open draft PRs: {exc}"
        if count >= limit:
            return f"{count} open draft PRs already (max_open_draft_prs = {limit})"
        return None
    if name == "daily_pr_limit":
        limit = cfg.autonomy.max_new_prs_per_day
        try:
            count = 0
            for r in cfg.repos:
                argv = ["pr", "list", "-R", r.name, "--author", "@me", "--state", "all"]
                argv += ["--search", f"created:>={ctx.today}", "--json", "number"]
                count += len(_gh_json(ctx, argv) or [])
        except RuntimeError as exc:
            return f"cannot count today's PRs: {exc}"
        if count >= limit:
            return f"{count} PRs opened today already (max_new_prs_per_day = {limit})"
        return None
    if name == "own_draft_pr":
        ref = str(call.numbers[0]) if call.numbers else ""
        argv = ["pr", "view", *([ref] if ref else []), "--json", "author,isDraft", "-R", repo]
        try:
            pr = _gh_json(ctx, argv)
        except RuntimeError:
            pr = None
        login = _login(ctx)
        if not pr or not login:
            return "cannot confirm the PR is an own draft"
        if not pr.get("isDraft") or (pr.get("author") or {}).get("login") != login:
            return "only the agent's own draft PRs may be edited or commented on"
        return None
    if name == "own_triage_comment":
        cid = call.numbers[0]
        try:
            data = _gh_json(ctx, ["api", f"repos/{repo}/issues/comments/{cid}"])
        except RuntimeError as exc:
            return f"cannot read comment {cid} ({exc})"
        login = _login(ctx)
        data = data if isinstance(data, dict) else {}
        if (
            not login
            or (data.get("user") or {}).get("login") != login
            or TRIAGE_MARKER_PREFIX not in (data.get("body") or "")
            or "/issues/" not in (data.get("html_url") or "")
        ):
            return (
                "only the agent's own triage comment (with the spare-change marker) may be edited"
            )
        if ctx.only_issue is not None:
            want = f"/{ctx.only_issue[0]}/issues/{ctx.only_issue[1]}#".lower()
            if want not in (data.get("html_url") or "").lower():
                return (
                    f"this agent may edit only its comment on"
                    f" {ctx.only_issue[0]}#{ctx.only_issue[1]}"
                )
        return None
    if name == "body_has_marker":
        if call.flags.get("input"):
            return "use -F body=@FILE (not --input) so the guard can check the body"
        bodies = []
        for flag, from_file in (("raw-field", False), ("field", True)):
            for kv in call.flags.get(flag, []):
                key, _, raw = kv.partition("=")
                if key == "body":
                    bodies.append(_field_value(ctx, raw, from_file))
        if not bodies:
            return "the update needs a body field (-F body=@FILE)"
        if any(b is None or TRIAGE_MARKER_PREFIX not in b for b in bodies):
            return "the updated comment must keep the spare-change triage marker"
        return None
    return f"unknown check {name}"


def _run_checks(checks: tuple[str, ...], call: Call, ctx: Context, mode: str) -> Verdict:
    skipped = []
    for name in checks:
        if name in NETWORK_CHECKS and not ctx.network:
            skipped.append(name)
            continue
        reason = _check(name, call, ctx)
        if reason:
            return Verdict(False, reason, mode, call.repo, skipped)
    return Verdict(True, "allowed", mode, call.repo, skipped)


def _hold_denial(label: str, ctx: Context) -> Verdict | None:
    if ctx.read_only:
        return Verdict(
            False,
            f"{label}: this identity is read-only; GitHub writes run only on the owner path"
            " in the broker container",
            "read-only",
        )
    if not hold_writes(ctx.env):
        return None
    return Verdict(
        False,
        f"{label}: GitHub writes are held for owner review ({HOLD_ENV}=1). Write the"
        " draft to comment_path and record it with `spare-change task done`; the owner"
        " posts it later",
        "held",
    )


def _mode_denial(label: str, need: str, repo: str, ctx: Context) -> Verdict | None:
    cfg = ctx.cfg
    listed = cfg.repo(repo)
    mode = cfg.effective_mode(repo)
    if mode_at_least(mode, need):
        return None
    where = f"effective mode for {repo} is {mode}"
    if listed is None:
        where += " (not in config: read-only)"
    return Verdict(False, f"{label} needs mode {need}; {where}", mode, repo)


def _one_issue_denial(label: str, repo: str, numbers: list[int], target: str, ctx: Context):
    """A one-issue identity may write only to its issue."""
    if ctx.only_issue is None:
        return None
    want_repo, want_n = ctx.only_issue
    msg = f"{label}: this agent may write only to {want_repo}#{want_n}"
    if repo.lower() != want_repo.lower():
        return Verdict(False, msg, ctx.cfg.effective_mode(repo), repo)
    if target != "issue" or not numbers or any(n != want_n for n in numbers):
        return Verdict(False, msg, ctx.cfg.effective_mode(repo), repo)
    return None


def _resolve_targets(
    spec: WriteSpec, label: str, flags: dict[str, list[str]], pos: list[str], ctx: Context
) -> tuple[str | None, list[int], str | None]:
    """(repo, issue or PR numbers, denial reason)."""
    explicit = None
    raw = _last(flags, "repo")
    if raw is not None:
        explicit = normalize_repo(raw)
        if explicit is None:
            return None, [], f"cannot read repo '{raw}'; use OWNER/REPO on github.com"
    numbers: list[int] = []
    url_repos: dict[str, str] = {}
    if spec.target in ("issue", "pr", "pr?"):
        noun = "an issue" if spec.target == "issue" else "a PR"
        if not pos and spec.target != "pr?":
            return None, [], f"{label} needs {noun} number or URL"
        if len(pos) > 1 and not spec.many:
            return None, [], f"{label} takes one target at a time"
        for p in pos:
            m = _TARGET_URL.match(p)
            if m:
                kind = "issue" if m.group(3).lower() == "issues" else "pr"
                if (spec.target == "issue") != (kind == "issue"):
                    what = "a pull request" if kind == "pr" else "an issue"
                    return None, [], f"{p} is {what}; {label} needs {noun}"
                url_repos[f"{m.group(1)}/{m.group(2)}".lower()] = f"{m.group(1)}/{m.group(2)}"
                numbers.append(int(m.group(4)))
            elif re.fullmatch(r"#?\d+", p):
                numbers.append(int(p.lstrip("#")))
            else:
                return None, [], f"{label}: cannot read target '{p}'; use a number or URL"
    elif pos:
        return None, [], f"{label} takes no positional arguments"
    if len(url_repos) > 1:
        return None, [], f"{label}: targets are in more than one repo"
    url_repo = next(iter(url_repos.values()), None)
    if url_repo and explicit and url_repo.lower() != explicit.lower():
        return None, [], f"{label}: the URL is in {url_repo} but --repo says {explicit}"
    repo = url_repo or explicit
    if repo is None:
        repo, err = _default_repo(ctx)
        if err:
            return None, [], err
    if repo is None:
        return None, [], f"{label}: cannot determine the target repo; pass -R OWNER/REPO"
    return repo, numbers, None


def _check_gh_write(cmd: str, sub: str, spec: WriteSpec, args: list[str], ctx: Context) -> Verdict:
    label = f"gh {cmd} {sub}"
    held = _hold_denial(label, ctx)
    if held:
        return held
    cfg = ctx.cfg
    if not mode_at_least(cfg.autonomy.mode, spec.min_mode):
        return Verdict(
            False, f"{label} needs mode {spec.min_mode}; autonomy.mode is {cfg.autonomy.mode}"
        )
    flags, pos, err = _parse_flags(args[2:], spec.flags)
    if err:
        return Verdict(False, f"{label}: {err}")
    repo, numbers, err = _resolve_targets(spec, label, flags, pos, ctx)
    if err or repo is None:
        return Verdict(False, err or f"{label}: no repo")
    listed = cfg.repo(repo)
    repo = listed.name if listed else repo
    denial = _mode_denial(label, spec.min_mode, repo, ctx) or _one_issue_denial(
        label, repo, numbers, spec.target, ctx
    )
    if denial:
        return denial
    call = Call(label, flags, pos, repo, numbers, args)
    return _run_checks(spec.checks, call, ctx, cfg.effective_mode(repo))


def _api_path(raw: str) -> str | None:
    """Normalize an endpoint; None for a host other than api.github.com."""
    path = raw.strip()
    if re.match(r"^https?://", path, re.I):
        m = re.match(r"^https?://api\.github\.com/(.*)$", path, re.I)
        if not m:
            return None
        path = m.group(1)
    return path.split("?", 1)[0].split("#", 1)[0].strip("/")


def _api_method(flags: dict[str, list[str]]) -> str:
    """The HTTP method gh uses: the last -X/--method, else POST when fields or
    --input are given, else GET."""
    body = any(flags.get(f) for f in ("raw-field", "field", "input"))
    return (_last(flags, "method") or ("POST" if body else "GET")).upper()


def gh_call_kind(args: list[str]) -> dict:
    """For logging: {"write": bool}, plus "method" for `gh api`.

    `gh api` gets the effective HTTP method exactly as _check_api parses it
    ("unknown" if the flags do not parse) and write = method is not GET.
    Other commands are writes when they are on the GH_WRITES list.
    """
    if not args:
        return {"write": False}
    if args[0] == "api":
        flags, _pos, err = _parse_flags(args[1:], _API_FLAGS, strict=False)
        method = "unknown" if err else _api_method(flags)
        return {"method": method, "write": method != "GET"}
    sub = args[1] if len(args) > 1 and not args[1].startswith("-") else ""
    return {"write": (args[0], sub) in GH_WRITES}


def _check_api(args: list[str], ctx: Context) -> Verdict:
    flags, pos, err = _parse_flags(args[1:], _API_FLAGS, strict=False)
    if err:
        return Verdict(False, f"gh api: {err}")
    if not pos:
        return Verdict(False, "gh api needs an endpoint")
    path = _api_path(pos[0])
    if path is not None and path.split("/")[0].lower() == "graphql":
        return Verdict(
            False, "gh api graphql is not allowed (it can merge or enable auto-merge); use REST"
        )
    if any("method-override" in h.lower() for h in flags.get("header", [])):
        return Verdict(False, "gh api with a method override header is not allowed")
    method = _api_method(flags)
    host = _last(flags, "hostname")
    if path is None or (host and host.lower() != "github.com"):
        return Verdict(False, f"gh api {method}: only api.github.com is allowed")
    if method == "GET":
        return Verdict(True, "read")
    held = _hold_denial(f"gh api {method}", ctx)
    if held:
        return held
    if "%" in path or any(seg in (".", "..") for seg in path.split("/")):
        return Verdict(False, f"gh api {method}: encoded or relative path segments are not allowed")
    if "{owner}" in path or "{repo}" in path:
        default, err = _default_repo(ctx)
        if default is None:
            return Verdict(
                False, err or f"gh api {method} {path}: cannot determine the repo for {{owner}}"
            )
        owner, name = default.split("/")
        path = path.replace("{owner}", owner).replace("{repo}", name)
    for pattern, message in API_NEVER:
        if pattern.match(path):
            return Verdict(False, f"gh api {method} {path}: {message}")
    for rule in API_WRITES:
        m = rule.pattern.match(path)
        if rule.method != method or not m:
            continue
        repo = f"{m.group('owner')}/{m.group('name')}"
        listed = ctx.cfg.repo(repo)
        repo = listed.name if listed else repo
        label = f"gh api {method} ({rule.action})"
        denial = _mode_denial(label, rule.min_mode, repo, ctx)
        if denial:
            return denial
        groups = m.groupdict()
        if groups.get("number"):
            denial = _one_issue_denial(label, repo, [int(groups["number"])], "issue", ctx)
        elif ctx.only_issue and repo.lower() != ctx.only_issue[0].lower():
            denial = _one_issue_denial(label, repo, [], "issue", ctx)
        if denial:
            return denial
        number = groups.get("number") or groups.get("comment")
        call = Call(label, flags, pos, repo, [int(number)] if number else [], args)
        return _run_checks(rule.checks, call, ctx, ctx.cfg.effective_mode(repo))
    return Verdict(False, f"gh api {method} {path} is not on the allow list for writes")


def check_gh(args: list[str], ctx: Context) -> Verdict:
    if not args or args[0] in ("help", "--help", "-h"):
        return Verdict(True, "help")
    cmd = args[0]
    sub = args[1] if len(args) > 1 and not args[1].startswith("-") else None
    for key in ((cmd, sub), (cmd, None)):
        if key in GH_NEVER:
            return Verdict(False, GH_NEVER[key])
    if (cmd, sub) == ("auth", "status") and any(
        a in ("-t", "--show-token") or a.startswith("--show-token=") for a in args[2:]
    ):
        return Verdict(False, "printing tokens is never allowed")
    if cmd == "api":
        return _check_api(args, ctx)
    if (cmd, sub) in GH_READ or (cmd, None) in GH_READ:
        return Verdict(True, "read")
    spec = GH_WRITES.get((cmd, sub or ""))
    if spec is not None and sub:
        return _check_gh_write(cmd, sub, spec, args, ctx)
    return Verdict(False, f"gh {cmd}{' ' + sub if sub else ''} is not on the allow list")


# --- git rules -----------------------------------------------------------------

# The agent has no Git credentials (clones of the public repos use plain https),
# so the local git guard denies only network writes and operations that
# execute configuration. Everything else is allowed anywhere.
PUSH_DENIED = (
    "git push is not supported: the agent has no Git credentials. Pushes for draft"
    " PRs will go through the GitHub broker later (docs/ROADMAP.md)"
)
GIT_NEVER = {
    "send-email": "sending mail is not allowed",
    "imap-send": "sending mail is not allowed",
    "http-push": "pushing is not supported",
    "daemon": "serving repositories is not allowed",
}
# Explicit read actions of `git config`, with the (min, max) positionals each takes.
GIT_CONFIG_READ_ACTIONS = {
    "--get": (1, 2),
    "--get-all": (1, 2),
    "--get-regexp": (1, 2),
    "--get-urlmatch": (2, 2),
    "--list": (0, 0),
    "-l": (0, 0),
}
# Options that only modify what a read action prints or where it looks. They
# never make a call read-only on their own.
# --includes / --no-includes choose whether include.path files are followed
# while looking values up (Claude Code sends `--local --includes -z --list`).
GIT_CONFIG_READ_MODIFIERS = {
    "--global", "--system", "--local", "--worktree", "--show-origin", "--show-scope",
    "--null", "-z", "--name-only", "--bool", "--int", "--bool-or-int", "--path",
    "--includes", "--no-includes",
}  # fmt: skip
GIT_CONFIG_WRITE_FLAGS = {
    "--add", "--unset", "--unset-all", "--replace-all", "--rename-section",
    "--remove-section", "-e", "--edit",
}  # fmt: skip
# Flags that make git run a program on the remote or local side.
GIT_EXEC_FLAGS = {"--upload-pack", "--receive-pack", "--exec"}

# `git -c KEY=VALUE` is allowed only when every pair is one of these hardening
# or display settings (Claude Code passes them on its own background git
# calls), the subcommand is read-only and local (GIT_C_SUBCOMMANDS), and -C or
# --git-dir stays inside ~/workspace. Keys are matched case-insensitively.
# Nothing here names a program to run, except the one exact
# core.alternateRefsCommand string Claude Code sends.
CLAUDE_ALTERNATE_REFS_COMMAND = (
    "f() { git --git-dir=\"$1\" for-each-ref --format='%(objectname)'; }; f"
)
_BOOL = {"true", "false"}
_COLOR = {"always", "never", "auto", "true", "false"}
GIT_C_EXACT: dict[str, set[str]] = {
    "core.askpass": {""},
    "core.hookspath": {"/dev/null"},
    "core.fsmonitor": {"", "false"},
    "protocol.ext.allow": {"never"},
    "protocol.file.allow": {"never"},
    "submodule.recurse": {"false"},
    "log.showsignature": {"false"},
    "safe.barerepository": {"explicit"},
    "core.alternaterefscommand": {CLAUDE_ALTERNATE_REFS_COMMAND},
    # Also sent by Claude Code; each only switches something off.
    "log.mailmap": {"false"},
    "gc.auto": {"0"},
    "maintenance.auto": {"false"},
    "diff.autorefreshindex": {"false"},
}
_HOOK_ENABLED = re.compile(r"^hook\.[a-z0-9-]+\.enabled$")
GIT_C_SUBCOMMANDS = {
    "status", "log", "diff", "show", "ls-files", "ls-tree", "rev-parse", "rev-list",
    "for-each-ref", "cat-file", "branch", "symbolic-ref", "config", "merge-base",
    "describe", "blame", "check-ignore", "remote",
}  # fmt: skip
_BRANCH_MUTATING = {
    "-d", "-D", "--delete", "-m", "-M", "--move", "-c", "-C", "--copy", "-f", "--force",
    "-u", "--set-upstream-to", "--unset-upstream", "--edit-description", "-t", "--track",
    "--no-track", "--create-reflog",
}  # fmt: skip
_BRANCH_VALUE_FLAGS = {
    "--contains", "--no-contains", "--merged", "--no-merged", "--points-at", "--format",
    "--sort", "--column",
}  # fmt: skip
_GIT_GLOBAL_VALUE = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path"}
_CLONE_DENY_FLAGS = {"-u", "--upload-pack", "--template"}


def git_c_pair_allowed(pair: str) -> bool:
    """One `-c KEY=VALUE` against the exact allow-list."""
    if "=" not in pair:
        return False
    key, value = pair.split("=", 1)
    key = key.lower()
    if key in GIT_C_EXACT:
        return value in GIT_C_EXACT[key]
    if key == "format.pretty":
        return "!" not in value and "`" not in value and "$(" not in value
    if key == "color.ui" or (key.startswith("color.") and key.count(".") >= 1):
        return value.lower() in _COLOR
    if key in ("core.quotepath", "core.ignorecase"):
        return value.lower() in _BOOL
    if _HOOK_ENABLED.match(key):
        return value.lower() == "false"
    return False


def _under(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


@dataclass
class GitGlobals:
    cwd: Path
    rest: list[str]
    c_pairs: list[str] = field(default_factory=list)
    dirs: list[tuple[str, Path]] = field(default_factory=list)  # (-C or --git-dir, path)


def _parse_git_globals(args: list[str], ctx: Context) -> tuple[GitGlobals, str | None]:
    """Split global options from the subcommand; return a denial reason for
    options that are never allowed."""
    g = GitGlobals(ctx.cwd, [])
    i = 0
    while i < len(args):
        tok = args[i]
        if not tok.startswith("-"):
            break
        if tok in ("--version", "--help", "-h"):
            g.rest = ["version"]
            return g, None
        if tok == "-C":
            if i + 1 >= len(args):
                return g, "git -C needs a path"
            g.cwd = (g.cwd / args[i + 1]).resolve()
            g.dirs.append(("-C", g.cwd))
            i += 2
            continue
        if tok == "-c":
            if i + 1 >= len(args):
                return g, "git -c needs key=value"
            pair = args[i + 1]
            if not git_c_pair_allowed(pair):
                return g, f"git -c {pair.split('=', 1)[0]} is not allowed"
            g.c_pairs.append(pair)
            i += 2
            continue
        if tok == "--config-env" or tok.startswith("--config-env="):
            return g, "git --config-env is not allowed"
        if tok in ("--git-dir", "--work-tree") or tok.startswith(("--git-dir=", "--work-tree=")):
            name, eq, val = tok.partition("=")
            if not eq:
                if i + 1 >= len(args):
                    return g, f"git {name} needs a path"
                val = args[i + 1]
                i += 1
            path = (g.cwd / val).resolve()
            if not _under(path, ctx.workspace):
                return g, f"git {name} is not allowed outside {ctx.workspace}"
            g.dirs.append((name, path))
            i += 1
            continue
        if tok == "--exec-path" or tok.startswith("--exec-path="):
            return g, "git --exec-path is not allowed"
        if tok in _GIT_GLOBAL_VALUE:
            i += 2
            continue
        i += 1
    g.rest = args[i:]
    return g, None


def _read_only_with_c(rest: list[str]) -> bool:
    """Whether the subcommand (and its arguments) only reads, for -c calls."""
    sub, tail = rest[0], rest[1:]
    if sub not in GIT_C_SUBCOMMANDS:
        return False
    if sub == "branch":
        if any(t.split("=", 1)[0] in _BRANCH_MUTATING for t in tail):
            return False
        listing = any(t in ("-l", "--list") for t in tail)
        skip = False
        for t in tail:
            if skip:
                skip = False
                continue
            if t in _BRANCH_VALUE_FLAGS:
                skip = True
                continue
            if not t.startswith("-") and not listing:
                return False
        return True
    if sub == "symbolic-ref":
        if any(t in ("-d", "--delete", "-m") for t in tail):
            return False
        return len([t for t in tail if not t.startswith("-")]) == 1
    if sub == "config":
        return _config_read_only(tail)
    if sub == "remote":
        return _remote_read_only(tail)
    return True


def _remote_read_only(tail: list[str]) -> bool:
    """`git remote` read forms only: no args, -v, get-url, show -n NAME."""
    if all(t in ("-v", "--verbose") for t in tail):
        return True
    action, args = tail[0], tail[1:]
    if action == "get-url":
        names = [t for t in args if not t.startswith("-")]
        flags = [t for t in args if t.startswith("-")]
        return len(names) == 1 and all(f in ("--push", "--all") for f in flags)
    if action == "show":
        return len(args) == 2 and args[0] == "-n" and not args[1].startswith("-")
    return False


_CONFIG_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]*$")
_CONFIG_SUBSECTION_KEY = re.compile(r"^[A-Za-z0-9-]+\.[^\n]+\.[A-Za-z0-9-]+$")
_CONFIG_KEY_READ_FLAGS = {
    "--global", "--system", "--local", "--worktree", "--show-origin", "--show-scope",
    "--null", "-z", "--bool", "--int", "--includes", "--no-includes",
}  # fmt: skip
_CONFIG_KEY_DENIED_WORDS = {
    "get", "list", "set", "unset", "edit", "rename-section", "remove-section",
}  # fmt: skip


def _config_key_read(tail: list[str]) -> bool:
    """`git config KEY`: exactly one positional (the key) plus read-scope options."""
    keys: list[str] = []
    i = 0
    while i < len(tail):
        tok = tail[i]
        if tok == "--default":
            if i + 1 >= len(tail):
                return False
            i += 2
            continue
        if tok.startswith(("--type=", "--default=")) or tok in _CONFIG_KEY_READ_FLAGS:
            i += 1
            continue
        if tok.startswith("-"):
            return False
        keys.append(tok)
        i += 1
    if len(keys) != 1:
        return False
    key = keys[0]
    if key in _CONFIG_KEY_DENIED_WORDS:
        return False
    return bool(_CONFIG_KEY.match(key) or _CONFIG_SUBSECTION_KEY.match(key))


def _config_action_read(tail: list[str]) -> bool:
    """Explicit read actions: --get*, --list, and the `get` / `list` subcommands."""
    actions: list[str] = []
    get_flags: list[str] = []
    positionals: list[str] = []
    i = 0
    while i < len(tail):
        tok = tail[i]
        if tok in ("--default", "--type"):
            if i + 1 >= len(tail):
                return False
            i += 2
            continue
        if tok.startswith(("--type=", "--default=")) or tok in GIT_CONFIG_READ_MODIFIERS:
            i += 1
            continue
        if tok in GIT_CONFIG_READ_ACTIONS:
            actions.append(tok)
        elif tok in ("--all", "--regexp"):
            get_flags.append(tok)
        elif tok.startswith("-"):
            return False
        else:
            positionals.append(tok)
        i += 1
    if len(actions) > 1:
        return False
    if actions:
        if get_flags:
            return False
        low, high = GIT_CONFIG_READ_ACTIONS[actions[0]]
        return low <= len(positionals) <= high
    if positionals and positionals[0] == "list":
        return len(positionals) == 1 and not get_flags
    if positionals and positionals[0] == "get":
        return 2 <= len(positionals) <= 3 and len(get_flags) <= 1
    return False


def _config_read_only(tail: list[str]) -> bool:
    """Read-only only with an explicit read action or the bare single-key read."""
    if any(t.split("=", 1)[0] in GIT_CONFIG_WRITE_FLAGS for t in tail):
        return False
    return _config_action_read(tail) or _config_key_read(tail)


def _clone_denial(rest: list[str]) -> str | None:
    if not any(not t.startswith("-") for t in rest[1:]):
        return "git clone needs a repository"
    for i, tok in enumerate(rest):
        if tok in _CLONE_DENY_FLAGS or tok.startswith(tuple(f + "=" for f in _CLONE_DENY_FLAGS)):
            return f"git clone {tok.split('=')[0]} is not allowed"
        key = None
        if tok in ("-c", "--config") and i + 1 < len(rest):
            key = rest[i + 1].split("=", 1)[0]
        elif tok.startswith("--config="):
            key = tok.split("=", 2)[1]
        if key is not None:
            return f"git clone --config {key} is not allowed"
    return None


def check_git(args: list[str], ctx: Context) -> Verdict:
    g, err = _parse_git_globals(args, ctx)
    if err:
        return Verdict(False, err)
    rest = g.rest
    if not rest:
        return Verdict(True, "help")
    sub = rest[0]
    if g.c_pairs:
        key = g.c_pairs[0].split("=", 1)[0]
        if not _read_only_with_c(rest):
            return Verdict(
                False, f"git -c {key} is not allowed with git {sub} (read-only subcommands only)"
            )
        for name, path in g.dirs:
            if not _under(path, ctx.workspace):
                return Verdict(
                    False, f"git -c {key} is not allowed with {name} outside the workspace"
                )
    if sub == "push":
        return Verdict(False, PUSH_DENIED)
    if sub in GIT_NEVER:
        return Verdict(False, f"git {sub}: {GIT_NEVER[sub]}")
    if sub == "config":
        if _config_read_only(rest[1:]):
            return Verdict(True, "read")
        return Verdict(False, "git config may only read (--get, --list)")
    for tok in rest[1:]:
        if tok.split("=", 1)[0] in GIT_EXEC_FLAGS:
            return Verdict(False, f"git {sub} {tok.split('=', 1)[0]} is not allowed")
    if sub == "clone":
        reason = _clone_denial(rest)
        if reason:
            return Verdict(False, reason)
    return Verdict(True, "local")


# --- entry point ---------------------------------------------------------------


def denial_message(tool: str, args: list[str], verdict: Verdict, mode: str) -> str:
    shown = " ".join([tool, *args])
    shown = events.redact(shown if len(shown) <= 200 else shown[:200] + "...")
    hint = (
        "writes are held; nothing was sent to GitHub."
        if mode == "held"
        else "this agent runs with limited GitHub permissions; record the intended action"
        " in your notes instead."
    )
    return (
        f"spare-change guard: denied `{shown}` (mode {mode}): {verdict.reason}.\n"
        f"spare-change guard: {hint}\n"
    )


def _deny(tool: str, args: list[str], verdict: Verdict, mode: str) -> int:
    sys.stderr.write(denial_message(tool, args, verdict, mode))
    events.emit(
        "guard.denied",
        {
            "tool": tool,
            "args": events.redact(" ".join(args))[: GIT_ARGS_LOG_MAX if tool == "git" else 300],
            "mode": mode,
            "repo": verdict.repo,
            "reason": verdict.reason,
            "held": mode == "held",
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


def check_only(tool: str, args: list[str], offline: bool = False) -> int:
    """Dry evaluation: print the verdict, run nothing, log nothing.

    offline skips the checks that call GitHub and lists them as skipped.
    """
    if tool not in REAL:
        print(f"spare-change guard: unknown tool {tool}", file=sys.stderr)
        return 2
    try:
        cfg = load_config()
    except ConfigError as exc:
        print(f"DENIED  config unavailable ({exc})".replace("\n", " "))
        return DENIED_EXIT
    try:
        verdict = evaluate(tool, args, Context(cfg=cfg, network=not offline))
    except Exception as exc:
        verdict = Verdict(False, f"guard error, failing closed: {type(exc).__name__}: {exc}")
    shown = events.redact(" ".join([tool, *args]))
    word = "ALLOWED" if verdict.allowed else "DENIED "
    where = f"repo={verdict.repo or '-'} mode={verdict.mode if verdict.repo else '-'}"
    extra = f" (skipped offline: {', '.join(verdict.skipped)})" if verdict.skipped else ""
    print(f"{word} {shown}  [{where}]  {verdict.reason}{extra}")
    return 0 if verdict.allowed else DENIED_EXIT


def run_guard(tool: str, args: list[str]) -> int:
    if tool not in REAL:
        print(f"spare-change guard: unknown tool {tool}", file=sys.stderr)
        return 2
    if tool == "gh" and not ghexec.is_broker():
        # gh policy is evaluated in the broker, which holds the token.
        from spare_change import client

        return client.main(args)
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
        shown_mode = verdict.mode if verdict.repo or verdict.mode == "held" else cfg.autonomy.mode
        return _deny(tool, args, verdict, shown_mode)
    real = REAL[tool]
    try:
        os.execv(real, [tool, *args])
    except OSError as exc:
        print(f"spare-change guard: cannot run {real}: {exc}", file=sys.stderr)
        return 127
    return 0  # not reached
