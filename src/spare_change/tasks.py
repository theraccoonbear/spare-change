"""Deterministic work selection for the agent.

`task next` picks the next open issue to triage, across repos by priority,
and prints it as JSON. `task done` records completion. State lives in
~/.spare-change/tasks.json:

    {"current": {"repo", "number", "updated_at", "picked_at"} | null,
     "issues": {"owner/repo#N": {"status": "done" | "held", "updated_at",
                                 "report", "done_at", "title", "commented",
                                 "comment_url", "comment_action", "labels",
                                 "suggested_labels", "comment_path",
                                 "closed_as", "updated_at_after"}}}

An issue is skipped when it was triaged and its updatedAt is unchanged since
it was picked. In comment mode the agent's own comment, labels or close change
updatedAt, so `task done` reads it again afterwards (updated_at_after) and
that value counts as unchanged too.

Hold mode (env SPARE_CHANGE_HOLD_WRITES=1): the guard denies GitHub writes,
`task next` says may_comment=false and draft_comment=true, and `task done`
records status "held" with the comment draft and the suggested labels. The
owner posts the draft later with `spare-change task post` (see post.py).
A held issue is skipped like a done one.

One-issue mode (env SPARE_CHANGE_ONE_ISSUE=owner/repo#N): `task next` returns
only that issue, and nothing once it is done or held.

All GitHub access here is read only and uses the real gh binary.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from spare_change import events, paths
from spare_change.config import Config, RepoConfig, mode_at_least
from spare_change.guard import REAL, TRIAGE_MARKER, hold_writes

ISSUE_LIMIT = 1000

REPORT_SECTIONS = (
    "Summary",
    "Type",
    "Affected area",
    "Reproducibility",
    "Suggested labels",
    "Size",
    "Risk",
    "agent-ok candidate",
    "Open questions for the owner",
    "Suggested next step",
)

REPORT_TEMPLATE = """\
# {repo}#{number}: {title}

- URL: {url}
- Triaged: {date}
- Issue updatedAt: {updated_at}

## Summary

One or two paragraphs: what the issue asks for, in your own words.

## Type

One of: bug, feature, chore, question.

## Affected area

Files, modules or features involved, with paths.

## Reproducibility

Reproducible, not reproducible, or not applicable, and why. Exact steps (or the
command and expected versus actual output) to reproduce.

## Suggested labels

Labels from the repo's existing label scheme (see `gh label list`). Do not
invent labels when the repo has a scheme; say so if a new one seems needed.

## Size

S, M or L, with one line of justification.

## Risk

Low, medium or high: what could break, and who would notice.

## agent-ok candidate

Yes or no, and why. A good candidate is well specified, testable, small to
medium, and low risk.

## Open questions for the owner

Numbered questions, or "None".

## Suggested next step

One concrete next action.
"""


COMMENT_TEMPLATE = """\
{marker}
**Automated triage** by the repo owner's Spare Change agent. The owner reviews
it; it may be wrong.

- **Type:** bug, feature, chore or question
- **Area:** files or features involved
- **Reproducibility:** one line
- **Size / risk:** S, M or L / low, medium or high
- **Suggested labels:** labels from this repo's scheme

**Summary:** one or two sentences in your own words.

**Questions:** numbered, only if something is unclear. Omit this line otherwise.

<sub>Triaged {date}. Re-triage updates this comment.</sub>
"""

CLOSED_AS = ("not-planned", "duplicate")
COMMENT_ACTIONS = ("created", "updated")
# Statuses that count as triaged: skipped by `task next` while unchanged.
TRIAGED = ("done", "held")
ONE_ISSUE_ENV = "SPARE_CHANGE_ONE_ISSUE"
_ISSUE_REF = re.compile(r"^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)$")


class TaskError(Exception):
    pass


Runner = Callable[[list[str]], subprocess.CompletedProcess]


def default_runner(argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        argv, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120, check=False
    )


def key(repo: str, number: int) -> str:
    return f"{repo}#{number}"


def parse_issue_ref(value: str) -> tuple[str, int]:
    """OWNER/REPO#N -> (OWNER/REPO, N)."""
    m = _ISSUE_REF.match(value.strip())
    if not m:
        raise TaskError(f"'{value}' is not an issue reference like OWNER/REPO#N")
    return m.group(1), int(m.group(2))


