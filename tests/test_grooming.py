"""Grooming comments (the structure check `task done` and `task check-comment`
apply) and `task retriage` (the owner queues groomed issues again)."""

from __future__ import annotations

import pytest

from spare_change import post, tasks
from spare_change.guard import TRIAGE_MARKER
from test_hold import CFG, HOLD, FakePostGh
from test_tasks import GROOMED, FakeGh, issue, write_comment, write_report

pytestmark = pytest.mark.usefixtures("fixed_clock")

ONE = {"SPARE_CHANGE_ONE_ISSUE": "o/c#2"}


# --- comment_problems -------------------------------------------------------------------


def test_groomed_comment_passes():
    assert tasks.comment_problems(GROOMED) == []


def test_missing_marker_and_sections():
    problems = tasks.comment_problems("**Problem:** x\n")
    assert any("marker" in p for p in problems)
    missing = next(p for p in problems if p.startswith("missing sections"))
    for section in tasks.COMMENT_SECTIONS[1:]:
        assert section in missing
    assert "Problem," not in missing


def test_old_triage_format_is_rejected():
    old = (
        f"{TRIAGE_MARKER}\n- **Type:** bug\n\n**Summary:** x.\n\n"
        "**Questions:**\n1. A?\n2. B?\n3. C?\n"
    )
    problems = tasks.comment_problems(old)
    assert any(p.startswith("missing sections") for p in problems)


def test_acceptance_criteria_need_a_checklist():
    body = GROOMED.replace('- [ ] `parse("a ")` keeps the space.', "It works.")
    assert tasks.comment_problems(body) == [
        "Acceptance criteria needs a checklist of testable items (- [ ] ...)"
    ]


DECISION = "1. **Keep the space**: the README documents it."
STEP = "1. `src/parse.py`: keep the whitespace in `tokenize`; add a case to tests/test_parse.py."


def test_decisions_need_numbers_or_none():
    body = GROOMED.replace(DECISION, "We will see.")
    assert tasks.comment_problems(body) == ["Decisions needs numbered decisions, or None"]
    assert tasks.comment_problems(GROOMED.replace(DECISION, "None.")) == []


def test_plan_needs_numbered_steps():
    body = GROOMED.replace(STEP, "Change the parser.")
    assert tasks.comment_problems(body) == ["Plan needs numbered steps"]


def test_open_questions_section_is_optional():
    assert "Open questions" not in GROOMED
    assert tasks.comment_problems(GROOMED) == []


def _questions(*items: str) -> str:
    return GROOMED + "\n**Open questions:**\n" + "\n".join(items) + "\n"


def test_two_questions_with_recommendations_pass():
    body = _questions(
        "1. Name the flag `--keep`? Recommended: `--keep`, as in the CLI's other flags.",
        "2. Default on or off?",
        "   Recommended answer: off; work proceeds on that.",
    )
    assert tasks.comment_problems(body) == []


def test_more_than_two_questions_fail():
    body = _questions(*(f"{i}. Q{i}? Recommended: yes." for i in (1, 2, 3)))
    assert tasks.comment_problems(body) == [
        "3 open questions; at most 2 are allowed."
        " Settle the rest from the evidence and list them under Decisions"
    ]


def test_question_without_recommendation_fails():
    body = _questions("1. Recommended: a.", "2. Which colour?")
    assert tasks.comment_problems(body) == ["open question 2 has no recommended answer"]


def test_open_questions_must_be_numbered():
    for body in (_questions("Maybe later."), _questions("None.")):
        assert tasks.comment_problems(body) == [
            "Open questions must be numbered; omit the section when there are none"
        ]


def test_word_count_warns_above_the_limit():
    assert tasks.comment_warnings(GROOMED) == []
    words = tasks.comment_words(GROOMED)
    assert 30 < words < 80
    footer = f"<sub>Groomed 2026-12-06 · [process]({tasks.PROCESS_URL})</sub>\n"
    assert tasks.comment_words(GROOMED + footer) == words
    long = GROOMED.replace("the README documents it.", "word " * 300)
    (warning,) = tasks.comment_warnings(long)
    assert warning.startswith(f"the comment has {tasks.comment_words(long)} words")
    assert tasks.comment_problems(long) == []


