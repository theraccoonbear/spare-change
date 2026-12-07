"""`spare-change review`: the owner's inbox for held grooming drafts.

A held run leaves each issue with status "held", its comment draft at
tasks.comment_path and its report next to it. These commands are the owner's
review of that queue. Only `approve` writes to GitHub, and it does so through
post.post, the code behind `task post`.

- list: held issues with title, the draft's word count, the check-comment
  result, the "ready" value from the draft, and the age of the hold; the
  view is review_view. Held issues of a repo whose mode cannot comment have
  only a report and are counted, not listed.
- show: one draft (and the report with --report).
- approve: check-comment, then post.post once per issue; a draft with
  problems is refused unless forced. Emits review.approved.
- reject: status "rejected", with the reason, in the issue's
  review_history. `task next` skips a rejected issue until `task retriage`
  queues it again. Never posted. Emits review.rejected.
- export / import: copy drafts out to a directory (or a tar stream) for
  editing, and back in. Import refuses a file without the triage marker or
  failing check-comment, and imports nothing unless every file passes. The
  replaced draft moves to history/ and is listed in review_history. Emits
  review.imported.

Layout of an export: <owner>__<repo>/<N>.comment.md (the draft, the file to
edit) and <owner>__<repo>/<N>.report.md (the report, for reference; import
ignores it). No GitHub access except in approve.
"""

from __future__ import annotations

import io
import re
import tarfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from spare_change import events, post, tasks
from spare_change.config import Config, RepoConfig
from spare_change.guard import TRIAGE_MARKER

HELD = "held"
# The largest draft import accepts, in bytes.
MAX_DRAFT_BYTES = 256 * 1024
_EXPORT_NAME = re.compile(r"^([A-Za-z0-9_.-]+)/(\d+)\.comment\.md$")
# The check-comment problem of a draft that has none of the grooming sections.
OLD_FORMAT = f"missing sections: {', '.join(tasks.COMMENT_SECTIONS)}"
_READY = re.compile(r"\bready(?:\s+for\s+agent)?\s*:\s*\**\s*(yes|no)\b", re.I)


class ReviewError(Exception):
    pass


@dataclass
class Item:
    repo: str
    number: int
    title: str
    status: str
    held_at: str
    draft: Path
    report: Path | None
    words: int = 0
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    ready: str = "?"
    report_only: bool = False

    @property
    def ref(self) -> str:
        return tasks.key(self.repo, self.number)

    @property
    def old_format(self) -> bool:
        """A draft from before the grooming format: none of its sections."""
        return OLD_FORMAT in self.problems


def ready_value(text: str) -> str:
    """The ready value in the Size / risk / deps / ready line: yes, no or ?."""
    section = tasks.comment_sections(text).get("size / risk / deps / ready") or []
    m = _READY.search(" ".join(section))
    return m.group(1).lower() if m else "?"