def one_issue(env: dict[str, str] | None = None) -> tuple[str, int] | None:
    value = (os.environ if env is None else env).get(ONE_ISSUE_ENV, "").strip()
    return parse_issue_ref(value) if value else None


def draft_comment(cfg: Config, repo: RepoConfig) -> bool:
    """Whether the agent writes a comment draft: in every mode that may comment,
    held or not."""
    return mode_at_least(cfg.effective_mode(repo), "comment")


def report_path(repo: RepoConfig | str, number: int) -> Path:
    slug = repo.slug if isinstance(repo, RepoConfig) else repo.replace("/", "__")
    return paths.triage_dir() / slug / f"{number}.md"


def comment_path(repo: RepoConfig | str, number: int) -> Path:
    """Draft of the GitHub triage comment, next to the report."""
    return report_path(repo, number).with_suffix(".comment.md")


@dataclass
class Store:
    path: Path

    @classmethod
    def load(cls) -> tuple[Store, dict]:
        store = cls(paths.state_dir() / "tasks.json")
        data = paths.read_json(store.path, {})
        data.setdefault("current", None)
        data.setdefault("issues", {})
        return store, data

    def save(self, data: dict) -> None:
        paths.write_json(self.path, data)


def list_open_issues(repo: str, runner: Runner) -> list[dict]:
    argv = [REAL["gh"], "issue", "list", "-R", repo, "--state", "open", "--limit", str(ISSUE_LIMIT)]
    argv += ["--json", "number,title,url,updatedAt"]
    proc = runner(argv)
    if proc.returncode != 0:
        err = events.redact((proc.stderr or proc.stdout or "").strip().replace("\n", " ")[:300])
        raise TaskError(f"gh issue list failed for {repo}: {err}")
    try:
        issues = json.loads(proc.stdout or "[]")
    except ValueError:
        raise TaskError(f"gh issue list returned bad JSON for {repo}") from None
    return sorted(issues, key=lambda i: int(i["number"]))


def _payload(
    cfg: Config, repo: RepoConfig, issue: dict, resumed: bool, env: dict[str, str] | None = None
) -> dict:
    hold = hold_writes(env)
    return {
        "repo": repo.name,
        "number": int(issue["number"]),
        "title": issue.get("title", ""),
        "url": issue.get("url", ""),
        "updated_at": issue.get("updatedAt", ""),
        "mode": cfg.effective_mode(repo),
        "may_comment": draft_comment(cfg, repo) and not hold,
        "draft_comment": draft_comment(cfg, repo),
        "hold_writes": hold,
        "one_issue": one_issue(env) is not None,
        "comment_marker": TRIAGE_MARKER,
        "label": repo.label,
        "priority": repo.priority,
        "notes": repo.notes,
        "test_command": repo.test_command,
        "report_path": str(report_path(repo, int(issue["number"]))),
        "comment_path": str(comment_path(repo, int(issue["number"]))),
        "clone_dir": str(paths.workspace_dir() / "repos" / repo.slug),
        "resumed": resumed,
    }


def _is_triaged(rec: dict | None, issue: dict) -> bool:
    return bool(
        rec
        and rec.get("status") in TRIAGED
        and issue.get("updatedAt") in (rec.get("updated_at"), rec.get("updated_at_after"))
    )


