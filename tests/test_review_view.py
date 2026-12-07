"""The `review list` view (review_view): width, colour, grouping and collapse,
on Items built in memory. No clock: `now` is passed in."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from spare_change import review, review_view, tasks

NOW = 1_800_000_000.0
HELD_AT = "2027-01-14T15:00:00Z"  # 17h before NOW
ANSI = re.compile(r"\033\[[0-9;]*m")
LONG = "Equivalence-checking harness (evaluate-based sampling) -- foundation for AST passes"


def item(repo, n, title=LONG, ready="yes", words=207, problems=()):
    return review.Item(
        repo=repo,
        number=n,
        title=title,
        status="held",
        held_at=HELD_AT,
        draft=Path(f"/nonexistent/{n}.comment.md"),
        report=None,
        words=words,
        problems=list(problems),
        ready=ready,
    )


def inbox():
    """Like the live data: a repo of good drafts, repos of old-format drafts,
    one draft needing work, and a triage-mode repo with reports only."""
    items = [item("theraccoonbear/exprforge", n) for n in (6, 8, 9)]
    items.append(item("theraccoonbear/exprforge", 12, title="REPL", ready="no"))
    items += [
        item("theraccoonbear/FunBunRun", n, "Tracking: port to TypeScript", "?", 122,
             [review.OLD_FORMAT])
        for n in range(1, 21)
    ]  # fmt: skip
    items.append(item("theraccoonbear/spare-change", 6, "Review inbox", "no", 221))
    items.append(
        item("theraccoonbear/spare-change", 7, "Plan gap", problems=["Plan needs numbered steps"])
    )
    return items, {"theraccoonbear/Super-Spaceguy-Shooter": 52}


def view(width=100, color=False, show_all=False, data=None):
    items, reports = data or inbox()
    return review_view.format_list(items, NOW, reports, width=width, color=color, show_all=show_all)


@pytest.mark.parametrize("width", [40, 60, 80, 120])
@pytest.mark.parametrize("show_all", [False, True])
@pytest.mark.parametrize("color", [False, True])
def test_no_line_is_wider_than_the_terminal(width, show_all, color):
    lines = view(width, color, show_all)
    assert lines
    for line in lines:
        assert len(ANSI.sub("", line)) <= width, line


def test_title_is_cut_with_an_ellipsis():
    plain = view(80)
    row = next(ln for ln in plain if ln.startswith("  #8 "))
    assert len(row) == 80 and row.endswith("...")
    wide = view(200)
    assert any(ln.endswith(LONG) for ln in wide)
    colored = [ANSI.sub("", ln) for ln in view(80, color=True)]
    assert next(ln for ln in colored if ln.startswith("  #8 ")).endswith("…")


def test_narrow_terminals_drop_words_then_age():
    def head(width):
        return view(width)[0].split()

    assert head(120) == ["#", "AGE", "WORDS", "CHECK", "READY", "TITLE"]
    assert head(80) == ["#", "AGE", "WORDS", "CHECK", "READY", "TITLE"]
    assert head(60) == ["#", "AGE", "CHECK", "READY", "TITLE"]
    assert head(50) == ["#", "CHECK", "READY", "TITLE"]
    assert next(ln for ln in view(60) if ln.startswith("  #6 ")).split()[:4] == [
        "#6", "17h", "ok", "yes",
    ]  # fmt: skip


def test_grouped_by_repo_ready_first_and_problems_collapsed():
    lines = view(120)
    text = "\n".join(lines)
    assert lines[1] == "theraccoonbear/exprforge  3 ready, 1 not ready, 0 need work"
    assert [ln.split()[0] for ln in lines[2:6]] == ["#6", "#8", "#9", "#12"]
    assert lines.index("theraccoonbear/FunBunRun  0 ready, 20 need work") == 6
    fix = "make retriage REPO=theraccoonbear/FunBunRun"
    assert lines[7] == f"  20 drafts use the old format -> {fix}"
    # Collapsed: no FunBunRun rows and no problem lines.
    assert "Tracking" not in text and "missing sections" not in text
    see = "make review ALL=1 REPO=theraccoonbear/spare-change"
    assert f"  1 draft fails check-comment -> {see}" in lines
    assert "Plan gap" not in text
    # Report-only issues: one line for the repo, no rows.
    shooter = [ln for ln in lines if "Super-Spaceguy" in ln]
    assert shooter == [
        "theraccoonbear/Super-Spaceguy-Shooter  52 reports (triage mode, nothing to post)"
        " -> make triage-report"
    ]


def test_footer_counts_and_next_commands():
    lines = view(120)
    assert lines[-5] == ""
    assert lines[-4] == "5 drafts pass the check (3 ready), 21 need work, 52 report-only"
    assert lines[-3] == "next: make review-show REPO=theraccoonbear/exprforge ISSUE=6"
    assert lines[-2] == '      make review-approve REPO=theraccoonbear/exprforge ISSUES="6 ..."'
    assert lines[-1] == "      make review ALL=1 lists the 21 collapsed drafts"


def test_all_lists_every_row_with_its_problem():
    lines = view(120, show_all=True)
    fun = [ln for ln in lines if "Tracking" in ln]
    assert len(fun) == 20
    assert fun[0].split()[:5] == ["#1", "17h", "122", "x", "old"]
    problem = "- " + review.OLD_FORMAT
    assert sum(1 for ln in lines if ln.strip() == problem) == 20
    assert "make retriage REPO=theraccoonbear/FunBunRun" in "\n".join(lines)
    assert not any("make review ALL=1" in ln for ln in lines)
    gap = lines.index(next(ln for ln in lines if "Plan gap" in ln))
    assert lines[gap].split()[3:5] == ["x", "plan"]
    assert lines[gap + 1].strip() == "- Plan needs numbered steps"
    # A long problem stays on one line.
    narrow = view(60, show_all=True)
    assert all(len(ln) <= 60 for ln in narrow)
    assert any(ln.strip().startswith("- missing sections") and ln.endswith("...") for ln in narrow)


def test_color_on_and_off():
    plain = "\n".join(view(120))
    assert "\033[" not in plain
    assert "✓" not in plain and "✗" not in plain and "·" not in plain
    assert plain.isascii()
    colored = view(120, color=True, show_all=True)
    text = "\n".join(colored)
    assert "\033[1mtheraccoonbear/exprforge\033[0m" in text  # bold repo header
    assert "\033[32m✓" in text  # check passes: green
    assert "\033[31m✗ old format" in text  # check fails: red
    assert "\033[32myes  \033[0m" in text and "\033[33mno   \033[0m" in text
    assert "\033[2m?    \033[0m" in text  # ready unknown: dim
    assert "\033[2m   17h\033[0m" in text  # age: dim
    assert "·" in text and "→" in text


@pytest.mark.parametrize(
    "mode,env,isatty,want",
    [
        ("always", {"NO_COLOR": "1"}, False, True),
        ("never", {}, True, False),
        ("auto", {}, True, True),
        ("auto", {}, False, False),
        ("auto", {"NO_COLOR": "1"}, True, False),
        ("auto", {"NO_COLOR": ""}, True, True),
        ("auto", {"SPARE_CHANGE_COLOR": "always"}, False, True),
        ("auto", {"SPARE_CHANGE_COLOR": "never"}, True, False),
        ("auto", {"SPARE_CHANGE_COLOR": "always", "NO_COLOR": "1"}, False, False),
    ],
)
def test_use_color(mode, env, isatty, want):
    assert review_view.use_color(mode, env, isatty) is want


def test_cli_reads_columns_and_color(run_cli, monkeypatch, fixed_clock):
    from spare_change import cli
    from test_hold import CFG

    monkeypatch.setattr(cli, "_load", lambda: CFG)
    items = [item("o/c", 2, title="x" * 200)]
    monkeypatch.setattr(review, "inbox", lambda cfg, repo=None: (items, {"o/t": 3}))
    monkeypatch.setenv("COLUMNS", "60")
    monkeypatch.setenv("SPARE_CHANGE_COLOR", "always")
    monkeypatch.delenv("NO_COLOR", raising=False)
    rc, out, _ = run_cli("review", "list")
    assert rc == 0 and "\033[" in out
    assert all(len(ANSI.sub("", ln)) <= 60 for ln in out.splitlines())
    monkeypatch.setenv("NO_COLOR", "1")
    rc, out, _ = run_cli("review", "list")
    assert "\033[" not in out
    rc, out, _ = run_cli("review", "list", "--color=always")
    assert "\033[" in out
    monkeypatch.setenv("COLUMNS", "120")
    rc, out, _ = run_cli("review", "list", "--color", "never")
    assert "\033[" not in out and "x" * 80 in out


def test_empty_inbox():
    assert review_view.format_list([], NOW) == ["no held drafts"]
    lines = view(data=([], {"o/t": 2}))
    assert lines[0] == "o/t  2 reports (triage mode, nothing to post) -> make triage-report"
    assert lines[2] == "0 drafts pass the check (0 ready), 0 need work, 2 report-only"
    assert tasks.MAX_COMMENT_WORDS > 0
