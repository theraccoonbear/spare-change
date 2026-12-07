"""`spare-change review`: the owner's inbox for held drafts (list, show,
approve, reject, export and import), against the fakes of test_hold."""

from __future__ import annotations

import io
import tarfile

import pytest

from spare_change import post, review, review_view, tasks
from spare_change.guard import TRIAGE_MARKER
from test_hold import CFG, HOLD, TAGGED, FakePostGh, write_draft
from test_tasks import FakeGh, issue, write_report

pytestmark = pytest.mark.usefixtures("fixed_clock")

# A draft that keeps the marker but fails check-comment (no Plan section).
NO_PLAN = TAGGED.replace("**Plan:**\n1. `src/parse.py`", "Steps:\n- `src/parse.py`")
DAY = 86400


def hold(tmp_path, *numbers, suggested=("bug",)):
    """Groom each issue of o/c in hold mode, as held one-issue runs do."""
    gh = FakeGh({"o/c": [issue(n) for n in numbers]})
    for n in numbers:
        env = {**HOLD, "SPARE_CHANGE_ONE_ISSUE": f"o/c#{n}"}
        tasks.next_task(CFG, gh, env=env)
        write_draft(number=n)
        report = write_report(tmp_path, name=f"r{n}.md")
        tasks.mark_done(CFG, "o/c", n, str(report), suggested_labels=list(suggested), env=HOLD)
    return gh


def rec(n=2):
    return tasks.Store.load()[1]["issues"][f"o/c#{n}"]


@pytest.fixture
def broker(monkeypatch):
    from spare_change import cli

    monkeypatch.setenv("SPARE_CHANGE_ROLE", "broker")
    monkeypatch.setattr(cli, "_load", lambda: CFG)


@pytest.fixture
def post_spy(monkeypatch):
    """Wraps post.post (the `task post` path) with a fake gh; records each call."""
    real = post.post
    gh = FakePostGh()
    calls: list[tuple[str, int]] = []

    def spy(cfg, repo, number, runner=None, env=None):
        calls.append((repo, number))
        gh.number = number  # the fake answers the calls for this issue
        return real(cfg, repo, number, runner=gh, env={})

    monkeypatch.setattr(post, "post", spy)
    spy.calls = calls
    spy.gh = gh
    return spy


# --- list / show -------------------------------------------------------------------------


def test_list_shows_held_drafts_with_checks(tmp_path, fixed_clock):
    hold(tmp_path, 2, 3)
    write_draft(number=3, body=NO_PLAN)
    items = review.held_items(CFG)
    assert [(i.ref, i.ready, i.problems) for i in items] == [
        ("o/c#2", "yes", []),
        ("o/c#3", "yes", ["missing sections: Plan"]),
    ]
    assert items[0].words == tasks.comment_words(TAGGED)
    lines = review_view.format_list(items, fixed_clock.t + 2 * DAY, show_all=True)
    assert lines[0].split() == ["#", "AGE", "WORDS", "CHECK", "READY", "TITLE"]
    assert lines[1].split() == ["o/c", "1", "ready,", "1", "need", "work"]
    assert lines[2].split() == ["#2", "2d", str(items[0].words), "ok", "yes", "Issue", "2"]
    assert lines[3].split()[:6] == ["#3", "2d", str(items[1].words), "x", "sections", "yes"]
    assert lines[4].strip() == "- missing sections: Plan"


def test_list_filters_and_skips_non_held(tmp_path, run_cli, broker, monkeypatch):
    monkeypatch.setenv("COLUMNS", "100")
    hold(tmp_path, 2, 3)
    review.reject(CFG, "o/c", 3, "duplicate of #2")
    assert [i.number for i in review.held_items(CFG, "o/c")] == [2]
    assert review.held_items(CFG, "o/t") == []
    with pytest.raises(review.ReviewError, match="not in the config"):
        review.held_items(CFG, "o/nope")
    rc, out, _ = run_cli("review", "list")
    assert rc == 0
    assert "#2 " in out and "#3" not in out
    assert " 0m " in out
    rc, out, _ = run_cli("review", "list", "--repo", "o/t")
    assert (rc, out) == (0, "no held drafts\n")