def test_long_comment_warns_but_does_not_block_done(tmp_path):
    tasks.next_task(CFG, FakeGh({"o/c": [issue(2)]}), env={**HOLD, **ONE})
    write_comment("o/c", 2, body=GROOMED.replace("the README documents it.", "word " * 300))
    warnings = []
    rec = tasks.mark_done(
        CFG, "o/c", 2, str(write_report(tmp_path)), env=HOLD, warn=warnings.append
    )
    assert rec["status"] == "held"
    assert len(warnings) == 1 and "words; keep it under about 300" in warnings[0]


# --- task done and check-comment --------------------------------------------------------


def test_held_done_rejects_a_draft_without_the_sections(tmp_path):
    tasks.next_task(CFG, FakeGh({"o/c": [issue(2)]}), env={**HOLD, **ONE})
    write_comment("o/c", 2, body=f"{TRIAGE_MARKER}\n**Summary:** x\n")
    with pytest.raises(tasks.TaskError, match="missing sections: Problem, Acceptance criteria"):
        tasks.mark_done(CFG, "o/c", 2, str(write_report(tmp_path)), env=HOLD)
    write_comment("o/c", 2)
    assert tasks.mark_done(CFG, "o/c", 2, str(write_report(tmp_path)), env=HOLD)["status"] == "held"


def test_posted_done_needs_its_draft(tmp_path):
    tasks.next_task(CFG, FakeGh({"o/c": [issue(2)]}))
    url = "https://github.com/o/c/issues/2#issuecomment-1"
    with pytest.raises(tasks.TaskError, match="draft must be kept"):
        tasks.mark_done(CFG, "o/c", 2, str(write_report(tmp_path)), comment_url=url)


def test_posted_done_rejects_too_many_questions(tmp_path):
    tasks.next_task(CFG, FakeGh({"o/c": [issue(2)]}))
    write_comment("o/c", 2, body=_questions(*(f"{i}. Recommended: x." for i in (1, 2, 3))))
    url = "https://github.com/o/c/issues/2#issuecomment-1"
    with pytest.raises(tasks.TaskError, match="3 open questions"):
        tasks.mark_done(CFG, "o/c", 2, str(write_report(tmp_path)), comment_url=url)


def test_cli_check_comment(make_config, run_cli, monkeypatch, tmp_path):
    make_config(autonomy={"mode": "comment"}, repos=[{"name": "o/c", "mode": "comment"}])
    rc, _, err = run_cli("task", "check-comment")
    assert rc == 2 and "no current task" in err
    monkeypatch.setattr(tasks, "default_runner", FakeGh({"o/c": [issue(4)]}))
    run_cli("task", "next")
    rc, _, err = run_cli("task", "check-comment")
    assert rc == 1 and "cannot be read" in err
    write_comment("o/c", 4)
    rc, out, _ = run_cli("task", "check-comment")
    assert rc == 0 and "passes the checks" in out
    bad = tmp_path / "bad.md"
    bad.write_text(_questions("1. Which?"))
    rc, _, err = run_cli("task", "check-comment", "--path", str(bad))
    assert rc == 1 and "open question 1 has no recommended answer" in err
    long = tmp_path / "long.md"
    long.write_text(GROOMED.replace("the README documents it.", "word " * 300))
    rc, _, err = run_cli("task", "check-comment", "--path", str(long))
    assert rc == 0 and "warning: the comment has" in err


# --- retriage ---------------------------------------------------------------------------


def _groom(tmp_path, number, env, **kwargs):
    gh = FakeGh({"o/c": [issue(n) for n in (2, 3, 5)]})
    task = tasks.next_task(CFG, gh, env=env)
    assert task["number"] == number
    write_comment("o/c", number)
    report = tasks.report_path("o/c", number)
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(write_report(tmp_path).read_text())
    return tasks.mark_done(CFG, "o/c", number, str(report), env=env, **kwargs)


