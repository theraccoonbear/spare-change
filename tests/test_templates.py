"""The Markdown templates: required structure and the values they take."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from spare_change import agent, dispatcher, post, tasks, templates
from spare_change.guard import TRIAGE_MARKER

TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
SKILL = TEMPLATES.parent / "skills/spare-change-triage/SKILL.md"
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


def test_report_template_header_and_sections():
    text = tasks.render_template(TASK)
    assert text.startswith("# o/r#7: A {braced} title\n")
    for line in ("- URL: https://github.com/o/r/issues/7", "- Groomed: 2026-12-05",
                 "- Issue updatedAt: 2026-01-02T03:04:05Z"):  # fmt: skip
        assert line in text.splitlines()
    headings = [ln[3:] for ln in text.splitlines() if ln.startswith("## ")]
    assert headings == list(tasks.REPORT_SECTIONS)
    assert tasks.missing_sections(text) == []


def test_report_template_defaults():
    text = tasks.render_template({})
    assert text.startswith("# OWNER/REPO#N: TITLE\n")
    assert "- URL: URL" in text


def test_report_holds_the_full_working():
    text = tasks.render_template(TASK)
    for section in ("Evidence consulted", "Alternatives rejected", "Not verified"):
        assert f"## {section}" in text
    assert "At most 2" in text


def test_comment_template_structure():
    text = tasks.render_comment_template()
    lines = text.splitlines()
    assert lines[:2] == [TRIAGE_MARKER, post.BOT_TAG]
    labels = [m.group(1).rstrip(":") for ln in lines if (m := re.match(r"^\*\*([^*]+)\*\*", ln))]
    assert labels == [*tasks.COMMENT_SECTIONS, tasks.OPEN_QUESTIONS]
    assert lines[-1] == f"<sub>Groomed 2026-12-05 · [process]({tasks.PROCESS_URL})</sub>"
    assert "{" not in text
    # The process is explained once, in docs/PROCESS.md, not in every comment.
    for boilerplate in ("To approve", 'reply "yes"', "override by number", "agent-ok"):
        assert boilerplate not in text
    for dropped in ("**Type:**", "**Area:**", "**Suggested labels:**"):
        assert dropped not in text
    assert tasks.comment_words(text) <= 200


def test_process_url_points_at_the_process_doc():
    assert tasks.PROCESS_URL.startswith(f"https://github.com/{tasks.SPARE_CHANGE_REPO}/")
    assert tasks.PROCESS_URL.endswith("/blob/main/docs/PROCESS.md")
    doc = (TEMPLATES.parent / "docs/PROCESS.md").read_text()
    for needle in ('"yes"', "by number", "`agent-ok`", "`spare-change`", "Ready for agent",
                   "draft", "merge", "existing 🤖 comment"):  # fmt: skip
        assert needle in doc, needle
    assert "docs/PROCESS.md" in (TEMPLATES.parent / "README.md").read_text()


def test_comment_template_passes_its_own_check():
    assert tasks.comment_problems(tasks.render_comment_template()) == []


def test_templates_take_the_date():
    assert "2027-01-02" in tasks.render_template(TASK, today="2027-01-02")
    assert "2027-01-02" in tasks.render_comment_template(today="2027-01-02")


def test_initial_message():
    text = agent.initial_message(CFG)
    assert text.startswith("Follow the spare-change-triage skill.")
    assert "spare-change task next" in text and "spare-change task done" in text
    assert "at most 2" in text
    assert text.rstrip().endswith("The global ceiling is comment.")


@pytest.mark.parametrize("hold", [True, False])
def test_one_issue_message(hold):
    text = agent.one_issue_message(CFG, "o/r#9", hold)
    assert "exactly one issue: o/r#9." in text
    assert "at most 2" in text
    assert "reply that you are finished and wait" in text
    if hold:
        assert "Never run `spare-change task post`" in text
        assert "--suggested-labels" in text
    else:
        assert "The global ceiling is comment." in text


def test_resume_message():
    assert "spare-change task next" in dispatcher.RESUME_MESSAGE
    assert "spare-change-triage skill" in dispatcher.RESUME_MESSAGE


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
    skill = SKILL.read_text()
    agents = (TEMPLATES / "AGENTS.md").read_text()
    assert not agents.startswith("---")
    headings = [ln for ln in skill.splitlines() if ln.startswith("## ")]
    assert headings
    for heading in headings:
        assert heading in agents
    for hard_rule in ("Hold mode", "Posting to GitHub", "spare-change task next"):
        assert hard_rule in agents


def _body(text: str) -> str:
    return text[text.index("You groom open issues") :]


def test_agents_md_body_is_the_skill_body():
    assert _body((TEMPLATES / "AGENTS.md").read_text()) == _body(SKILL.read_text())


@pytest.mark.parametrize("doc", [SKILL, TEMPLATES / "AGENTS.md"], ids=["skill", "agents"])
def test_instructions_require_grooming(doc):
    text = doc.read_text()
    for needle in (
        "## Resolve, don't ask",
        "## Self-check",
        "spare-change task check-comment",
        "at most 2",
        "has failed",
        "git blame",
        "Not verified",
        "task retriage",
        "Never claim to have run",
    ):
        assert needle in text, needle
    for section in tasks.COMMENT_SECTIONS:
        assert section in text, section