def _pick(store: Store, data: dict, cfg, repo: RepoConfig, issue: dict, env, extra=None) -> dict:
    data["current"] = {
        "repo": repo.name,
        "number": int(issue["number"]),
        "title": issue.get("title", ""),
        "url": issue.get("url", ""),
        "updated_at": issue.get("updatedAt", ""),
        "picked_at": events.now_iso(),
    }
    store.save(data)
    payload = _payload(cfg, repo, issue, resumed=False, env=env)
    events.emit(
        "task.picked",
        {
            "repo": repo.name,
            "number": payload["number"],
            "title": payload["title"],
            **(extra or {}),
        },
        source="cli",
    )
    return payload


def _next_one_issue(cfg: Config, ref: tuple[str, int], runner: Runner, env, warn) -> dict | None:
    """One-issue mode: the named issue until it is done or held, then None."""
    store, data = Store.load()
    repo = cfg.repo(ref[0])
    if repo is None:
        raise TaskError(f"{ONE_ISSUE_ENV}: repo {ref[0]} is not in the config")
    number = ref[1]
    current = data.get("current") or {}
    is_current = (
        current.get("repo", "").lower() == repo.name.lower()
        and int(current.get("number", -1)) == number
    )
    issues = list_open_issues(repo.name, runner)
    match = [i for i in issues if int(i["number"]) == number]
    if not match:
        if is_current:
            data["current"] = None
            store.save(data)
        if warn:
            warn(f"{repo.name}#{number} is not an open issue")
        return None
    if is_current:
        return _payload(cfg, repo, match[0], resumed=True, env=env)
    if _is_triaged(data["issues"].get(key(repo.name, number)), match[0]):
        return None
    if current and warn:
        warn(
            f"replacing the current task {current.get('repo')}#{current.get('number')}"
            f" with {repo.name}#{number} (one-issue mode)"
        )
    return _pick(store, data, cfg, repo, match[0], env, {"one_issue": True})


def next_task(
    cfg: Config, runner: Runner | None = None, warn=None, env: dict[str, str] | None = None
) -> dict | None:
    """Return the next issue to triage, or None when all are done.

    A picked but unfinished issue is returned again (resume). Repos whose
    issue list fails are skipped with a warning; if every repo fails, raises.
    In one-issue mode only the named issue is considered.
    """
    runner = runner or default_runner
    ref = one_issue(env)
    if ref is not None:
        return _next_one_issue(cfg, ref, runner, env, warn)
    store, data = Store.load()
    repos = cfg.repos_by_priority()
    if not repos:
        return None
    failures: list[str] = []
    listings: dict[str, list[dict]] = {}
    for repo in repos:
        try:
            listings[repo.name] = list_open_issues(repo.name, runner)
        except TaskError as exc:
            failures.append(str(exc))
    if len(failures) == len(repos):
        token = "set" if os.environ.get("GH_TOKEN") else "unset"
        msg = (
            f"could not list issues in any of the {len(repos)} repos (GH_TOKEN is {token})."
            f" First error: {failures[0]}"
        )
        events.emit("error", {"where": "task.next", "message": msg}, source="cli")
        raise TaskError(msg)
    for failure in failures:
        if warn:
            warn(failure)
        events.emit("error", {"where": "task.next", "message": failure}, source="cli")

    current = data.get("current")
    if current:
        repo = cfg.repo(current["repo"])
        issues = listings.get(current["repo"])
        if repo is not None and issues is not None:
            match = [i for i in issues if int(i["number"]) == int(current["number"])]
            if match:
                return _payload(cfg, repo, match[0], resumed=True, env=env)
        if repo is None or issues is not None:
            # Repo removed from config, or the issue is no longer open.
            data["current"] = None
            store.save(data)

    if data.get("current"):
        # The current task's repo could not be listed; do not move on.
        repo = cfg.repo(data["current"]["repo"])
        issue = {
            "number": data["current"]["number"],
            "title": data["current"].get("title", ""),
            "url": data["current"].get("url", ""),
            "updatedAt": data["current"].get("updated_at", ""),
        }
        return _payload(cfg, repo, issue, resumed=True, env=env)

    for repo in repos:
        for issue in listings.get(repo.name, []):
            if _is_triaged(data["issues"].get(key(repo.name, int(issue["number"]))), issue):
                continue
            return _pick(store, data, cfg, repo, issue, env)
    return None