def test_retriage_queues_keeps_history_and_moves_files(tmp_path, events_lines):
    _groom(tmp_path, 2, HOLD, suggested_labels=["bug"])
    gh = FakeGh({"o/c": [issue(n) for n in (2, 3, 5)]})
    res = tasks.retriage(CFG, "o/c", [2, 3])
    assert res == {"repo": "o/c", "queued": [2], "skipped": {3: "never triaged"}}
    rec = tasks.Store.load()[1]["issues"]["o/c#2"]
    assert rec["status"] == "pending"
    assert len(rec["history"]) == 1
    old = rec["history"][0]
    assert old["status"] == "held" and old["suggested_labels"] == ["bug"]
    assert not tasks.report_path("o/c", 2).exists()
    assert not tasks.comment_path("o/c", 2).exists()
    assert old["report_archived"].endswith(".md") and "/history/2-" in old["report_archived"]
    assert old["comment_path_archived"].endswith(".comment.md")
    assert tasks.list_reports() == []
    retriaged = [e["data"] for e in events_lines() if e["type"] == "task.retriage"]
    assert retriaged == [{"repo": "o/c", "numbers": [2]}]
    row = {r["repo"]: r for r in tasks.progress(CFG)}["o/c"]
    assert (row["triaged"], row["pending"]) == (0, 1)
    # task next picks it again, and done keeps the history.
    assert tasks.next_task(CFG, gh, env=HOLD)["number"] == 2
    write_comment("o/c", 2)
    report = tasks.report_path("o/c", 2)
    report.write_text(write_report(tmp_path).read_text())
    rec = tasks.mark_done(CFG, "o/c", 2, str(report), env=HOLD)
    assert rec["status"] == "held" and len(rec["history"]) == 1
    # A second retriage appends.
    tasks.retriage(CFG, "o/c")
    assert len(tasks.Store.load()[1]["issues"]["o/c#2"]["history"]) == 2


def test_retriage_all_skips_pending_and_current(tmp_path):
    _groom(tmp_path, 2, HOLD)
    _groom(tmp_path, 3, HOLD)
    assert tasks.retriage(CFG, "o/c", [2])["queued"] == [2]
    gh = FakeGh({"o/c": [issue(n) for n in (2, 3, 5)]})
    tasks.next_task(CFG, gh, env=HOLD)  # picks #2 again: it is now current
    res = tasks.retriage(CFG, "o/c")
    assert res["queued"] == [3]
    assert res["skipped"] == {2: "it is the current task"}
    assert tasks.retriage(CFG, "o/c", [3])["skipped"] == {3: "status is pending"}


def test_retriage_unknown_repo():
    with pytest.raises(tasks.TaskError, match="not in the config"):
        tasks.retriage(CFG, "o/nope")


def test_retriage_of_a_posted_issue_updates_its_comment(tmp_path):
    _groom(tmp_path, 2, HOLD)
    earlier = {"id": 7, "html_url": "https://github.com/o/c/issues/2#issuecomment-7", "login": "me"}
    assert post.post(CFG, "o/c", 2, runner=FakePostGh(earlier=None), env={})["action"] == "created"
    tasks.retriage(CFG, "o/c", [2])
    rec = _groom(tmp_path, 2, HOLD)
    assert rec["previous_comment_url"] == "https://github.com/o/c/issues/2#issuecomment-99"
    gh = FakePostGh(earlier=earlier)
    res = post.post(CFG, "o/c", 2, runner=gh, env={})
    assert res["action"] == "updated"
    assert [c[:4] for c in gh.writes()] == [["api", "-X", "PATCH", "repos/o/c/issues/comments/7"]]


def test_cli_retriage_is_the_broker_owner_path(make_config, run_cli, monkeypatch, tmp_path):
    make_config(autonomy={"mode": "comment"}, repos=[{"name": "o/c", "mode": "comment"}])
    rc, _, err = run_cli("task", "retriage", "--repo", "o/c")
    assert rc == 2 and "runs in the broker" in err
    monkeypatch.setenv("SPARE_CHANGE_ROLE", "broker")
    rc, out, _ = run_cli("task", "retriage", "--repo", "o/c", "--issue", "8", "--issue", "9")
    assert rc == 0
    assert "o/c: queued for re-triage: none" in out
    assert "o/c#8: skipped (never triaged)" in out
    rc, _, err = run_cli("task", "retriage", "--repo", "o/x")
    assert rc == 2 and "not in the config" in err
