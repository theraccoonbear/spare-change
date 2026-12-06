from __future__ import annotations

import json
import subprocess

import pytest

from spare_change import tasks
from spare_change.config import parse_config
from spare_change.guard import REAL, TRIAGE_MARKER

# Broker, guard and task code stamps events and dates with the entry-point
# clock (spare_change.clock.now); a fixed time is injected for every test.
pytestmark = pytest.mark.usefixtures("fixed_clock")

CFG = parse_config(
    {
        "repos": [
            {"name": "o/low", "priority": 2},
            {"name": "o/high", "priority": 1, "notes": "be careful", "test_command": "make test"},
            {"name": "o/capped", "priority": 3, "max_mode": "triage"},
        ]
    }
)


def issue(n, updated="2026-12-01T00:00:00Z"):
    return {"number": n, "title": f"Issue {n}", "url": f"https://x/{n}", "updatedAt": updated}


class FakeGh:
    def __init__(self, issues: dict[str, list[dict]], fail: set[str] | None = None):
        self.issues = issues
        self.fail = fail or set()
        self.calls: list[list[str]] = []

    def __call__(self, argv):
        self.calls.append(argv)
        assert argv[0] == REAL["gh"]
        assert argv[1:3] == ["issue", "list"]
        repo = argv[argv.index("-R") + 1]
        if repo in self.fail:
            return subprocess.CompletedProcess(argv, 4, "", "gh: To use GitHub CLI, set GH_TOKEN")
        return subprocess.CompletedProcess(argv, 0, json.dumps(self.issues.get(repo, [])), "")


# The sections of a grooming comment that passes tasks.comment_problems().
GROOMED_SECTIONS = """\
**Problem:** the parser drops trailing whitespace.

**Acceptance criteria:**
- [ ] `parse("a ")` keeps the space.

**Proposed solution:** keep the whitespace in `src/parse.py:tokenize`.

**Plan:**
1. Change `tokenize` and add a test.

**Test plan:** a case in tests/test_parse.py; `make test`.

**Decisions made** (reply "yes" to accept all, or override by number):
1. Decided: **keep the space**, because the README documents it.

**Size / risk / dependencies:** S / low / none.

**Ready for agent:** yes.

**Open questions:** None.
"""
GROOMED = f"{TRIAGE_MARKER}\n\N{ROBOT FACE} **Automated grooming**\n\n{GROOMED_SECTIONS}"


def write_comment(repo="o/c", number=1, body=GROOMED):
    path = tasks.comment_path(repo, number)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    return path


def write_report(tmp_path, name="r.md", sections=tasks.REPORT_SECTIONS):
    p = tmp_path / name
    p.write_text("# t\n\n" + "".join(f"## {s}\n\nx\n\n" for s in sections))
    return p


def test_priority_order_and_payload(events_lines):
    gh = FakeGh({"o/low": [issue(1)], "o/high": [issue(9), issue(3)]})
    t = tasks.next_task(CFG, gh)
    assert (t["repo"], t["number"]) == ("o/high", 3)
    assert t["mode"] == "triage"
    assert t["notes"] == "be careful"
    assert t["test_command"] == "make test"
    assert t["report_path"].endswith("triage/o__high/3.md")
    assert t["clone_dir"].endswith("workspace/repos/o__high")
    assert t["resumed"] is False
    assert [e["type"] for e in events_lines()] == ["task.picked"]
    # Only read-only gh calls were made.
    assert all(c[1:3] == ["issue", "list"] for c in gh.calls)


def test_resume_returns_current_until_done(tmp_path):
    gh = FakeGh({"o/high": [issue(3), issue(4)]})
    first = tasks.next_task(CFG, gh)
    again = tasks.next_task(CFG, gh)
    assert (again["repo"], again["number"]) == (first["repo"], first["number"])
    assert again["resumed"] is True
    tasks.mark_done(CFG, "o/high", 3, str(write_report(tmp_path)))
    assert tasks.next_task(CFG, gh)["number"] == 4


