"""Deterministic work selection for the agent.

`task next` picks the next open issue to triage, across repos by priority,
and prints it as JSON. `task done` records completion. State lives in
~/.spare-change/tasks.json:

    {"current": {"repo", "number", "updated_at", "picked_at"} | null,
     "issues": {"owner/repo#N": {"status": "done" | "held" | "pending"
                                           | "rejected",
                                 "updated_at",
                                 "report", "done_at", "title", "commented",
                                 "comment_url", "comment_action", "labels",
                                 "suggested_labels", "comment_path",
                                 "closed_as", "updated_at_after",
                                 "history": [earlier records]}}}

An issue is skipped when it was triaged and its updatedAt is unchanged since
it was picked. In comment mode the agent's own comment, labels or close change
updatedAt, so `task done` reads it again afterwards (updated_at_after) and
that value counts as unchanged too.

Hold mode (env SPARE_CHANGE_HOLD_WRITES=1): the guard denies GitHub writes,
`task next` says may_comment=false and draft_comment=true, and `task done`
records status "held" with the comment draft and the suggested labels. The
owner posts the draft later with `spare-change task post` (see post.py).
A held issue is skipped like a done one. The owner reviews held drafts with
`spare-change review` (review.py); a rejected draft gives status "rejected",
which `task next` always skips until `task retriage` queues the issue again.

Re-triage (`task retriage`, the owner's command): a done, held or rejected issue gets
status "pending", so `task next` picks it again. The earlier record is kept
in the issue's "history" list, and its report and comment draft move to
triage/<slug>/history/. The posted comment, if any, stays on GitHub; the
next post (agent in comment mode, or `task post`) edits it in place.

Every comment draft is checked by comment_problems() at `task done` (and by
`task check-comment`): required sections, a testable checklist, a numbered
plan, and at most MAX_OPEN_QUESTIONS open questions (the section is optional),
each with a recommended answer. comment_warnings() flags a comment over
MAX_COMMENT_WORDS words.

One-issue mode (env SPARE_CHANGE_ONE_ISSUE=owner/repo#N): `task next` returns
only that issue, and nothing once it is done or held.

All GitHub access here is read only. gh calls go to the GitHub broker
(spare_change.ghexec.run); this process holds no GitHub token.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from spare_change import clock, events, ghexec, paths, templates
from spare_change.config import Config, RepoConfig, mode_at_least
from spare_change.guard import REAL, TRIAGE_MARKER, hold_writes

ISSUE_LIMIT = 1000

REPORT_SECTIONS = (
    "Problem",
    "Type",
    "Affected area",
    "Reproducibility",
    "Evidence consulted",
    "Suggested labels",
    "Acceptance criteria",
    "Proposed solution",
    "Alternatives rejected",
    "Plan",
    "Test plan",
    "Decisions made",
    "Size, risk and dependencies",
    "Ready for agent",
    "Open questions for the owner",
    "Not verified",
    "Suggested next step",
)

# Bold-labelled sections every grooming comment must have
# (templates/triage-comment.md), in order.
COMMENT_SECTIONS = (
    "Problem",
    "Acceptance criteria",
    "Plan",
    "Decisions",
    "Size / risk / deps / ready",
)
# Optional: omitted when there are none.
OPEN_QUESTIONS = "Open questions"
MAX_OPEN_QUESTIONS = 2
# Above this many words, `task done` and `task check-comment` warn.
MAX_COMMENT_WORDS = 300
# The issue lifecycle every grooming comment links to, instead of explaining it.
SPARE_CHANGE_REPO = "theraccoonbear/spare-change"
PROCESS_URL = f"https://github.com/{SPARE_CHANGE_REPO}/blob/main/docs/PROCESS.md"
_BOLD_LABEL = re.compile(r"^\*\*([^*]+?)\*\*:?")
_NUMBERED = re.compile(r"^\d+[.)]\s+\S")
_CHECKBOX = re.compile(r"^[-*]\s+\[[ xX]\]\s+\S")
_NONE = re.compile(r"^none\.?$", re.I)

CLOSED_AS = ("not-planned", "duplicate")
COMMENT_ACTIONS = ("created", "updated")
# Statuses that count as triaged: skipped by `task next` while unchanged.
TRIAGED = ("done", "held")
# Status set by `task retriage`: picked again by `task next`.
PENDING = "pending"
# Status set by `review reject`: skipped by `task next` until re-triaged.
REJECTED = "rejected"
ONE_ISSUE_ENV = "SPARE_CHANGE_ONE_ISSUE"
_ISSUE_REF = re.compile(r"^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)$")


class TaskError(Exception):
    pass


Runner = Callable[[list[str]], subprocess.CompletedProcess]


def default_runner(argv: list[str]) -> subprocess.CompletedProcess:
    return ghexec.run(argv, timeout=120)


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
    """Skipped by `task next`: triaged and unchanged since, or rejected."""
    if rec and rec.get("status") == REJECTED:
        return True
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
        msg = (
            f"could not list issues in any of the {len(repos)} repos (is the GitHub broker"
            f" running?). First error: {failures[0]}"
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


def comment_sections(text: str) -> dict[str, list[str]]:
    """Bold-labelled sections of a grooming comment: {label lower: lines}.

    A section starts at a line beginning `**Label**` or `**Label:**`; its
    lines are the rest of that line plus the following non-blank lines, up to
    the next such label or the closing <sub> line."""
    out: dict[str, list[str]] = {}
    lines: list[str] | None = None
    for raw in text.splitlines():
        line = raw.strip()
        m = _BOLD_LABEL.match(line)
        if m:
            lines = out.setdefault(m.group(1).strip().rstrip(":").lower(), [])
            rest = line[m.end() :].strip()
            if rest:
                lines.append(rest)
        elif line.startswith("<sub>"):
            lines = None
        elif lines is not None and line:
            lines.append(line)
    return out


def _numbered_items(lines: list[str]) -> list[str]:
    items: list[str] = []
    for x in lines:
        if _NUMBERED.match(x):
            items.append(x)
        elif items:
            items[-1] += " " + x
    return items


def comment_problems(text: str) -> list[str]:
    """Why a grooming comment draft is not acceptable; [] when it is.

    Checks the marker, every COMMENT_SECTIONS label, a checklist under
    Acceptance criteria, a numbered plan, numbered decisions (or None), and,
    when the optional Open questions section is there, at most
    MAX_OPEN_QUESTIONS numbered questions, each with a recommended answer."""
    problems: list[str] = []
    if TRIAGE_MARKER not in text:
        problems.append(f"the marker {TRIAGE_MARKER} is missing")
    sections = comment_sections(text)
    missing = [s for s in COMMENT_SECTIONS if s.lower() not in sections]
    if missing:
        problems.append(f"missing sections: {', '.join(missing)}")
    criteria = sections.get("acceptance criteria")
    if criteria is not None and not any(_CHECKBOX.match(x) for x in criteria):
        problems.append("Acceptance criteria needs a checklist of testable items (- [ ] ...)")
    plan = sections.get("plan")
    if plan is not None and not _numbered_items(plan):
        problems.append("Plan needs numbered steps")
    decisions = sections.get("decisions")
    if decisions is not None and not (
        _numbered_items(decisions) or (decisions and _NONE.match(decisions[0]))
    ):
        problems.append("Decisions needs numbered decisions, or None")
    questions = sections.get(OPEN_QUESTIONS.lower())
    if questions is not None:
        items = _numbered_items(questions)
        if not items:
            problems.append("Open questions must be numbered; omit the section when there are none")
        if len(items) > MAX_OPEN_QUESTIONS:
            problems.append(
                f"{len(items)} open questions; at most {MAX_OPEN_QUESTIONS} are allowed."
                " Settle the rest from the evidence and list them under Decisions"
            )
        for i, item in enumerate(items, 1):
            if "recommend" not in item.lower():
                problems.append(f"open question {i} has no recommended answer")
    return problems


def comment_words(text: str) -> int:
    """Visible words in a comment, without the hidden marker and the footer."""
    lines = [
        ln for ln in text.splitlines() if TRIAGE_MARKER not in ln and not ln.startswith("<sub>")
    ]
    return len(" ".join(lines).split())


def comment_warnings(text: str) -> list[str]:
    """Advice that does not block `task done`: a comment that is too long."""
    words = comment_words(text)
    if words > MAX_COMMENT_WORDS:
        return [
            f"the comment has {words} words; keep it under about {MAX_COMMENT_WORDS}"
            " (the detail belongs in the report)"
        ]
    return []


def check_comment(path: Path) -> tuple[list[str], list[str]]:
    """(problems, warnings) for the draft at PATH."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return [f"comment draft {path} cannot be read"], []
    return comment_problems(text), comment_warnings(text)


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
    if comment_url and not draft.is_file():
        raise TaskError(f"the posted comment's draft must be kept at {draft}")
    if draft.is_file():
        problems, warnings = check_comment(draft)
        for warning in warnings:
            if warn:
                warn(f"comment draft {draft}: {warning}")
        if problems:
            raise TaskError(f"comment draft {draft}: " + "; ".join(problems))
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
    earlier = data["issues"].get(key(repo.name, number)) or {}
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
    if earlier.get("history"):
        rec["history"] = earlier["history"]
    if earlier.get("comment_url") and not comment_url:
        # A re-triaged issue keeps the URL of the comment that a later post edits.
        rec["previous_comment_url"] = earlier["comment_url"]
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
        recs = [v for k, v in data["issues"].items() if k.startswith(prefix)]
        done = [v for v in recs if v.get("status") in TRIAGED]
        pending = sum(1 for v in recs if v.get("status") == PENDING)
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
                "pending": pending,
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