def missing_sections(text: str) -> list[str]:
    headings = {line[3:].strip().lower() for line in text.splitlines() if line.startswith("## ")}
    return [s for s in REPORT_SECTIONS if s.lower() not in headings]


def issue_updated_at(repo: str, number: int, runner: Runner) -> str | None:
    argv = [REAL["gh"], "issue", "view", str(number), "-R", repo, "--json", "updatedAt"]
    proc = runner(argv)
    if proc.returncode != 0:
        return None
    try:
        return json.loads(proc.stdout or "{}").get("updatedAt")
    except (ValueError, AttributeError):
        return None


def _check_github_writes(
    cfg: Config,
    repo: RepoConfig,
    number: int,
    comment_url: str | None,
    comment_action: str | None,
    labels: list[str],
    closed_as: str | None,
) -> None:
    wrote = comment_url or labels or closed_as
    mode = cfg.effective_mode(repo)
    if wrote and not mode_at_least(mode, "comment"):
        raise TaskError(
            f"effective mode for {repo.name} is {mode}; nothing should have been posted"
        )
    if comment_url:
        pattern = rf"^https://github\.com/{re.escape(repo.name)}/issues/{number}#issuecomment-\d+$"
        if not re.match(pattern, comment_url, re.I):
            raise TaskError(
                f"comment URL must look like https://github.com/{repo.name}/issues/{number}"
                "#issuecomment-ID"
            )
    if comment_action and not comment_url:
        raise TaskError("--comment-action needs --comment-url")
    if comment_action and comment_action not in COMMENT_ACTIONS:
        raise TaskError(f"--comment-action must be one of {', '.join(COMMENT_ACTIONS)}")
    if closed_as and closed_as not in CLOSED_AS:
        raise TaskError(f"--closed-as must be one of {', '.join(CLOSED_AS)}")
    if closed_as and not comment_url:
        raise TaskError("an issue closed by the agent needs its triage comment (--comment-url)")