def test_done_issue_skipped_until_updated(tmp_path):
    gh = FakeGh({"o/high": [issue(3)]})
    tasks.next_task(CFG, gh)
    tasks.mark_done(CFG, "o/high", 3, str(write_report(tmp_path)))
    assert tasks.next_task(CFG, gh) is None
    gh.issues["o/high"] = [issue(3, updated="2026-12-05T00:00:00Z")]
    t = tasks.next_task(CFG, gh)
    assert t["number"] == 3


def test_empty_when_all_done():
    assert tasks.next_task(CFG, FakeGh({})) is None


def test_closed_current_issue_is_dropped():
    gh = FakeGh({"o/high": [issue(3)], "o/low": [issue(1)]})
    tasks.next_task(CFG, gh)
    gh.issues["o/high"] = []
    t = tasks.next_task(CFG, gh)
    assert (t["repo"], t["number"]) == ("o/low", 1)


def test_failing_repo_skipped_with_warning(events_lines):
    warnings = []
    gh = FakeGh({"o/low": [issue(1)]}, fail={"o/high"})
    t = tasks.next_task(CFG, gh, warn=warnings.append)
    assert t["repo"] == "o/low"
    assert "gh issue list failed for o/high" in warnings[0]
    assert "error" in [e["type"] for e in events_lines()]


def test_all_repos_failing_raises():
    gh = FakeGh({}, fail={"o/low", "o/high", "o/capped"})
    with pytest.raises(tasks.TaskError, match=r"any of the 3 repos \(is the GitHub broker"):
        tasks.next_task(CFG, gh)


def test_done_validates(tmp_path):
    gh = FakeGh({"o/high": [issue(3)]})
    tasks.next_task(CFG, gh)
    with pytest.raises(tasks.TaskError, match="does not exist"):
        tasks.mark_done(CFG, "o/high", 3, str(tmp_path / "missing.md"))
    partial = write_report(tmp_path, "p.md", tasks.REPORT_SECTIONS[:3])
    with pytest.raises(tasks.TaskError, match="missing sections: Reproducibility"):
        tasks.mark_done(CFG, "o/high", 3, str(partial))
    with pytest.raises(tasks.TaskError, match="not the current task"):
        tasks.mark_done(CFG, "o/high", 4, str(write_report(tmp_path)))
    with pytest.raises(tasks.TaskError, match="not in the config"):
        tasks.mark_done(CFG, "o/nope", 3, str(write_report(tmp_path)))


def test_done_records_and_emits(tmp_path, events_lines):
    gh = FakeGh({"o/high": [issue(3)]})
    tasks.next_task(CFG, gh)
    report = write_report(tmp_path)
    rec = tasks.mark_done(CFG, "o/high", 3, str(report))
    assert rec["status"] == "done"
    done = [e for e in events_lines() if e["type"] == "task.done"]
    assert done[0]["data"] == {
        "repo": "o/high",
        "number": 3,
        "report": str(report),
        "status": "done",
        "commented": False,
        "comment_url": None,
    }
    assert rec["commented"] is False
    rows = {r["repo"]: r for r in tasks.progress(CFG)}
    assert rows["o/high"]["triaged"] == 1
    assert rows["o/low"]["triaged"] == 0


def test_template_has_all_sections():
    text = tasks.render_template({"repo": "o/r", "number": 1, "title": "t"})
    assert tasks.missing_sections(text) == []


def test_cli_task_next_and_done(make_config, run_cli, monkeypatch, tmp_path):
    make_config(repos=[{"name": "o/high"}])
    gh = FakeGh({"o/high": [issue(7)]})
    monkeypatch.setattr(tasks, "default_runner", gh)
    rc, out, _ = run_cli("task", "next")
    assert rc == 0
    payload = json.loads(out)
    assert payload["number"] == 7
    rc, out, _ = run_cli(
        "task", "done", "--repo", "o/high", "--issue", "7", "--report", str(write_report(tmp_path))
    )
    assert rc == 0
    rc, out, _ = run_cli("task", "next")
    assert rc == 0
    assert out == ""


