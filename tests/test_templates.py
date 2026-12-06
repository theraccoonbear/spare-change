"""The Markdown templates render byte-identically to the old Python strings."""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from spare_change import agent, dispatcher, tasks, templates
from spare_change.guard import TRIAGE_MARKER

sys.path.insert(0, str(Path(__file__).parent))
import legacy_prompts as old

TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
CFG = SimpleNamespace(autonomy=SimpleNamespace(mode="comment"))
TASK = {
    "repo": "o/r",
    "number": 7,
    "title": "A {braced} title",
    "url": "https://github.com/o/r/issues/7",
    "updated_at": "2026-01-02T03:04:05Z",
}


@pytest.fixture(autouse=True)
def _date(fixed_clock):
    fixed_clock.t = datetime(2026, 12, 5, tzinfo=UTC).timestamp()


def test_report_template_identical():
    want = old.REPORT_TEMPLATE.format(
        repo="o/r", number=7, title=TASK["title"], url=TASK["url"],
        updated_at=TASK["updated_at"], date="2026-12-05",
    )  # fmt: skip
    assert tasks.render_template(TASK) == want


def test_report_template_defaults_identical():
    want = old.REPORT_TEMPLATE.format(
        repo="OWNER/REPO", number="N", title="TITLE", url="URL", updated_at="", date="2026-12-05"
    )
    assert tasks.render_template({}) == want


def test_comment_template_identical():
    want = old.COMMENT_TEMPLATE.format(marker=TRIAGE_MARKER, date="2026-12-05")
    assert tasks.render_comment_template() == want


def test_templates_take_the_date():
    assert "2027-01-02" in tasks.render_template(TASK, today="2027-01-02")
    assert "2027-01-02" in tasks.render_comment_template(today="2027-01-02")


def test_initial_message_identical():
    assert agent.initial_message(CFG) == old.initial_message(CFG)


@pytest.mark.parametrize("hold", [True, False])
def test_one_issue_message_identical(hold):
    assert agent.one_issue_message(CFG, "o/r#9", hold) == old.one_issue_message(CFG, "o/r#9", hold)


def test_resume_message_identical():
    assert dispatcher.RESUME_MESSAGE == old.RESUME_MESSAGE


def test_every_template_file_is_covered():
    names = sorted(p.name for p in TEMPLATES.glob("*.md"))
    assert names == [
        "AGENTS.md",
        "initial-message.md",
        "one-issue-held-message.md",
        "one-issue-message.md",
        "resume-message.md",
        "triage-comment.md",
        "triage-report.md",
    ]


def test_missing_file(monkeypatch, tmp_path):
    monkeypatch.setenv(templates.ENV, str(tmp_path))
    with pytest.raises(templates.TemplateError, match=r"nope\.md cannot be read"):
        templates.render("nope.md")


def test_unknown_placeholder(monkeypatch, tmp_path):
    (tmp_path / "t.md").write_text("hello {who} {what}\n")
    monkeypatch.setenv(templates.ENV, str(tmp_path))
    with pytest.raises(templates.TemplateError, match=r"unknown placeholder.*what"):
        templates.render("t.md", who="x")


def test_unused_value(monkeypatch, tmp_path):
    (tmp_path / "t.md").write_text("hello\n")
    monkeypatch.setenv(templates.ENV, str(tmp_path))
    with pytest.raises(templates.TemplateError, match=r"does not use.*who"):
        templates.render("t.md", who="x")


def test_other_braces_are_literal(monkeypatch, tmp_path):
    (tmp_path / "t.md").write_text("{a} {B} {} {x y}\n")
    monkeypatch.setenv(templates.ENV, str(tmp_path))
    assert templates.render("t.md", a="1") == "1 {B} {} {x y}\n"


def test_agents_md_follows_the_skill():
    skill = (TEMPLATES.parent / "skills/spare-change-triage/SKILL.md").read_text()
    agents = (TEMPLATES / "AGENTS.md").read_text()
    assert not agents.startswith("---")
    headings = [ln for ln in skill.splitlines() if ln.startswith("## ")]
    assert headings
    for heading in headings:
        assert heading in agents
    for hard_rule in ("Hold mode", "Posting to GitHub", "spare-change task next"):
        assert hard_rule in agents