def render_template(task: dict, today: str | None = None) -> str:
    """The triage report skeleton for `task`, dated `today` (YYYY-MM-DD;
    None: the clock's UTC date)."""
    return templates.render(
        "triage-report.md",
        repo=task.get("repo", "OWNER/REPO"),
        number=task.get("number", "N"),
        title=task.get("title", "TITLE"),
        url=task.get("url", "URL"),
        updated_at=task.get("updated_at", ""),
        date=today or clock.day(clock.now()),
    )


def render_comment_template(today: str | None = None) -> str:
    """The grooming comment skeleton, dated `today` (None: the clock's date)."""
    date = today or clock.day(clock.now())
    return templates.render(
        "triage-comment.md", marker=TRIAGE_MARKER, date=date, process_url=PROCESS_URL
    )


def _archive(path: Path, stamp: str) -> str | None:
    """Move PATH into history/ next to it, as NAME-STAMP; return the new path."""
    if not path.is_file():
        return None
    stem, _, suffix = path.name.partition(".")
    dest = path.parent / "history" / f"{stem}-{stamp}.{suffix}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    path.replace(dest)
    return str(dest)


def retriage(cfg: Config, repo_name: str, numbers: list[int] | None = None) -> dict:
    """Owner command: queue triaged issues of REPO for triage again.

    Every done, held or rejected issue (or only NUMBERS) gets status "pending"; the
    earlier record is appended to its "history" and its report and comment
    draft move to history/. Returns {"queued": [N...], "skipped": {N: why}}.
    No GitHub access; the posted comment stays and the next post edits it.
    """
    repo = cfg.repo(repo_name)
    if repo is None:
        raise TaskError(f"repo {repo_name} is not in the config")
    store, data = Store.load()
    prefix = f"{repo.name.lower()}#"
    known = {int(k.split("#", 1)[1]): k for k in data["issues"] if k.lower().startswith(prefix)}
    wanted = sorted(set(numbers)) if numbers else sorted(known)
    now = events.now_iso()
    stamp = now.replace(":", "").replace("-", "")
    current = data.get("current") or {}
    queued: list[int] = []
    skipped: dict[int, str] = {}
    for n in wanted:
        k = known.get(n)
        rec = data["issues"].get(k) if k else None
        if rec is None:
            skipped[n] = "never triaged"
            continue
        if (
            current.get("repo", "").lower() == repo.name.lower()
            and int(current.get("number", -1)) == n
        ):
            skipped[n] = "it is the current task"
            continue
        if rec.get("status") not in (*TRIAGED, REJECTED):
            skipped[n] = f"status is {rec.get('status')}"
            continue
        snapshot = {x: v for x, v in rec.items() if x != "history"}
        snapshot["report_archived"] = _archive(report_path(repo, n), stamp)
        snapshot["comment_path_archived"] = _archive(comment_path(repo, n), stamp)
        data["issues"][k] = {
            "status": PENDING,
            "title": rec.get("title", ""),
            "comment_url": rec.get("comment_url"),
            "retriage_requested_at": now,
            "history": [*(rec.get("history") or []), snapshot],
        }
        queued.append(n)
    store.save(data)
    if queued:
        events.emit("task.retriage", {"repo": repo.name, "numbers": queued}, source="owner")
    return {"repo": repo.name, "queued": queued, "skipped": skipped}