def test_cli_task_next_fails_clearly(make_config, run_cli, monkeypatch):
    make_config(repos=[{"name": "o/high"}])
    monkeypatch.setattr(tasks, "default_runner", FakeGh({}, fail={"o/high"}))
    rc, out, err = run_cli("task", "next")
    assert rc == 2
    assert out == ""
    assert "gh issue list failed for o/high" in err


# --- comment mode ----------------------------------------------------------------

CCFG = parse_config(
    {
        "autonomy": {"mode": "comment"},
        "repos": [
            {"name": "o/c", "mode": "comment"},
            {"name": "o/t", "mode": "triage", "max_mode": "triage", "priority": 2},
        ],
    }
)


class FakeGhView(FakeGh):
    """Also answers `gh issue view N --json updatedAt` after our own writes."""

    def __init__(self, issues, after="2026-12-06T00:00:00Z"):
        super().__init__(issues)
        self.after = after

    def __call__(self, argv):
        if argv[1:3] == ["issue", "view"]:
            self.calls.append(argv)
            rc = 0 if self.after else 1
            return subprocess.CompletedProcess(argv, rc, json.dumps({"updatedAt": self.after}), "")
        return super().__call__(argv)


def test_payload_says_whether_to_comment():
    gh = FakeGh({"o/c": [issue(1)], "o/t": [issue(2)]})
    t = tasks.next_task(CCFG, gh)
    assert (t["repo"], t["mode"], t["may_comment"]) == ("o/c", "comment", True)
    assert t["comment_marker"] == "<!-- spare-change:triage v1 -->"
    assert t["comment_path"].endswith("triage/o__c/1.comment.md")


def test_done_with_comment_records_and_emits(tmp_path, events_lines):
    gh = FakeGhView({"o/c": [issue(1)]})
    tasks.next_task(CCFG, gh)
    write_comment()
    url = "https://github.com/o/c/issues/1#issuecomment-99"
    rec = tasks.mark_done(
        CCFG,
        "o/c",
        1,
        str(write_report(tmp_path)),
        comment_url=url,
        labels=["bug", " docs "],
        runner=gh,
    )
    assert rec["commented"] is True
    assert rec["comment_url"] == url
    assert rec["comment_action"] == "created"
    assert rec["labels"] == ["bug", "docs"]
    assert rec["updated_at_after"] == "2026-12-06T00:00:00Z"
    by_type = {e["type"]: e["data"] for e in events_lines()}
    assert by_type["issue.commented"] == {
        "repo": "o/c",
        "number": 1,
        "url": url,
        "action": "created",
    }
    assert by_type["issue.labeled"] == {"repo": "o/c", "number": 1, "labels": ["bug", "docs"]}
    assert by_type["task.done"]["commented"] is True
    assert "issue.closed" not in by_type
    assert {r["repo"]: r["commented"] for r in tasks.progress(CCFG)} == {"o/c": 1, "o/t": 0}


def test_own_comment_does_not_cause_retriage(tmp_path):
    gh = FakeGhView({"o/c": [issue(1)]})
    tasks.next_task(CCFG, gh)
    write_comment()
    url = "https://github.com/o/c/issues/1#issuecomment-99"
    tasks.mark_done(CCFG, "o/c", 1, str(write_report(tmp_path)), comment_url=url, runner=gh)
    gh.issues["o/c"] = [issue(1, updated="2026-12-06T00:00:00Z")]
    assert tasks.next_task(CCFG, gh) is None
    gh.issues["o/c"] = [issue(1, updated="2026-12-07T00:00:00Z")]
    assert tasks.next_task(CCFG, gh)["number"] == 1


