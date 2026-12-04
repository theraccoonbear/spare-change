"""Deterministic work selection for the agent.

`task next` picks the next open issue to triage, across repos by priority,
and prints it as JSON. `task done` records completion. State lives in
~/.spare-change/tasks.json:

    {"current": {"repo", "number", "updated_at", "picked_at"} | null,
     "issues": {"owner/repo#N": {"status": "done", "updated_at", "report",
                                 "done_at", "title"}}}

An issue is skipped when it was triaged and its updatedAt is unchanged since
it was picked. The agent makes no GitHub writes in triage mode, so its own
work never changes updatedAt.

All GitHub access here is read only and uses the real gh binary.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from spare_change import events, paths
from spare_change.config import Config, RepoConfig
from spare_change.guard import REAL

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


class TaskError(Exception):
    pass


Runner = Callable[[list[str]], subprocess.CompletedProcess]


def default_runner(argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        argv, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120, check=False
    )


def key(repo: str, number: int) -> str:
    return f"{repo}#{number}"


def report_path(repo: RepoConfig | str, number: int) -> Path:
    slug = repo.slug if isinstance(repo, RepoConfig) else repo.replace("/", "__")
    return paths.triage_dir() / slug / f"{number}.md"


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


def _payload(cfg: Config, repo: RepoConfig, issue: dict, resumed: bool) -> dict:
    return {
        "repo": repo.name,
        "number": int(issue["number"]),
        "title": issue.get("title", ""),
        "url": issue.get("url", ""),
        "updated_at": issue.get("updatedAt", ""),
        "mode": cfg.effective_mode(repo),
        "label": repo.label,
        "priority": repo.priority,
        "notes": repo.notes,
        "test_command": repo.test_command,
        "report_path": str(report_path(repo, int(issue["number"]))),
        "clone_dir": str(paths.workspace_dir() / "repos" / repo.slug),
        "resumed": resumed,
    }


def next_task(cfg: Config, runner: Runner | None = None, warn=None) -> dict | None:
    """Return the next issue to triage, or None when all are done.

    A picked but unfinished issue is returned again (resume). Repos whose
    issue list fails are skipped with a warning; if every repo fails, raises.
    """
    runner = runner or default_runner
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
                return _payload(cfg, repo, match[0], resumed=True)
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
        return _payload(cfg, repo, issue, resumed=True)

    for repo in repos:
        for issue in listings.get(repo.name, []):
            rec = data["issues"].get(key(repo.name, int(issue["number"])))
            if (
                rec
                and rec.get("status") == "done"
                and rec.get("updated_at") == issue.get("updatedAt")
            ):
                continue
            data["current"] = {
                "repo": repo.name,
                "number": int(issue["number"]),
                "title": issue.get("title", ""),
                "url": issue.get("url", ""),
                "updated_at": issue.get("updatedAt", ""),
                "picked_at": events.now_iso(),
            }
            store.save(data)
            payload = _payload(cfg, repo, issue, resumed=False)
            events.emit(
                "task.picked",
                {"repo": repo.name, "number": payload["number"], "title": payload["title"]},
                source="cli",
            )
            return payload
    return None


def missing_sections(text: str) -> list[str]:
    headings = {line[3:].strip().lower() for line in text.splitlines() if line.startswith("## ")}
    return [s for s in REPORT_SECTIONS if s.lower() not in headings]


def mark_done(cfg: Config, repo_name: str, number: int, report: str) -> dict:
    repo = cfg.repo(repo_name)
    if repo is None:
        raise TaskError(f"repo {repo_name} is not in the config")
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
        "status": "done",
        "updated_at": current.get("updated_at", ""),
        "title": current.get("title", ""),
        "report": str(path),
        "done_at": events.now_iso(),
    }
    data["issues"][key(repo.name, number)] = rec
    data["current"] = None
    store.save(data)
    events.emit(
        "task.done", {"repo": repo.name, "number": number, "report": str(path)}, source="cli"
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
        out.append(
            {
                "repo": repo.name,
                "mode": cfg.effective_mode(repo),
                "priority": repo.priority,
                "triaged": len(done),
                "last_done": last or None,
            }
        )
    return out


def list_reports() -> list[Path]:
    root = paths.triage_dir()
    if not root.is_dir():
        return []
    return sorted(
        root.glob("*/*.md"), key=lambda p: (p.parent.name, int(p.stem) if p.stem.isdigit() else 0)
    )


def render_template(task: dict) -> str:
    return REPORT_TEMPLATE.format(
        repo=task.get("repo", "OWNER/REPO"),
        number=task.get("number", "N"),
        title=task.get("title", "TITLE"),
        url=task.get("url", "URL"),
        updated_at=task.get("updated_at", ""),
        date=datetime.now(UTC).strftime("%Y-%m-%d"),
    )
