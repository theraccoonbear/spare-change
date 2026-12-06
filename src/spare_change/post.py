"""`spare-change task post`: the owner posts a held triage comment.

A run in hold mode (SPARE_CHANGE_HOLD_WRITES=1) leaves the comment draft in
comment_path and the suggested labels in tasks.json with status "held". This
command is the owner's action: it refuses to run in hold mode, and every gh
call goes through the guard's normal comment-mode rules. It:

1. makes sure the comment carries the bot tag (BOT_TAG) as its first visible
   line: drafts rendered with an old header get the new one in its place,
   drafts with neither get it prepended (the draft file is not changed; the
   tagged copy is posted from a private temp file);
2. updates the earlier triage comment (marker, written by the token user) or
   posts a new one;
3. adds the suggested labels that exist in the repo and are not yet on the
   issue (never the opt-in label), plus autonomy.attribution_label. Labels
   already on the issue are recorded as labels_already_present, not as added.
   The attribution label is the one label the system ever creates: when the
   repo lacks it, this path creates exactly that label once, with a fixed
   color and description. Suggested labels are never created;
4. records the comment URL and labels, sets the status to "done", and emits
   task.posted, issue.commented and issue.labeled (added labels only).

It runs only in the broker container (the owner path), where gh runs
directly with the token.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from spare_change import events, guard, tasks
from spare_change.config import Config, mode_at_least
from spare_change.guard import REAL, TRIAGE_MARKER_PREFIX, Context

LABEL_LIMIT = 500

# First visible line of every posted grooming comment (templates/triage-comment.md).
BOT_TAG = (
    "\N{ROBOT FACE} **Automated grooming** by the repo owner's Spare Change agent."
    " The owner reviews it; it may be wrong."
)
# Headers earlier drafts were rendered with: the "triage" tag with the robot
# face, and before it the same text without it (two lines in the file).
OLD_BOT_TAGS = (
    "\N{ROBOT FACE} **Automated triage** by the repo owner's Spare Change agent."
    " The owner reviews it; it may be wrong.",
    "**Automated triage** by the repo owner's Spare Change agent."
    " The owner reviews it; it may be wrong.",
)
# The attribution label, when `task post` has to create it.
ATTRIBUTION_COLOR = "ededed"
ATTRIBUTION_DESCRIPTION = "Triaged by the Spare Change agent"

_HIDDEN_LINE = re.compile(r"<!--.*?-->")


class PostError(Exception):
    pass


def _gh(ctx: Context, args: list[str]) -> subprocess.CompletedProcess:
    """Run gh through the guard; raise PostError on a denial or a failure."""
    verdict = guard.evaluate("gh", args, ctx)
    if not verdict.allowed:
        guard._deny("gh", args, verdict, verdict.mode)
        raise PostError(f"guard denied gh {' '.join(args[:2])}: {verdict.reason}")
    proc = ctx.runner([REAL["gh"], *args])
    if proc.returncode != 0:
        err = events.redact((proc.stderr or proc.stdout or "").strip().replace("\n", " ")[:300])
        raise PostError(f"gh {' '.join(args[:2])} failed: {err}")
    return proc


def _words(lines: list[str]) -> str:
    return " ".join(" ".join(lines).split())


def ensure_bot_tag(body: str) -> tuple[str, str]:
    """(body, what was done): BOT_TAG as the first visible line.

    Visible means after any leading blank lines and one-line HTML comments
    (the hidden marker). "kept": it is there already; "replaced": an old
    header (however its lines were wrapped) was swapped for it; "added": it
    was put in front of the first visible line.
    """
    lines = body.splitlines(keepends=True)
    i = 0
    while i < len(lines) and (not lines[i].strip() or _HIDDEN_LINE.fullmatch(lines[i].strip())):
        i += 1
    para: list[str] = []
    for j in range(i, min(i + 3, len(lines))):
        if not lines[j].strip():
            break
        para.append(lines[j].strip())
        text = _words(para)
        if text == BOT_TAG:
            return body, "kept"
        if text in OLD_BOT_TAGS:
            return "".join([*lines[:i], BOT_TAG + "\n", *lines[j + 1 :]]), "replaced"
    head = "".join(lines[:i])
    if head and not head.endswith("\n"):
        head += "\n"
    rest = "".join(lines[i:])
    return head + BOT_TAG + "\n" + ("\n" + rest if rest else ""), "added"


def _create_attribution_label(ctx: Context, cfg: Config, repo: str) -> None:
    """Create autonomy.attribution_label in REPO: the only label the system
    ever creates. The guard denies `gh label create` to every caller, so this
    owner-path call runs gh directly, through the same runner (the broker's
    token) as every other `task post` call, with a fixed argv."""
    name = cfg.autonomy.attribution_label
    args = ["label", "create", name, "-R", repo, "--color", ATTRIBUTION_COLOR]
    args += ["--description", ATTRIBUTION_DESCRIPTION]
    proc = ctx.runner([REAL["gh"], *args])
    if proc.returncode != 0:
        err = events.redact((proc.stderr or proc.stdout or "").strip().replace("\n", " ")[:300])
        raise PostError(f"gh label create {name} failed: {err}")
    events.emit("label.created", {"repo": repo, "label": name}, source="owner")


def _earlier_comment(ctx: Context, repo: str, number: int, login: str) -> dict | None:
    jq = (
        f'.[] | select(.body | contains("{TRIAGE_MARKER_PREFIX}"))'
        " | {id, html_url, login: .user.login}"
    )
    proc = _gh(ctx, ["api", f"repos/{repo}/issues/{number}/comments", "--paginate", "--jq", jq])
    for line in (proc.stdout or "").splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and item.get("login") == login:
            return item
    return None


def _comment_url(text: str, repo: str, number: int) -> str | None:
    pattern = rf"https://github\.com/{re.escape(repo)}/issues/{number}#issuecomment-\d+"
    found = re.findall(pattern, text or "", re.I)
    return found[-1] if found else None


def _existing_labels(ctx: Context, repo: str) -> dict[str, str]:
    proc = _gh(ctx, ["label", "list", "-R", repo, "--limit", str(LABEL_LIMIT), "--json", "name"])
    try:
        names = [x["name"] for x in json.loads(proc.stdout or "[]")]
    except (ValueError, KeyError, TypeError):
        raise PostError(f"gh label list returned bad JSON for {repo}") from None
    return {n.lower(): n for n in names}


def _issue_labels(ctx: Context, repo: str, number: int) -> set[str]:
    proc = _gh(ctx, ["issue", "view", str(number), "-R", repo, "--json", "labels"])
    try:
        data = json.loads(proc.stdout or "{}")
        return {x["name"].lower() for x in data.get("labels") or []}
    except (ValueError, KeyError, TypeError, AttributeError):
        raise PostError(f"gh issue view returned bad label JSON for {repo}#{number}") from None


def _save(repo: str, number: int, updates: dict) -> dict:
    store, data = tasks.Store.load()
    rec = data["issues"].setdefault(tasks.key(repo, number), {})
    rec.update(updates)
    store.save(data)
    return rec


def post(
    cfg: Config,
    repo_name: str,
    number: int,
    runner: tasks.Runner | None = None,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> dict:
    """Post one held draft. Returns a summary; raises PostError."""
    env = dict(os.environ) if env is None else env
    if guard.hold_writes(env):
        raise PostError(
            f"task post is the owner's action; it does not run with {guard.HOLD_ENV} set"
        )
    repo = cfg.repo(repo_name)
    if repo is None:
        raise PostError(f"repo {repo_name} is not in the config")
    mode = cfg.effective_mode(repo)
    if not mode_at_least(mode, "comment"):
        raise PostError(f"effective mode for {repo.name} is {mode}; posting needs comment")
    _, data = tasks.Store.load()
    rec = data["issues"].get(tasks.key(repo.name, number))
    if not rec or rec.get("status") != "held":
        status = rec.get("status") if rec else "none"
        raise PostError(f"{repo.name}#{number} has no held draft (status: {status})")
    draft = Path(rec.get("comment_path") or tasks.comment_path(repo, number))
    try:
        body = draft.read_text(encoding="utf-8", errors="replace")
    except OSError:
        raise PostError(f"comment draft {draft} is missing") from None
    if TRIAGE_MARKER_PREFIX not in body:
        raise PostError(f"comment draft {draft} lacks the triage marker")

    runner = runner or tasks.default_runner
    ctx = Context(cfg=cfg, cwd=cwd or Path.cwd(), runner=runner, env=env)
    login = _gh(ctx, ["api", "user", "--jq", ".login"]).stdout.strip()
    if not login:
        raise PostError("cannot read the token user's login")
    earlier = _earlier_comment(ctx, repo.name, number, login)
    tagged, bot_tag = ensure_bot_tag(body)
    with tempfile.TemporaryDirectory(prefix="spare-change-post-") as tmp:
        source = draft
        if tagged != body:
            source = Path(tmp) / draft.name
            source.write_text(tagged, encoding="utf-8")
        if earlier:
            args = ["api", "-X", "PATCH", f"repos/{repo.name}/issues/comments/{earlier['id']}"]
            proc = _gh(ctx, [*args, "-F", f"body=@{source}", "--jq", ".html_url"])
            action = "updated"
        else:
            args = ["issue", "comment", str(number), "-R", repo.name, "--body-file", str(source)]
            proc = _gh(ctx, args)
            action = "created"
    url = _comment_url(proc.stdout, repo.name, number)
    if url is None:
        # The comment exists; record that, even without its URL.
        _save(repo.name, number, {"commented": True, "comment_action": action})
        raise PostError(
            f"comment {action}, but gh printed no comment URL: {(proc.stdout or '').strip()[:200]}"
        )
    _save(
        repo.name,
        number,
        {"commented": True, "comment_url": url, "comment_action": action},
    )
    events.emit(
        "issue.commented",
        {"repo": repo.name, "number": number, "url": url, "action": action},
        source="owner",
    )

    suggested = [s for s in rec.get("suggested_labels") or [] if s.strip()]
    attribution = cfg.autonomy.attribution_label
    applied: list[str] = []
    present: list[str] = []
    skipped: list[str] = []
    label_created = False
    label_error = None
    if suggested or attribution:
        try:
            existing = _existing_labels(ctx, repo.name)
            on_issue = _issue_labels(ctx, repo.name, number)
            if attribution and attribution.lower() not in existing:
                _create_attribution_label(ctx, cfg, repo.name)
                existing[attribution.lower()] = attribution
                label_created = True
            for name in [*suggested, *([attribution] if attribution else [])]:
                actual = existing.get(name.lower())
                if actual is None or actual.lower() == repo.label.lower():
                    skipped.append(name)
                elif actual.lower() in on_issue:
                    if actual not in present:
                        present.append(actual)
                elif actual not in applied:
                    applied.append(actual)
            if applied:
                args = ["issue", "edit", str(number), "-R", repo.name]
                _gh(ctx, [*args, "--add-label", ",".join(applied)])
        except PostError as exc:
            label_error = str(exc)
            applied = []
    if applied:
        events.emit(
            "issue.labeled",
            {"repo": repo.name, "number": number, "labels": applied},
            source="owner",
        )

    after = tasks.issue_updated_at(repo.name, number, runner)
    final = _save(
        repo.name,
        number,
        {
            "status": "held" if label_error else "done",
            "labels": applied,
            "labels_already_present": present,
            "labels_skipped": skipped,
            "label_created": attribution if label_created else None,
            "bot_tag": bot_tag,
            "posted_at": events.now_iso(),
            "posted_by": "owner",
            "updated_at_after": after,
        },
    )
    summary = {
        "repo": repo.name,
        "number": number,
        "url": url,
        "action": action,
        "labels": applied,
        "labels_already_present": present,
        "labels_skipped": skipped,
        "label_created": attribution if label_created else None,
        "bot_tag": bot_tag,
        "label_error": label_error,
        "status": final["status"],
    }
    events.emit("task.posted", summary, source="owner")
    return summary