def test_done_updated_comment_and_close(tmp_path, events_lines):
    gh = FakeGhView({"o/c": [issue(1)]})
    tasks.next_task(CCFG, gh)
    write_comment()
    url = "https://github.com/O/C/issues/1#issuecomment-5"
    rec = tasks.mark_done(
        CCFG,
        "o/c",
        1,
        str(write_report(tmp_path)),
        comment_url=url,
        comment_action="updated",
        closed_as="duplicate",
        runner=gh,
    )
    assert rec["comment_action"] == "updated"
    closed = [e["data"] for e in events_lines() if e["type"] == "issue.closed"]
    assert closed == [{"repo": "o/c", "number": 1, "as": "duplicate"}]


def test_done_warns_when_updated_at_unreadable(tmp_path):
    gh = FakeGhView({"o/c": [issue(1)]}, after=None)
    tasks.next_task(CCFG, gh)
    warnings = []
    rec = tasks.mark_done(
        CCFG, "o/c", 1, str(write_report(tmp_path)), labels=["bug"], runner=gh, warn=warnings.append
    )
    assert rec["updated_at_after"] is None
    assert "may be re-triaged" in warnings[0]


@pytest.mark.parametrize(
    "kwargs,fragment",
    [
        ({"comment_url": "https://github.com/o/c/issues/2#issuecomment-1"}, "must look like"),
        ({"comment_url": "https://github.com/o/other/issues/1#issuecomment-1"}, "must look like"),
        ({"comment_url": "https://github.com/o/c/pull/1#issuecomment-1"}, "must look like"),
        ({"comment_action": "updated"}, "needs --comment-url"),
        ({"closed_as": "not-planned"}, "needs its triage comment"),
    ],
)
def test_done_rejects_bad_comment_args(tmp_path, kwargs, fragment):
    tasks.next_task(CCFG, FakeGh({"o/c": [issue(1)]}))
    with pytest.raises(tasks.TaskError, match=fragment):
        tasks.mark_done(CCFG, "o/c", 1, str(write_report(tmp_path)), **kwargs)


def test_done_rejects_writes_in_triage_mode(tmp_path):
    tasks.next_task(CCFG, FakeGh({"o/t": [issue(2)]}))
    url = "https://github.com/o/t/issues/2#issuecomment-1"
    with pytest.raises(tasks.TaskError, match="effective mode for o/t is triage"):
        tasks.mark_done(CCFG, "o/t", 2, str(write_report(tmp_path)), comment_url=url)


def test_comment_template_has_marker():
    text = tasks.render_comment_template()
    assert text.startswith("<!-- spare-change:triage v1 -->\n")
    assert "Automated grooming" in text
    assert "Automated triage" not in text


def test_reports_list_skips_comment_drafts(tmp_path):
    d = tasks.paths.triage_dir() / "o__c"
    d.mkdir(parents=True)
    (d / "1.md").write_text("# r")
    (d / "1.comment.md").write_text("c")
    assert [p.name for p in tasks.list_reports()] == ["1.md"]


def test_cli_done_with_comment(make_config, run_cli, monkeypatch, tmp_path):
    make_config(autonomy={"mode": "comment"}, repos=[{"name": "o/c", "mode": "comment"}])
    gh = FakeGhView({"o/c": [issue(7)]})
    monkeypatch.setattr(tasks, "default_runner", gh)
    run_cli("task", "next")
    write_comment("o/c", 7)
    url = "https://github.com/o/c/issues/7#issuecomment-3"
    rc, out, err = run_cli(
        "task",
        "done",
        "--repo",
        "o/c",
        "--issue",
        "7",
        "--report",
        str(write_report(tmp_path)),
        "--comment-url",
        url,
        "--labels",
        "bug,docs",
    )
    assert rc == 0, err
    assert f"comment (created): {url}" in out
    rc, out, _ = run_cli("task", "comment-template")
    assert out.startswith("<!-- spare-change:triage v1 -->")
