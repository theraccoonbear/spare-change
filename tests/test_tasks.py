from __future__ import annotations

import json
import subprocess

import pytest

from spare_change import tasks
from spare_change.config import parse_config
from spare_change.guard import REAL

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
    with pytest.raises(tasks.TaskError, match="any of the 3 repos \\(GH_TOKEN is unset\\)"):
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
    assert done[0]["data"] == {"repo": "o/high", "number": 3, "report": str(report)}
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