def mark_done(
    cfg: Config,
    repo_name: str,
    number: int,
    report: str,
    comment_url: str | None = None,
    comment_action: str | None = None,
    labels: list[str] | None = None,
    closed_as: str | None = None,
    runner: Runner | None = None,
    warn=None,
    suggested_labels: list[str] | None = None,
    env: dict[str, str] | None = None,
) -> dict:
    repo = cfg.repo(repo_name)
    if repo is None:
        raise TaskError(f"repo {repo_name} is not in the config")
    labels = [lbl.strip() for lbl in labels or [] if lbl.strip()]
    suggested = [lbl.strip() for lbl in suggested_labels or [] if lbl.strip()]
    held = hold_writes(env)
    if held and (comment_url or comment_action or labels or closed_as):
        raise TaskError(
            "writes are held for owner review, so nothing was posted:"
            " --comment-url, --comment-action, --labels and --closed-as do not apply."
            " Record the suggested labels with --suggested-labels"
        )
    _check_github_writes(cfg, repo, number, comment_url, comment_action, labels, closed_as)
    draft = comment_path(repo, number)
    has_draft = draft.is_file() and TRIAGE_MARKER in draft.read_text(
        encoding="utf-8", errors="replace"
    )
    if held and draft_comment(cfg, repo) and not has_draft:
        raise TaskError(
            f"held task needs its comment draft at {draft}, starting with the marker"
            f" {TRIAGE_MARKER}"
        )
    path = Path(report).expanduser()
    if not path.is_file() or path.stat().st_size == 0:
        raise TaskError(f"report {path} does not exist or is empty")
    missing = missing_sections(path.read_text(encoding="utf-8", errors="replace"))
    if missing:
        raise TaskError(f"report {path} is missing sections: {', '.join(missing)}")
    store, data = Store.load()
    current = data.get("current") or {}
    if (
        current.get("repo", "").lower() != repo.name.lower()
        or int(current.get("number", -1)) != number
    ):
        raise TaskError(
            f"{repo.name}#{number} is not the current task"
            + (f" (current: {current['repo']}#{current['number']})" if current else " (none)")
        )
    rec = {
        "status": "held" if held else "done",
        "updated_at": current.get("updated_at", ""),
        "title": current.get("title", ""),
        "report": str(path),
        "done_at": events.now_iso(),
        "commented": bool(comment_url),
        "comment_url": comment_url,
        "comment_action": (comment_action or "created") if comment_url else None,
        "labels": labels,
        "suggested_labels": suggested,
        "comment_path": str(draft) if draft.is_file() else None,
        "closed_as": closed_as,
        "updated_at_after": None,
    }
    if comment_url or labels or closed_as:
        # Our own writes changed updatedAt; remember the new value so the
        # issue is not picked again for them.
        after = issue_updated_at(repo.name, number, runner or default_runner)
        rec["updated_at_after"] = after
        if after is None:
            msg = f"could not re-read updatedAt for {repo.name}#{number}; it may be re-triaged"
            if warn:
                warn(msg)
            events.emit("error", {"where": "task.done", "message": msg}, source="cli")
    data["issues"][key(repo.name, number)] = rec
    data["current"] = None
    store.save(data)
    events.emit(
        "task.done",
        {
            "repo": repo.name,
            "number": number,
            "report": str(path),
            "status": rec["status"],
            "commented": rec["commented"],
            "comment_url": comment_url,
        },
        source="cli",
    )
    if comment_url:
        events.emit(
            "issue.commented",
            {
                "repo": repo.name,
                "number": number,
                "url": comment_url,
                "action": rec["comment_action"],
            },
            source="cli",
        )
    if labels:
        events.emit(
            "issue.labeled", {"repo": repo.name, "number": number, "labels": labels}, source="cli"
        )
    if closed_as:
        events.emit(
            "issue.closed", {"repo": repo.name, "number": number, "as": closed_as}, source="cli"
        )
    return rec


def progress(cfg: Config) -> list[dict]:
    """Per-repo triage progress from local state (no GitHub calls)."""
    _, data = Store.load()
    out = []
    for repo in cfg.repos_by_priority():
        prefix = f"{repo.name}#"
        done = [v for k, v in data["issues"].items() if k.startswith(prefix)]
        last = max((v.get("done_at", "") for v in done), default="")
        commented = sum(1 for v in done if v.get("commented"))
        held = sum(1 for v in done if v.get("status") == "held")
        out.append(
            {
                "repo": repo.name,
                "mode": cfg.effective_mode(repo),
                "priority": repo.priority,
                "triaged": len(done),
                "commented": commented,
                "held": held,
                "last_done": last or None,
            }
        )
    return out


def list_reports() -> list[Path]:
    root = paths.triage_dir()
    if not root.is_dir():
        return []
    reports = [p for p in root.glob("*/*.md") if not p.name.endswith(".comment.md")]
    return sorted(reports, key=lambda p: (p.parent.name, int(p.stem) if p.stem.isdigit() else 0))


def render_template(task: dict) -> str:
    return REPORT_TEMPLATE.format(
        repo=task.get("repo", "OWNER/REPO"),
        number=task.get("number", "N"),
        title=task.get("title", "TITLE"),
        url=task.get("url", "URL"),
        updated_at=task.get("updated_at", ""),
        date=datetime.now(UTC).strftime("%Y-%m-%d"),
    )


def render_comment_template() -> str:
    return COMMENT_TEMPLATE.format(
        marker=TRIAGE_MARKER, date=datetime.now(UTC).strftime("%Y-%m-%d")
    )