def age(since: str, now: float) -> str:
    """Compact age of the ISO-8601 UTC time `since` at epoch `now`: 5m, 3h, 2d."""
    try:
        then = datetime.fromisoformat(since.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return "?"
    secs = max(0, int(now - then))
    if secs < 3600:
        return f"{secs // 60}m"
    if secs < 86400:
        return f"{secs // 3600}h"
    return f"{secs // 86400}d"


def _split_key(k: str) -> tuple[str, int]:
    repo, _, n = k.rpartition("#")
    return repo, int(n)


def _repo(cfg: Config, name: str) -> RepoConfig:
    repo = cfg.repo(name)
    if repo is None:
        raise ReviewError(f"repo {name} is not in the config")
    return repo


def _item(cfg: Config, k: str, rec: dict) -> Item:
    repo_name, number = _split_key(k)
    repo = cfg.repo(repo_name)
    draft = Path(rec.get("comment_path") or tasks.comment_path(repo or repo_name, number))
    report = Path(rec["report"]) if rec.get("report") else None
    item = Item(
        repo=repo.name if repo else repo_name,
        number=number,
        title=rec.get("title", ""),
        status=rec.get("status", ""),
        held_at=rec.get("done_at", ""),
        draft=draft,
        report=report,
    )
    if not draft.is_file() and not (repo and tasks.draft_comment(cfg, repo)):
        # A repo whose mode cannot comment keeps only the report: nothing to post.
        item.report_only = True
        return item
    item.problems, item.warnings = tasks.check_comment(draft)
    try:
        text = draft.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return item
    item.words = tasks.comment_words(text)
    item.ready = ready_value(text)
    return item


def held_items(cfg: Config, repo_name: str | None = None) -> list[Item]:
    """Held issues with a comment draft to review (of REPO only, when given),
    by repo and number. Report-only issues (see inbox) are left out."""
    return [i for i in _held(cfg, repo_name) if not i.report_only]


def inbox(cfg: Config, repo_name: str | None = None) -> tuple[list[Item], dict[str, int]]:
    """(held_items, {repo: held issues without a draft in a mode that cannot
    comment}). Those issues have a triage report only and nothing to post."""
    items, reports = [], {}
    for i in _held(cfg, repo_name):
        if i.report_only:
            reports[i.repo] = reports.get(i.repo, 0) + 1
        else:
            items.append(i)
    return items, reports


def _held(cfg: Config, repo_name: str | None = None) -> list[Item]:
    """Every held issue (of REPO only, when given), by repo and number."""
    _, data = tasks.Store.load()
    want = _repo(cfg, repo_name).name.lower() if repo_name else None
    out = []
    for k, rec in data["issues"].items():
        if rec.get("status") != HELD:
            continue
        repo, _ = _split_key(k)
        if want and repo.lower() != want:
            continue
        out.append(_item(cfg, k, rec))
    return sorted(out, key=lambda i: (i.repo.lower(), i.number))


def _record(cfg: Config, repo_name: str, number: int) -> tuple[RepoConfig, dict]:
    repo = _repo(cfg, repo_name)
    _, data = tasks.Store.load()
    rec = data["issues"].get(tasks.key(repo.name, number))
    if not rec:
        raise ReviewError(f"{repo.name}#{number} has no triage record")
    return repo, rec


def item(cfg: Config, repo_name: str, number: int) -> Item:
    repo, rec = _record(cfg, repo_name, number)
    return _item(cfg, tasks.key(repo.name, number), rec)


def _update(repo: str, number: int, updates: dict, entry: dict | None = None) -> dict:
    store, data = tasks.Store.load()
    rec = data["issues"].setdefault(tasks.key(repo, number), {})
    rec.update(updates)
    if entry:
        rec["review_history"] = [*(rec.get("review_history") or []), entry]
    store.save(data)
    return rec


# --- approve / reject -------------------------------------------------------------------


@dataclass
class Approval:
    repo: str
    number: int
    result: dict | None = None
    error: str | None = None
    forced: bool = False


def approve(
    cfg: Config,
    repo_name: str,
    numbers: list[int],
    force: bool = False,
    runner: tasks.Runner | None = None,
    env: dict[str, str] | None = None,
) -> list[Approval]:
    """Post each held draft through post.post, the `task post` path.

    A draft that fails check-comment is refused unless `force`. One issue's
    failure does not stop the others; each outcome is returned."""
    repo = _repo(cfg, repo_name)
    out: list[Approval] = []
    for n in numbers:
        a = Approval(repo.name, n)
        out.append(a)
        _, data = tasks.Store.load()
        rec = data["issues"].get(tasks.key(repo.name, n))
        if not rec or rec.get("status") != HELD:
            a.error = f"no held draft (status: {rec.get('status') if rec else 'none'})"
            continue
        problems, _ = tasks.check_comment(_item(cfg, tasks.key(repo.name, n), rec).draft)
        if problems and not force:
            a.error = "draft fails check-comment (--force to post anyway): " + "; ".join(problems)
            continue
        a.forced = bool(problems)
        try:
            a.result = post.post(cfg, repo.name, n, runner=runner, env=env)
        except post.PostError as exc:
            a.error = str(exc)
            continue
        now = events.now_iso()
        _update(
            repo.name,
            n,
            {"approved_at": now, "approved_forced": a.forced},
            {"action": "approved", "at": now, "forced": a.forced, "url": a.result["url"]},
        )
        events.emit(
            "review.approved",
            {"repo": repo.name, "number": n, "url": a.result["url"], "forced": a.forced},
            source="owner",
        )
    return out


def reject(cfg: Config, repo_name: str, number: int, reason: str) -> dict:
    """Mark a held issue rejected: never posted, skipped by `task next` until
    `task retriage` queues it again. Local state only."""
    reason = " ".join((reason or "").split())
    if not reason:
        raise ReviewError("a reason is required")
    repo, rec = _record(cfg, repo_name, number)
    if rec.get("status") != HELD:
        raise ReviewError(f"{repo.name}#{number} is not held (status: {rec.get('status')})")
    now = events.now_iso()
    updated = _update(
        repo.name,
        number,
        {"status": tasks.REJECTED, "rejected_at": now, "rejected_reason": reason},
        {"action": "rejected", "at": now, "reason": reason, "from_status": HELD},
    )
    events.emit(
        "review.rejected", {"repo": repo.name, "number": number, "reason": reason}, source="owner"
    )
    return updated


# --- export / import --------------------------------------------------------------------


def _export_files(cfg: Config, repo_name: str | None) -> dict[str, bytes]:
    """{relative path: content} for the held drafts and their reports."""
    files: dict[str, bytes] = {}
    for it in held_items(cfg, repo_name):
        slug = it.repo.replace("/", "__")
        try:
            files[f"{slug}/{it.number}.comment.md"] = it.draft.read_bytes()
        except OSError:
            continue
        if it.report and it.report.is_file():
            files[f"{slug}/{it.number}.report.md"] = it.report.read_bytes()
    return files


def export_dir(cfg: Config, dest: Path, repo_name: str | None = None) -> list[str]:
    """Write the held drafts under DEST. Refuses to overwrite any file."""
    files = _export_files(cfg, repo_name)
    clash = [name for name in files if (dest / name).exists()]
    if clash:
        raise ReviewError(f"refusing to overwrite existing files in {dest}: {', '.join(clash)}")
    for name, content in files.items():
        path = dest / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return sorted(files)


def export_tar(cfg: Config, out, now: float, repo_name: str | None = None) -> list[str]:
    """Write the held drafts as an uncompressed tar stream to the binary file OUT."""
    files = _export_files(cfg, repo_name)
    with tarfile.open(fileobj=out, mode="w|") as tar:
        for name in sorted(files):
            info = tarfile.TarInfo(name)
            info.size = len(files[name])
            info.mode = 0o644
            info.mtime = int(now)
            tar.addfile(info, io.BytesIO(files[name]))
    return sorted(files)


def _decode(name: str, raw: bytes) -> str:
    if len(raw) > MAX_DRAFT_BYTES:
        raise ReviewError(f"{name}: larger than {MAX_DRAFT_BYTES} bytes")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ReviewError(f"{name}: not UTF-8") from None


def read_dir(src: Path) -> dict[str, str]:
    """{<slug>/<N>.comment.md: text} under SRC. Symlinks are refused."""
    if not src.is_dir():
        raise ReviewError(f"{src} is not a directory")
    out: dict[str, str] = {}
    for path in sorted(src.glob("*/*.comment.md")):
        name = path.relative_to(src).as_posix()
        if path.is_symlink() or not path.is_file():
            raise ReviewError(f"{name}: not a regular file")
        out[name] = _decode(name, path.read_bytes())
    return out


def read_tar(stream) -> dict[str, str]:
    """{<slug>/<N>.comment.md: text} from a tar stream. Nothing is extracted to
    disk; other files (reports, directories) are ignored."""
    out: dict[str, str] = {}
    try:
        with tarfile.open(fileobj=stream, mode="r|*") as tar:
            for member in tar:
                name = member.name
                while name.startswith("./"):
                    name = name[2:]
                if not name.endswith(".comment.md"):
                    continue
                if not member.isfile():
                    raise ReviewError(f"{name}: not a regular file")
                fh = tar.extractfile(member)
                raw = fh.read(MAX_DRAFT_BYTES + 1) if fh else b""
                out[name] = _decode(name, raw)
    except tarfile.TarError as exc:
        raise ReviewError(f"cannot read the tar stream: {exc}") from None
    return out


@dataclass
class ImportResult:
    imported: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _archive(path: Path, stamp: str) -> str:
    """Move PATH to history/<N>-<stamp>[-k].comment.md next to it."""
    stem, _, suffix = path.name.partition(".")
    hist = path.parent / "history"
    hist.mkdir(parents=True, exist_ok=True)
    dest = hist / f"{stem}-{stamp}.{suffix}"
    k = 2
    while dest.exists():
        dest = hist / f"{stem}-{stamp}-{k}.{suffix}"
        k += 1
    path.replace(dest)
    return str(dest)


def import_drafts(cfg: Config, files: dict[str, str]) -> ImportResult:
    """Replace held drafts with edited copies. All or nothing: every file must
    name a held issue, keep the triage marker and pass check-comment, or no
    draft changes. An unchanged file is skipped."""
    slugs = {r.slug: r for r in cfg.repos}
    _, data = tasks.Store.load()
    errors: list[str] = []
    plan: list[tuple[str, RepoConfig, int, Path, str]] = []
    res = ImportResult()
    if not files:
        raise ReviewError("no <owner>__<repo>/<N>.comment.md files to import")
    for name, text in sorted(files.items()):
        m = _EXPORT_NAME.match(name)
        if not m:
            errors.append(f"{name}: expected <owner>__<repo>/<N>.comment.md")
            continue
        repo = slugs.get(m.group(1))
        number = int(m.group(2))
        if repo is None:
            errors.append(f"{name}: no repo in the config has the slug {m.group(1)}")
            continue
        rec = data["issues"].get(tasks.key(repo.name, number))
        if not rec or rec.get("status") != HELD:
            status = rec.get("status") if rec else "none"
            errors.append(f"{name}: {repo.name}#{number} is not held (status: {status})")
            continue
        if TRIAGE_MARKER not in text:
            errors.append(f"{name}: the marker {TRIAGE_MARKER} is missing; keep it")
            continue
        problems = tasks.comment_problems(text)
        if problems:
            errors.append(f"{name}: " + "; ".join(problems))
            continue
        res.warnings += [f"{name}: {w}" for w in tasks.comment_warnings(text)]
        draft = Path(rec.get("comment_path") or tasks.comment_path(repo, number))
        try:
            current = draft.read_text(encoding="utf-8", errors="replace")
        except OSError:
            current = None
        if current == text:
            res.unchanged.append(name)
            continue
        plan.append((name, repo, number, draft, text))
    if errors:
        raise ReviewError("nothing imported:\n" + "\n".join(f"  {e}" for e in errors))
    now = events.now_iso()
    stamp = now.replace(":", "").replace("-", "")
    for name, repo, number, draft, text in plan:
        archived = _archive(draft, stamp) if draft.is_file() else None
        draft.parent.mkdir(parents=True, exist_ok=True)
        draft.write_text(text, encoding="utf-8")
        _update(
            repo.name,
            number,
            {"comment_path": str(draft), "draft_imported_at": now},
            {"action": "imported", "at": now, "comment_path_archived": archived},
        )
        events.emit(
            "review.imported",
            {"repo": repo.name, "number": number, "archived": archived},
            source="owner",
        )
        res.imported.append(name)
    return res