def test_report_only_issues_are_not_inbox_rows(tmp_path, run_cli, broker, monkeypatch):
    """A held issue of a triage-mode repo has a report and no draft: it is
    counted on one dim line, not listed as a broken draft."""
    monkeypatch.setenv("COLUMNS", "100")
    hold(tmp_path, 2)
    gh = FakeGh({"o/t": [issue(5), issue(6)]})
    for n in (5, 6):
        tasks.next_task(CFG, gh, env={**HOLD, "SPARE_CHANGE_ONE_ISSUE": f"o/t#{n}"})
        tasks.mark_done(CFG, "o/t", n, str(write_report(tmp_path, name=f"t{n}.md")), env=HOLD)
    assert tasks.Store.load()[1]["issues"]["o/t#5"]["status"] == "held"
    assert [i.ref for i in review.held_items(CFG)] == ["o/c#2"]
    items, reports = review.inbox(CFG)
    assert ([i.ref for i in items], reports) == (["o/c#2"], {"o/t": 2})
    rc, out, _ = run_cli("review", "list", "--all")
    assert rc == 0
    assert "cannot be read" not in out and "#5" not in out
    assert "o/t  2 reports (triage mode, nothing to post) -> make triage-report" in out
    assert "1 report-only" not in out and "2 report-only" in out
    rc, out, _ = run_cli("review", "list", "--repo", "o/t")
    assert out.splitlines()[0].startswith("o/t  2 reports")
    assert review.export_tar(CFG, io.BytesIO(), 0) == ["o__c/2.comment.md", "o__c/2.report.md"]


@pytest.mark.parametrize(
    "line,want",
    [
        ("S / low / none / ready: yes", "yes"),
        ("M / medium / #4 / ready for agent: No, once #4 lands", "no"),
        ("L / high / none / **ready:** yes", "yes"),
        ("S / low / none", "?"),
    ],
)
def test_ready_value(line, want):
    assert review.ready_value(f"**Size / risk / deps / ready:** {line}\n") == want


def test_age_units():
    since = "2026-12-05T12:00:00Z"
    base = 1796472000.0  # 2026-12-05T12:00:00Z
    assert [review.age(since, base + s) for s in (59, 600, 7200, 3 * DAY)] == [
        "0m",
        "10m",
        "2h",
        "3d",
    ]
    assert review.age("", base) == "?"


def test_show_prints_draft_and_report(tmp_path, run_cli, monkeypatch):
    from spare_change import cli

    hold(tmp_path, 2)
    monkeypatch.setattr(cli, "_load", lambda: CFG)
    rc, out, err = run_cli("review", "show", "o/c", "2")
    assert rc == 0 and out == TAGGED
    assert "o/c#2 (held): Issue 2" in err
    rc, out, _ = run_cli("review", "show", "o/c", "2", "--report")
    assert rc == 0 and out.startswith(TAGGED)
    assert f"----- report: {tmp_path / 'r2.md'} -----" in out
    assert "## Problem" in out
    rc, _, err = run_cli("review", "show", "o/c", "9")
    assert rc == 2 and "no triage record" in err


# --- approve -------------------------------------------------------------------------------


def test_approve_posts_once_per_issue_and_records(tmp_path, post_spy, events_lines):
    hold(tmp_path, 2, 3)
    out = review.approve(CFG, "o/c", [2, 3])
    assert post_spy.calls == [("o/c", 2), ("o/c", 3)]
    assert [(a.number, a.error, a.forced) for a in out] == [(2, None, False), (3, None, False)]
    assert [a.result["url"] for a in out] == [
        "https://github.com/o/c/issues/2#issuecomment-99",
        "https://github.com/o/c/issues/3#issuecomment-99",
    ]
    for n in (2, 3):
        r = rec(n)
        assert r["status"] == "done" and r["posted_by"] == "owner"
        assert r["approved_at"] == "2026-12-05T12:00:00Z" and r["approved_forced"] is False
        assert r["review_history"][-1]["action"] == "approved"
    approved = [e for e in events_lines() if e["type"] == "review.approved"]
    assert [(e["source"], e["data"]["number"], e["data"]["forced"]) for e in approved] == [
        ("owner", 2, False),
        ("owner", 3, False),
    ]
    # Already posted: nothing is held any more, so nothing posts again.
    again = review.approve(CFG, "o/c", [2])
    assert "no held draft (status: done)" in again[0].error
    assert len(post_spy.calls) == 2


def test_approve_refuses_failing_draft_unless_forced(tmp_path, post_spy, events_lines):
    hold(tmp_path, 2, 3)
    write_draft(number=3, body=NO_PLAN)
    out = review.approve(CFG, "o/c", [3, 2])
    assert "fails check-comment" in out[0].error and "missing sections: Plan" in out[0].error
    assert out[1].error is None
    assert post_spy.calls == [("o/c", 2)]
    assert rec(3)["status"] == "held"
    forced = review.approve(CFG, "o/c", [3], force=True)
    assert (forced[0].error, forced[0].forced) == (None, True)
    assert post_spy.calls == [("o/c", 2), ("o/c", 3)]
    assert rec(3)["approved_forced"] is True
    data = [e["data"] for e in events_lines() if e["type"] == "review.approved"]
    assert [(d["number"], d["forced"]) for d in data] == [(2, False), (3, True)]


def test_approve_cli_is_broker_only(tmp_path, run_cli, monkeypatch, post_spy):
    from spare_change import cli

    hold(tmp_path, 2, 3)
    write_draft(number=3, body=NO_PLAN)
    monkeypatch.setattr(cli, "_load", lambda: CFG)
    rc, _, err = run_cli("review", "approve", "o/c", "2")
    assert rc == 2 and "broker container" in err
    assert post_spy.calls == []
    monkeypatch.setenv("SPARE_CHANGE_ROLE", "broker")
    rc, out, err = run_cli("review", "approve", "o/c", "2", "3")
    assert rc == 2
    assert "comment (created): https://github.com/o/c/issues/2#issuecomment-99" in out
    assert "o/c#3: draft fails check-comment" in err
    rc, out, _ = run_cli("review", "approve", "o/c", "3", "--force")
    assert rc == 0 and "posted with --force" in out
    assert post_spy.calls == [("o/c", 2), ("o/c", 3)]


# --- reject --------------------------------------------------------------------------------


def test_reject_records_and_task_next_skips_until_retriage(tmp_path, events_lines):
    gh = hold(tmp_path, 2)
    r = review.reject(CFG, "o/c", 2, "  wrong   diagnosis ")
    assert (r["status"], r["rejected_reason"]) == ("rejected", "wrong diagnosis")
    assert r["review_history"] == [
        {
            "action": "rejected",
            "at": "2026-12-05T12:00:00Z",
            "reason": "wrong diagnosis",
            "from_status": "held",
        }
    ]
    assert tasks.comment_path("o/c", 2).read_text() == TAGGED
    rejected = [e for e in events_lines() if e["type"] == "review.rejected"]
    assert [(e["source"], e["data"]) for e in rejected] == [
        ("owner", {"repo": "o/c", "number": 2, "reason": "wrong diagnosis"})
    ]
    assert not [e for e in events_lines() if e["type"].startswith("issue.")]
    # Skipped even after the issue changes on GitHub, in both selection paths.
    gh.issues["o/c"] = [issue(2, updated="2026-12-05T00:00:00Z")]
    assert tasks.next_task(CFG, gh) is None
    assert tasks.next_task(CFG, gh, env={"SPARE_CHANGE_ONE_ISSUE": "o/c#2"}) is None
    with pytest.raises(review.ReviewError, match="not held"):
        review.reject(CFG, "o/c", 2, "again")
    assert tasks.retriage(CFG, "o/c", [2])["queued"] == [2]
    assert rec()["history"][-1]["status"] == "rejected"
    assert tasks.next_task(CFG, gh)["number"] == 2


def test_reject_needs_reason_and_cli_is_broker_only(tmp_path, run_cli, monkeypatch):
    from spare_change import cli

    hold(tmp_path, 2)
    with pytest.raises(review.ReviewError, match="reason is required"):
        review.reject(CFG, "o/c", 2, "  ")
    monkeypatch.setattr(cli, "_load", lambda: CFG)
    rc, _, err = run_cli("review", "reject", "o/c", "2", "--reason", "no")
    assert rc == 2 and "broker container" in err
    monkeypatch.setenv("SPARE_CHANGE_ROLE", "broker")
    rc, out, _ = run_cli("review", "reject", "o/c", "2", "--reason", "out of scope")
    assert rc == 0 and "rejected" in out
    assert rec()["status"] == "rejected"


# --- export / import -----------------------------------------------------------------------


EDITED = TAGGED.replace("the parser drops trailing whitespace", "the parser drops all whitespace")


def test_export_import_dir_round_trip(tmp_path, run_cli, broker, events_lines):
    hold(tmp_path, 2, 3)
    out_dir = tmp_path / "edit"
    rc, _, err = run_cli("review", "export", str(out_dir))
    assert rc == 0 and "exported 2 draft(s)" in err
    assert sorted(p.relative_to(out_dir).as_posix() for p in out_dir.rglob("*.md")) == [
        "o__c/2.comment.md",
        "o__c/2.report.md",
        "o__c/3.comment.md",
        "o__c/3.report.md",
    ]
    assert (out_dir / "o__c/2.comment.md").read_text() == TAGGED
    # A second export refuses to overwrite the owner's files.
    rc, _, err = run_cli("review", "export", str(out_dir))
    assert rc == 2 and "refusing to overwrite" in err

    (out_dir / "o__c/2.comment.md").write_text(EDITED)
    rc, out, _ = run_cli("review", "import", str(out_dir))
    assert rc == 0
    assert "imported: o__c/2.comment.md" in out and "unchanged: o__c/3.comment.md" in out
    draft = tasks.comment_path("o/c", 2)
    assert draft.read_text() == EDITED
    hist = rec(2)["review_history"]
    assert [h["action"] for h in hist] == ["imported"]
    archived = hist[0]["comment_path_archived"]
    assert archived == str(draft.parent / "history" / "2-20261205T120000Z.comment.md")
    assert (draft.parent / "history" / "2-20261205T120000Z.comment.md").read_text() == TAGGED
    assert "review_history" not in rec(3)
    imported = [e for e in events_lines() if e["type"] == "review.imported"]
    assert [(e["source"], e["data"]["number"]) for e in imported] == [("owner", 2)]
    # The edited draft is what approve posts; status is still held.
    assert rec(2)["status"] == "held"
    # A second edit in the same second keeps both earlier drafts.
    (out_dir / "o__c/2.comment.md").write_text(EDITED + "\n")
    assert run_cli("review", "import", str(out_dir))[0] == 0
    assert len(list((draft.parent / "history").glob("2-*.comment.md"))) == 2


def test_export_import_tar_round_trip(tmp_path, fixed_clock):
    hold(tmp_path, 2)
    buf = io.BytesIO()
    names = review.export_tar(CFG, buf, fixed_clock.t, "o/c")
    assert names == ["o__c/2.comment.md", "o__c/2.report.md"]
    buf.seek(0)
    files = review.read_tar(buf)
    assert files == {"o__c/2.comment.md": TAGGED}
    # Edited on the host and packed again by `tar -c -C DIR .` (./ prefix).
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        data = EDITED.encode()
        info = tarfile.TarInfo("./o__c/2.comment.md")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    out.seek(0)
    res = review.import_drafts(CFG, review.read_tar(out))
    assert res.imported == ["o__c/2.comment.md"]
    assert tasks.comment_path("o/c", 2).read_text() == EDITED


def test_import_refuses_file_without_marker(tmp_path):
    hold(tmp_path, 2, 3)
    files = {
        "o__c/2.comment.md": EDITED,
        "o__c/3.comment.md": EDITED.replace(TRIAGE_MARKER, ""),
    }
    with pytest.raises(review.ReviewError, match="nothing imported") as exc:
        review.import_drafts(CFG, files)
    assert f"o__c/3.comment.md: the marker {TRIAGE_MARKER} is missing" in str(exc.value)
    # All or nothing: the valid file was not imported either.
    assert tasks.comment_path("o/c", 2).read_text() == TAGGED
    assert "review_history" not in rec(2)


def test_import_refuses_draft_failing_check_comment(tmp_path, run_cli, broker, events_lines):
    hold(tmp_path, 2)
    src = tmp_path / "edit" / "o__c"
    src.mkdir(parents=True)
    (src / "2.comment.md").write_text(NO_PLAN)
    rc, out, err = run_cli("review", "import", str(src.parent))
    assert rc == 1 and out == ""
    assert "o__c/2.comment.md: missing sections: Plan" in err
    assert tasks.comment_path("o/c", 2).read_text() == TAGGED
    assert not [e for e in events_lines() if e["type"] == "review.imported"]


@pytest.mark.parametrize(
    "name,why",
    [
        ("o__x/2.comment.md", "no repo in the config has the slug o__x"),
        ("o__c/7.comment.md", "o/c#7 is not held (status: none)"),
        ("2.comment.md", "expected <owner>__<repo>/<N>.comment.md"),
    ],
)
def test_import_refuses_unknown_targets(tmp_path, name, why):
    hold(tmp_path, 2)
    with pytest.raises(review.ReviewError, match="nothing imported") as exc:
        review.import_drafts(CFG, {name: EDITED})
    assert why in str(exc.value)


def test_import_refuses_rejected_and_empty(tmp_path):
    hold(tmp_path, 2)
    with pytest.raises(review.ReviewError, match="no <owner>__<repo>"):
        review.import_drafts(CFG, {})
    review.reject(CFG, "o/c", 2, "no")
    with pytest.raises(review.ReviewError, match="not held \\(status: rejected\\)"):
        review.import_drafts(CFG, {"o__c/2.comment.md": EDITED})


def test_read_tar_refuses_links_and_dir_refuses_symlinks(tmp_path):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo("o__c/2.comment.md")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tar.addfile(info)
    buf.seek(0)
    with pytest.raises(review.ReviewError, match="not a regular file"):
        review.read_tar(buf)
    src = tmp_path / "edit" / "o__c"
    src.mkdir(parents=True)
    (src / "2.comment.md").symlink_to(tmp_path / "elsewhere.md")
    with pytest.raises(review.ReviewError, match="not a regular file"):
        review.read_dir(tmp_path / "edit")


def test_import_cli_is_broker_only(tmp_path, run_cli, monkeypatch):
    from spare_change import cli

    monkeypatch.setattr(cli, "_load", lambda: CFG)
    rc, _, err = run_cli("review", "import", str(tmp_path))
    assert rc == 2 and "broker container" in err
