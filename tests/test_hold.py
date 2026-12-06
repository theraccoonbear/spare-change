"""Hold mode and one-issue runs: task next/done in hold mode, agent create
arguments, and `task post` (the owner's step) against a fake gh."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from spare_change import agent, guard, post, tasks
from spare_change.config import ConfigError, parse_config
from spare_change.guard import REAL, TRIAGE_MARKER
from test_tasks import GROOMED_SECTIONS, FakeGh, issue, write_report

# Broker, guard and task code stamps events and dates with the entry-point
# clock (spare_change.clock.now); a fixed time is injected for every test.
pytestmark = pytest.mark.usefixtures("fixed_clock")

HOLD = {"SPARE_CHANGE_HOLD_WRITES": "1"}
ONE = {"SPARE_CHANGE_ONE_ISSUE": "o/c#2"}

REPOS = [
    {"name": "o/c", "mode": "comment", "priority": 1},
    {"name": "o/t", "mode": "triage", "max_mode": "triage", "priority": 2},
]
# Most tests here predate the attribution label and switch it off; the
# attribution tests use ATTR, which keeps the default.
CFG = parse_config({"autonomy": {"mode": "comment", "attribution_label": ""}, "repos": REPOS})
ATTR = parse_config({"autonomy": {"mode": "comment"}, "repos": REPOS})

# Everything after the header: valid grooming sections, so `task done` accepts it.
REST = f"- **Type:** bug\n\n{GROOMED_SECTIONS}"
TAGGED = f"{TRIAGE_MARKER}\n{post.BOT_TAG}\n\n{REST}"
# The header held drafts were rendered with before the bot tag (as in the files).
OLD_HEADER = (
    "**Automated triage** by the repo owner's Spare Change agent. The owner reviews\n"
    "it; it may be wrong.\n"
)
OLD = f"{TRIAGE_MARKER}\n{OLD_HEADER}\n{REST}"
# The bot tag drafts carried before comments were called grooming.
TRIAGE_TAG = (
    "\N{ROBOT FACE} **Automated triage** by the repo owner's Spare Change agent."
    " The owner reviews it; it may be wrong."
)
OLD_TRIAGE = f"{TRIAGE_MARKER}\n{TRIAGE_TAG}\n\n{REST}"
BARE = f"{TRIAGE_MARKER}\n{REST}"


def write_draft(repo="o/c", number=2, body=None):
    path = tasks.comment_path(repo, number)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body if body is not None else TAGGED)
    return path


# --- task next / done -------------------------------------------------------------


def test_one_issue_returns_only_that_issue(events_lines):
    gh = FakeGh({"o/c": [issue(1), issue(2), issue(3)], "o/t": [issue(1)]})
    t = tasks.next_task(CFG, gh, env=ONE)
    assert (t["repo"], t["number"], t["one_issue"]) == ("o/c", 2, True)
    assert t["resumed"] is False
    # Only the named repo is listed.
    assert {c[c.index("-R") + 1] for c in gh.calls} == {"o/c"}
    again = tasks.next_task(CFG, gh, env=ONE)
    assert (again["number"], again["resumed"]) == (2, True)
    picked = [e for e in events_lines() if e["type"] == "task.picked"]
    assert picked[0]["data"]["one_issue"] is True


def test_one_issue_replaces_other_current_with_warning():
    gh = FakeGh({"o/c": [issue(1), issue(2)]})
    assert tasks.next_task(CFG, gh)["number"] == 1
    warnings = []
    t = tasks.next_task(CFG, gh, warn=warnings.append, env=ONE)
    assert t["number"] == 2
    assert "replacing the current task o/c#1" in warnings[0]


def test_one_issue_closed_or_unknown():
    gh = FakeGh({"o/c": [issue(1)]})
    warnings = []
    assert tasks.next_task(CFG, gh, warn=warnings.append, env=ONE) is None
    assert "not an open issue" in warnings[0]
    with pytest.raises(tasks.TaskError, match="not in the config"):
        tasks.next_task(CFG, gh, env={"SPARE_CHANGE_ONE_ISSUE": "o/nope#1"})
    with pytest.raises(tasks.TaskError, match="OWNER/REPO#N"):
        tasks.next_task(CFG, gh, env={"SPARE_CHANGE_ONE_ISSUE": "o/c 2"})


def test_hold_payload_drafts_but_does_not_comment():
    gh = FakeGh({"o/c": [issue(2)]})
    t = tasks.next_task(CFG, gh, env={**HOLD, **ONE})
    assert t["may_comment"] is False
    assert t["draft_comment"] is True
    assert t["hold_writes"] is True
    tasks.Store.load()[0].save({"current": None, "issues": {}})
    normal = tasks.next_task(CFG, gh)
    assert (normal["may_comment"], normal["draft_comment"], normal["hold_writes"]) == (
        True,
        True,
        False,
    )


def test_hold_triage_repo_has_no_draft():
    gh = FakeGh({"o/t": [issue(5)]})
    t = tasks.next_task(CFG, gh, env={**HOLD, "SPARE_CHANGE_ONE_ISSUE": "o/t#5"})
    assert (t["may_comment"], t["draft_comment"]) == (False, False)


def test_hold_done_records_held_then_one_issue_is_finished(tmp_path, events_lines):
    gh = FakeGh({"o/c": [issue(2)]})
    env = {**HOLD, **ONE}
    tasks.next_task(CFG, gh, env=env)
    draft = write_draft()
    rec = tasks.mark_done(
        CFG, "o/c", 2, str(write_report(tmp_path)), suggested_labels=["bug", " docs "], env=env
    )
    assert rec["status"] == "held"
    assert rec["suggested_labels"] == ["bug", "docs"]
    assert rec["comment_path"] == str(draft)
    assert rec["commented"] is False
    done = [e for e in events_lines() if e["type"] == "task.done"]
    assert done[0]["data"]["status"] == "held"
    assert not [e for e in events_lines() if e["type"].startswith("issue.")]
    # One-issue run is over; a regular run skips the held issue too.
    assert tasks.next_task(CFG, gh, env=env) is None
    assert tasks.next_task(CFG, gh) is None
    assert {r["repo"]: r["held"] for r in tasks.progress(CFG)} == {"o/c": 1, "o/t": 0}


def test_hold_done_needs_draft(tmp_path):
    gh = FakeGh({"o/c": [issue(2)]})
    tasks.next_task(CFG, gh, env={**HOLD, **ONE})
    with pytest.raises(tasks.TaskError, match="needs its comment draft"):
        tasks.mark_done(CFG, "o/c", 2, str(write_report(tmp_path)), env=HOLD)
    write_draft(body="no marker")
    with pytest.raises(tasks.TaskError, match="needs its comment draft"):
        tasks.mark_done(CFG, "o/c", 2, str(write_report(tmp_path)), env=HOLD)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"comment_url": "https://github.com/o/c/issues/2#issuecomment-1"},
        {"labels": ["bug"]},
        {"closed_as": "not-planned"},
    ],
)
def test_hold_done_rejects_write_flags(tmp_path, kwargs):
    gh = FakeGh({"o/c": [issue(2)]})
    tasks.next_task(CFG, gh, env={**HOLD, **ONE})
    write_draft()
    with pytest.raises(tasks.TaskError, match="held for owner review"):
        tasks.mark_done(CFG, "o/c", 2, str(write_report(tmp_path)), env=HOLD, **kwargs)


def test_cli_done_in_hold_mode(make_config, run_cli, monkeypatch, tmp_path):
    make_config(autonomy={"mode": "comment"}, repos=[{"name": "o/c", "mode": "comment"}])
    monkeypatch.setenv("SPARE_CHANGE_HOLD_WRITES", "1")
    monkeypatch.setenv("SPARE_CHANGE_ONE_ISSUE", "o/c#2")
    monkeypatch.setattr(tasks, "default_runner", FakeGh({"o/c": [issue(2)]}))
    rc, out, _ = run_cli("task", "next")
    assert rc == 0 and json.loads(out)["draft_comment"] is True
    write_draft()
    report = str(write_report(tmp_path))
    rc, out, err = run_cli(
        "task", "done", "--repo", "o/c", "--issue", "2", "--report", report,
        "--suggested-labels", "bug,docs",
    )  # fmt: skip
    assert rc == 0, err
    assert "(held)" in out
    assert "one-issue run complete" in out
    rc, out, _ = run_cli("task", "next")
    assert (rc, out) == (0, "")


# --- agent create -------------------------------------------------------------------


def test_create_args_one_issue_hold_model():
    env = {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-x", "GH_TOKEN": "github_pat_y"}
    args = agent.create_args(CFG, env, "sc-first", "o/c#2", True, "opus")
    joined = " ".join(args)
    assert args[0] == "sc-first"
    assert "sk-ant" not in joined and "github_pat_" not in joined
    assert "--env SPARE_CHANGE_HOLD_WRITES=1" in joined
    assert "--env SPARE_CHANGE_ONE_ISSUE=o/c#2" in joined
    message = args[args.index("--message") + 1]
    assert "o/c#2" in message
    assert "held" in message and "Never run `spare-change task post`" in message
    assert "reply that you are finished and wait" in message
    assert args[-3:] == ["--", "--model", "opus"]


def test_create_args_default_has_no_hold():
    args = agent.create_args(CFG, {})
    joined = " ".join(args)
    assert "SPARE_CHANGE_HOLD_WRITES" not in joined
    assert "SPARE_CHANGE_ONE_ISSUE" not in joined
    assert args[-3:] == ["--", "--model", CFG.method.model]


def test_create_validates_one_issue(make_config, run_cli, monkeypatch, mngr_record):
    make_config(repos=[{"name": "o/c"}])
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "x")
    rc, _, err = run_cli("agent", "create", "--name", "a", "--one-issue", "o/nope#1", "--hold")
    assert rc == 2 and "not in the config" in err
    rc, _, err = run_cli("agent", "create", "--one-issue", "o/c")
    assert rc == 2 and "OWNER/REPO#N" in err
    assert not mngr_record.exists()


# --- task post ------------------------------------------------------------------------


# The jq filter `task post` uses to find its earlier marked comment.
EARLIER_JQ = (
    '.[] | select(.body | contains("<!-- spare-change:triage v"))'
    " | {id, html_url, login: .user.login}"
)


class FakePostGh:
    """Answers every gh call that `task post` and the guard make.

    Each call must match one of the exact argv shapes below (flag names,
    their case and order, and the values); anything else fails the test, so
    a wrong or misspelled flag cannot pass unnoticed. `fail` maps a call kind
    (see _kind) to (exit code, stdout, stderr).
    """

    def __init__(
        self,
        earlier=None,
        labels=("bug", "Docs", "agent-ok"),
        login="me",
        url=True,
        on_issue=(),
        create_fails=False,
        repo="o/c",
        number=2,
        fail=None,
        earlier_out=None,
    ):
        self.earlier = earlier
        self.labels = list(labels)
        self.create_fails = create_fails
        self.bodies: list[str] = []
        self.on_issue = list(on_issue)
        self.login = login
        self.url = url
        self.repo, self.number = repo, number
        self.fail = fail or {}
        self.earlier_out = earlier_out
        self.calls: list[list[str]] = []

    def _kind(self, a: list[str]) -> str:
        r, n = self.repo, str(self.number)
        cid = str((self.earlier or {}).get("id", 7))
        exact = {
            ("api", "user", "--jq", ".login"): "login",
            ("api", f"repos/{r}/issues/{n}/comments", "--paginate", "--jq", EARLIER_JQ): "earlier",
            ("api", f"repos/{r}/issues/{n}"): "is_issue",
            ("api", f"repos/{r}/issues/comments/{cid}"): "comment_lookup",
            ("label", "list", "-R", r, "--limit", "500", "--json", "name"): "label list",
            ("issue", "view", n, "-R", r, "--json", "labels"): "issue labels",
            ("issue", "view", n, "-R", r, "--json", "updatedAt"): "updated_at",
            (
                "label", "create", "spare-change", "-R", r, "--color", "ededed",
                "--description", "Triaged by the Spare Change agent",
            ): "label create",
        }  # fmt: skip
        if tuple(a) in exact:
            return exact[tuple(a)]
        if len(a) == 7 and a[:6] == ["issue", "comment", n, "-R", r, "--body-file"]:
            return "issue comment"
        if len(a) == 7 and a[:6] == ["issue", "edit", n, "-R", r, "--add-label"]:
            return "issue edit"
        patch = ["api", "-X", "PATCH", f"repos/{r}/issues/comments/{cid}", "-F"]
        tail = ["--jq", ".html_url"]
        if len(a) == 8 and a[:5] == patch and a[5].startswith("body=@") and a[6:] == tail:
            return "patch"
        raise AssertionError(f"unexpected gh call {a}")

    def __call__(self, argv):
        assert argv[0] == REAL["gh"]
        a = argv[1:]
        self.calls.append(a)
        kind = self._kind(a)
        if kind in self.fail:
            rc, out, err = self.fail[kind]
            return subprocess.CompletedProcess(argv, rc, out, err)
        # Keep what each comment write would post (the file may be temporary).
        if kind == "issue comment":
            self.bodies.append(Path(a[6]).read_text(encoding="utf-8"))
        elif kind == "patch":
            self.bodies.append(Path(a[5][len("body=@") :]).read_text(encoding="utf-8"))
        r, n = self.repo, self.number
        out = ""
        if kind == "login":
            out = self.login + "\n"
        elif kind == "earlier":
            if self.earlier_out is not None:
                out = self.earlier_out
            else:
                items = [self.earlier] if self.earlier else []
                out = "".join(json.dumps(i) + "\n" for i in items)
        elif kind == "comment_lookup":
            out = json.dumps(
                {
                    "user": {"login": self.login},
                    "body": TRIAGE_MARKER,
                    "html_url": f"https://github.com/{r}/issues/{n}#issuecomment-7",
                }
            )
        elif kind == "patch":
            out = f"https://github.com/{r}/issues/{n}#issuecomment-7\n"
        elif kind == "is_issue":
            out = json.dumps({"number": n})
        elif kind == "issue comment":
            out = f"https://github.com/{r}/issues/{n}#issuecomment-99\n" if self.url else ""
        elif kind == "label create":
            if self.create_fails:
                return subprocess.CompletedProcess(argv, 1, "", "HTTP 403\n")
            self.labels.append(a[2])
        elif kind == "label list":
            out = json.dumps([{"name": x} for x in self.labels])
        elif kind == "issue edit":
            out = f"https://github.com/{r}/issues/{n}\n"
        elif kind == "issue labels":
            out = json.dumps({"labels": [{"name": x} for x in self.on_issue]})
        elif kind == "updated_at":
            out = json.dumps({"updatedAt": "2026-12-06T00:00:00Z"})
        return subprocess.CompletedProcess(argv, 0, out, "")

    def writes(self):
        return [
            c
            for c in self.calls
            if c[:2] in (["issue", "comment"], ["issue", "edit"], ["label", "create"])
            or "PATCH" in c
        ]


def held(tmp_path, suggested=("bug", "docs", "missing", "agent-ok"), body=None):
    gh = FakeGh({"o/c": [issue(2)]})
    tasks.next_task(CFG, gh, env={**HOLD, **ONE})
    write_draft(body=body)
    tasks.mark_done(
        CFG, "o/c", 2, str(write_report(tmp_path)), suggested_labels=list(suggested), env=HOLD
    )


def test_post_creates_comment_and_adds_existing_labels(tmp_path, events_lines):
    held(tmp_path)
    gh = FakePostGh()
    res = post.post(CFG, "o/c", 2, runner=gh, env={})
    assert res["action"] == "created"
    assert res["url"] == "https://github.com/o/c/issues/2#issuecomment-99"
    assert res["labels"] == ["bug", "Docs"]
    assert res["labels_skipped"] == ["missing", "agent-ok"]
    draft = str(tasks.comment_path("o/c", 2))
    assert gh.writes() == [
        ["issue", "comment", "2", "-R", "o/c", "--body-file", draft],
        ["issue", "edit", "2", "-R", "o/c", "--add-label", "bug,Docs"],
    ]
    assert not [c for c in gh.calls if c[:2] == ["label", "create"]]
    rec = tasks.Store.load()[1]["issues"]["o/c#2"]
    assert rec["status"] == "done"
    assert rec["comment_url"] == res["url"]
    assert rec["labels"] == ["bug", "Docs"]
    assert rec["posted_by"] == "owner"
    assert rec["updated_at_after"] == "2026-12-06T00:00:00Z"
    types = [(e["type"], e["source"]) for e in events_lines()]
    assert ("issue.commented", "owner") in types
    assert ("issue.labeled", "owner") in types
    assert ("task.posted", "owner") in types
    with pytest.raises(post.PostError, match="no held draft"):
        post.post(CFG, "o/c", 2, runner=gh, env={})


def test_post_skips_labels_already_on_the_issue(tmp_path, events_lines):
    held(tmp_path)
    gh = FakePostGh(on_issue=("BUG",))
    res = post.post(CFG, "o/c", 2, runner=gh, env={})
    assert res["labels"] == ["Docs"]
    assert res["labels_already_present"] == ["bug"]
    assert res["labels_skipped"] == ["missing", "agent-ok"]
    assert gh.writes()[-1] == ["issue", "edit", "2", "-R", "o/c", "--add-label", "Docs"]
    rec = tasks.Store.load()[1]["issues"]["o/c#2"]
    assert rec["labels"] == ["Docs"]
    assert rec["labels_already_present"] == ["bug"]
    labeled = [e for e in events_lines() if e["type"] == "issue.labeled"]
    assert labeled[-1]["data"]["labels"] == ["Docs"]
    posted = [e for e in events_lines() if e["type"] == "task.posted"][-1]["data"]
    assert posted["labels"] == ["Docs"] and posted["labels_already_present"] == ["bug"]


def test_post_all_labels_present_adds_nothing(tmp_path, events_lines):
    held(tmp_path, suggested=("bug", "docs"))
    gh = FakePostGh(on_issue=("bug", "docs"))
    res = post.post(CFG, "o/c", 2, runner=gh, env={})
    assert res["labels"] == [] and res["labels_already_present"] == ["bug", "Docs"]
    assert not [c for c in gh.writes() if c[:2] == ["issue", "edit"]]
    assert not [e for e in events_lines() if e["type"] == "issue.labeled"]


def test_cli_post_prints_labels_already_present(tmp_path, monkeypatch, capsys):
    from spare_change import cli

    held(tmp_path)
    monkeypatch.setenv("SPARE_CHANGE_ROLE", "broker")
    monkeypatch.setattr(cli, "_load", lambda: CFG)
    real_post = post.post
    monkeypatch.setattr(
        post, "post", lambda cfg, r, n: real_post(cfg, r, n, runner=FakePostGh(on_issue=("bug",)))
    )
    assert cli.main(["task", "post", "--repo", "o/c", "--issue", "2"]) == 0
    out = capsys.readouterr().out
    assert "labels added: Docs" in out
    assert "labels already present: bug" in out


def test_post_updates_earlier_marked_comment(tmp_path):
    held(tmp_path, suggested=())
    earlier = {"id": 7, "html_url": "https://github.com/o/c/issues/2#issuecomment-7", "login": "me"}
    gh = FakePostGh(earlier=earlier)
    res = post.post(CFG, "o/c", 2, runner=gh, env={})
    assert res["action"] == "updated"
    assert res["url"].endswith("#issuecomment-7")
    patch = gh.writes()
    assert len(patch) == 1 and patch[0][:4] == ["api", "-X", "PATCH", "repos/o/c/issues/comments/7"]
    assert not [c for c in gh.calls if c[:2] == ["issue", "comment"]]


def test_post_ignores_marked_comment_by_someone_else(tmp_path):
    held(tmp_path, suggested=())
    earlier = {"id": 7, "html_url": "x", "login": "someone"}
    gh = FakePostGh(earlier=earlier)
    assert post.post(CFG, "o/c", 2, runner=gh, env={})["action"] == "created"


def test_post_refuses_in_hold_mode(tmp_path):
    held(tmp_path)
    gh = FakePostGh()
    with pytest.raises(post.PostError, match="owner's action"):
        post.post(CFG, "o/c", 2, runner=gh, env=HOLD)
    assert gh.calls == []


def test_post_goes_through_guard(tmp_path, monkeypatch, events_lines):
    held(tmp_path)
    gh = FakePostGh()
    real_eval = guard.evaluate

    def deny_comment(tool, args, ctx):
        if args[:2] == ["issue", "comment"]:
            return guard.Verdict(False, "test denial", "comment", "o/c")
        return real_eval(tool, args, ctx)

    monkeypatch.setattr(guard, "evaluate", deny_comment)
    with pytest.raises(post.PostError, match="guard denied gh issue comment: test denial"):
        post.post(CFG, "o/c", 2, runner=gh, env={})
    assert gh.writes() == []
    assert any(e["type"] == "guard.denied" for e in events_lines())
    assert tasks.Store.load()[1]["issues"]["o/c#2"]["status"] == "held"


def test_post_without_url_records_comment(tmp_path):
    held(tmp_path, suggested=())
    gh = FakePostGh(url=False)
    with pytest.raises(post.PostError, match="no comment URL"):
        post.post(CFG, "o/c", 2, runner=gh, env={})
    rec = tasks.Store.load()[1]["issues"]["o/c#2"]
    assert rec["commented"] is True and rec["status"] == "held"


def test_post_triage_repo_refused(tmp_path):
    with pytest.raises(post.PostError, match="posting needs comment"):
        post.post(CFG, "o/t", 5, runner=FakePostGh(), env={})


def test_fake_post_gh_rejects_unknown_flags():
    """The fake fails on any argv it does not know, including flag case."""
    gh = FakePostGh()
    for bad in (
        ["label", "list", "-r", "o/c", "--limit", "500", "--json", "name"],
        ["issue", "view", "2", "-R", "o/c", "--JSON", "labels"],
        ["api", "user", "--JQ", ".login"],
        ["issue", "comment", "2", "-R", "o/c", "--body", "x"],
    ):
        with pytest.raises(AssertionError, match="unexpected gh call"):
            gh([REAL["gh"], *bad])


def test_post_repo_not_in_config():
    gh = FakePostGh()
    with pytest.raises(post.PostError) as exc:
        post.post(CFG, "o/nope", 2, runner=gh, env={})
    assert str(exc.value) == "repo o/nope is not in the config"
    assert gh.calls == []


@pytest.mark.parametrize("status", [None, "done", "pending"])
def test_post_needs_a_held_draft(tmp_path, status):
    if status:
        held(tmp_path, suggested=())
        store, data = tasks.Store.load()
        data["issues"]["o/c#2"]["status"] = status
        store.save(data)
    gh = FakePostGh()
    with pytest.raises(post.PostError) as exc:
        post.post(CFG, "o/c", 2, runner=gh, env={})
    assert str(exc.value) == f"o/c#2 has no held draft (status: {status or 'none'})"
    assert gh.calls == []


def test_post_draft_missing(tmp_path):
    held(tmp_path, suggested=())
    draft = tasks.comment_path("o/c", 2)
    draft.unlink()
    gh = FakePostGh()
    with pytest.raises(post.PostError) as exc:
        post.post(CFG, "o/c", 2, runner=gh, env={})
    assert str(exc.value) == f"comment draft {draft} is missing"
    assert gh.calls == []
    assert tasks.Store.load()[1]["issues"]["o/c#2"]["status"] == "held"


def test_post_draft_without_marker(tmp_path):
    held(tmp_path, suggested=())
    draft = write_draft(body=f"{post.BOT_TAG}\n\n{REST}")
    gh = FakePostGh()
    with pytest.raises(post.PostError) as exc:
        post.post(CFG, "o/c", 2, runner=gh, env={})
    assert str(exc.value) == f"comment draft {draft} lacks the triage marker"
    assert gh.calls == []


def test_post_draft_from_recorded_comment_path(tmp_path):
    """The draft is read from the path recorded at `task done`, not recomputed."""
    held(tmp_path, suggested=())
    store, data = tasks.Store.load()
    moved = tmp_path / "elsewhere.md"
    moved.write_text(TAGGED)
    data["issues"]["o/c#2"]["comment_path"] = str(moved)
    store.save(data)
    tasks.comment_path("o/c", 2).unlink()
    gh = FakePostGh()
    assert post.post(CFG, "o/c", 2, runner=gh, env={})["action"] == "created"
    assert gh.bodies == [TAGGED]


def test_post_empty_login(tmp_path):
    held(tmp_path, suggested=())
    gh = FakePostGh(login="")
    with pytest.raises(post.PostError) as exc:
        post.post(CFG, "o/c", 2, runner=gh, env={})
    assert str(exc.value) == "cannot read the token user's login"
    assert gh.writes() == []
    assert tasks.Store.load()[1]["issues"]["o/c#2"]["status"] == "held"


@pytest.mark.parametrize(
    "kind,result,message",
    [
        ("login", (1, "", "HTTP 401\nbad login"), "gh api user failed: HTTP 401 bad login"),
        ("issue comment", (1, "partial out", ""), "gh issue comment failed: partial out"),
        ("issue comment", (2, "", ""), "gh issue comment failed: "),
        ("earlier", (1, "", "HTTP 502"), "gh api repos/o/c/issues/2/comments failed: HTTP 502"),
    ],
)
def test_post_gh_failure_is_a_post_error(tmp_path, kind, result, message):
    held(tmp_path, suggested=())
    gh = FakePostGh(fail={kind: result})
    with pytest.raises(post.PostError) as exc:
        post.post(CFG, "o/c", 2, runner=gh, env={})
    assert str(exc.value) == message
    rec = tasks.Store.load()[1]["issues"]["o/c#2"]
    assert rec["status"] == "held" and not rec.get("commented")


def test_post_gh_failure_message_is_redacted_and_bounded(tmp_path):
    held(tmp_path, suggested=())
    leaked = "ghp_" + "b" * 36
    err = f"{leaked}\n" + "e" * 400
    gh = FakePostGh(fail={"issue comment": (1, "stdout ignored", err)})
    with pytest.raises(post.PostError) as exc:
        post.post(CFG, "o/c", 2, runner=gh, env={})
    text = str(exc.value)
    assert leaked not in text and "stdout ignored" not in text
    # The first 300 characters of the error are kept (newlines become spaces), then redacted.
    assert text == "gh issue comment failed: [REDACTED] " + "e" * (300 - 41)


def test_post_label_failure_keeps_comment_and_held(tmp_path):
    held(tmp_path)
    gh = FakePostGh(fail={"label list": (1, "", "HTTP 500")})
    res = post.post(CFG, "o/c", 2, runner=gh, env={})
    assert res["action"] == "created"
    assert res["label_error"] == "gh label list failed: HTTP 500"
    assert res["status"] == "held" and res["labels"] == []


def test_post_finds_own_comment_among_several(tmp_path):
    """Lines that are not JSON, and marked comments by others, are skipped."""
    held(tmp_path, suggested=())
    mine = {"id": 7, "html_url": "https://github.com/o/c/issues/2#issuecomment-7", "login": "me"}
    lines = [
        "not json",
        json.dumps({"id": 5, "html_url": "x", "login": "someone"}),
        json.dumps(mine),
    ]
    gh = FakePostGh(earlier=mine, earlier_out="\n".join(lines) + "\n")
    res = post.post(CFG, "o/c", 2, runner=gh, env={})
    assert res["action"] == "updated"
    assert [c[:4] for c in gh.writes()] == [["api", "-X", "PATCH", "repos/o/c/issues/comments/7"]]


# --- bot tag ---------------------------------------------------------------------------


def test_bot_tag_matches_the_template():
    rendered = tasks.render_comment_template()
    assert rendered.splitlines()[:2] == [TRIAGE_MARKER, post.BOT_TAG]
    assert post.BOT_TAG.startswith("\N{ROBOT FACE} Groomed by Spare Change")


@pytest.mark.parametrize(
    "body,want,action",
    [
        (TAGGED, TAGGED, "kept"),
        (OLD, TAGGED, "replaced"),
        # The old header on one line, or wrapped elsewhere, is still the old header.
        (
            f"{TRIAGE_MARKER}\n{' '.join(OLD_HEADER.split())}\n\n{REST}",
            TAGGED,
            "replaced",
        ),
        (
            f"{TRIAGE_MARKER}\n\n**Automated triage** by the repo owner's\nSpare Change agent."
            " The owner reviews it;\nit may be wrong.\n\n- **Type:** bug\n",
            f"{TRIAGE_MARKER}\n\n{post.BOT_TAG}\n\n- **Type:** bug\n",
            "replaced",
        ),
        (OLD_TRIAGE, TAGGED, "replaced"),
        (BARE, f"{TRIAGE_MARKER}\n{post.BOT_TAG}\n\n{REST}", "added"),
        (
            f"{TRIAGE_MARKER}\n**Automated triage** of this issue\n",
            f"{TRIAGE_MARKER}\n{post.BOT_TAG}\n\n**Automated triage** of this issue\n",
            "added",
        ),
        (TRIAGE_MARKER, f"{TRIAGE_MARKER}\n{post.BOT_TAG}\n", "added"),
    ],
)
def test_ensure_bot_tag(body, want, action):
    assert post.ensure_bot_tag(body) == (want, action)


@pytest.mark.parametrize(
    "body,action",
    [(TAGGED, "kept"), (OLD, "replaced"), (OLD_TRIAGE, "replaced"), (BARE, "added")],
)
def test_post_guarantees_the_bot_tag(tmp_path, body, action):
    held(tmp_path, suggested=(), body=body)
    gh = FakePostGh()
    res = post.post(CFG, "o/c", 2, runner=gh, env={})
    assert res["bot_tag"] == action
    assert len(gh.bodies) == 1
    posted = gh.bodies[0]
    assert posted.splitlines()[:2] == [TRIAGE_MARKER, post.BOT_TAG]
    assert posted.count(post.BOT_TAG) == 1
    assert "Automated triage" not in posted
    assert posted.endswith(REST)
    # The draft is left as the agent wrote it; a changed body is posted from a copy.
    draft = tasks.comment_path("o/c", 2)
    assert draft.read_text() == body
    body_file = gh.writes()[0][gh.writes()[0].index("--body-file") + 1]
    assert (body_file == str(draft)) is (action == "kept")
    assert tasks.Store.load()[1]["issues"]["o/c#2"]["bot_tag"] == action


def test_post_update_with_old_header_posts_the_tag(tmp_path):
    held(tmp_path, suggested=(), body=OLD)
    earlier = {"id": 7, "html_url": "https://github.com/o/c/issues/2#issuecomment-7", "login": "me"}
    gh = FakePostGh(earlier=earlier)
    res = post.post(CFG, "o/c", 2, runner=gh, env={})
    assert (res["action"], res["bot_tag"]) == ("updated", "replaced")
    assert gh.bodies == [TAGGED]


# --- attribution label -----------------------------------------------------------------


def test_attribution_label_default_and_validation():
    assert ATTR.autonomy.attribution_label == "spare-change"
    assert CFG.autonomy.attribution_label == ""
    for bad in ("a,b", " x", "x ", "x" * 51):
        with pytest.raises(ConfigError, match="attribution_label"):
            parse_config({"autonomy": {"attribution_label": bad}})
    with pytest.raises(ConfigError, match="opt-in label"):
        parse_config({"autonomy": {"attribution_label": "Agent-OK"}, "repos": [{"name": "o/c"}]})


def test_post_creates_missing_attribution_label_once(tmp_path, events_lines):
    held(tmp_path)
    gh = FakePostGh()
    res = post.post(ATTR, "o/c", 2, runner=gh, env={})
    creates = [c for c in gh.calls if c[:2] == ["label", "create"]]
    assert creates == [
        [
            "label", "create", "spare-change", "-R", "o/c", "--color",
            post.ATTRIBUTION_COLOR, "--description", "Triaged by the Spare Change agent",
        ]
    ]  # fmt: skip
    # Suggested labels the repo lacks are still skipped, never created.
    assert res["labels_skipped"] == ["missing", "agent-ok"]
    assert res["labels"] == ["bug", "Docs", "spare-change"]
    assert res["label_created"] == "spare-change"
    assert gh.writes()[-1] == [
        "issue", "edit", "2", "-R", "o/c", "--add-label", "bug,Docs,spare-change"
    ]  # fmt: skip
    rec = tasks.Store.load()[1]["issues"]["o/c#2"]
    assert (rec["status"], rec["label_created"]) == ("done", "spare-change")
    created = [e for e in events_lines() if e["type"] == "label.created"]
    assert [(e["source"], e["data"]) for e in created] == [
        ("owner", {"repo": "o/c", "label": "spare-change"})
    ]


def test_post_uses_existing_attribution_label(tmp_path):
    held(tmp_path, suggested=())
    gh = FakePostGh(labels=("bug", "Spare-Change"))
    res = post.post(ATTR, "o/c", 2, runner=gh, env={})
    assert not [c for c in gh.calls if c[:2] == ["label", "create"]]
    assert res["labels"] == ["Spare-Change"] and res["label_created"] is None


def test_post_attribution_label_already_on_issue(tmp_path):
    held(tmp_path, suggested=())
    gh = FakePostGh(labels=("spare-change",), on_issue=("spare-change",))
    res = post.post(ATTR, "o/c", 2, runner=gh, env={})
    assert res["labels"] == [] and res["labels_already_present"] == ["spare-change"]
    assert not [c for c in gh.writes() if c[:2] in (["issue", "edit"], ["label", "create"])]


def test_post_attribution_label_disabled(tmp_path):
    held(tmp_path, suggested=())
    gh = FakePostGh()
    res = post.post(CFG, "o/c", 2, runner=gh, env={})
    assert res["labels"] == [] and res["label_created"] is None
    assert not [c for c in gh.calls if c[0] == "label" or c[:2] == ["issue", "edit"]]


def test_post_attribution_label_create_failure_keeps_held(tmp_path, events_lines):
    held(tmp_path)
    gh = FakePostGh(create_fails=True)
    res = post.post(ATTR, "o/c", 2, runner=gh, env={})
    assert "gh label create spare-change failed: HTTP 403" in res["label_error"]
    assert res["status"] == "held" and res["labels"] == []
    assert not [c for c in gh.calls if c[:2] == ["issue", "edit"]]
    assert not [e for e in events_lines() if e["type"] in ("label.created", "issue.labeled")]


def test_post_never_creates_suggested_labels(tmp_path):
    held(tmp_path, suggested=("brand-new", "other-new"))
    gh = FakePostGh(labels=("spare-change",))
    res = post.post(ATTR, "o/c", 2, runner=gh, env={})
    assert not [c for c in gh.calls if c[:2] == ["label", "create"]]
    assert res["labels_skipped"] == ["brand-new", "other-new"]
    assert res["labels"] == ["spare-change"]


def test_cli_post_prints_created_label_and_tag(tmp_path, monkeypatch, capsys):
    from spare_change import cli

    held(tmp_path, suggested=(), body=OLD)
    monkeypatch.setenv("SPARE_CHANGE_ROLE", "broker")
    monkeypatch.setattr(cli, "_load", lambda: ATTR)
    real_post = post.post
    monkeypatch.setattr(post, "post", lambda cfg, r, n: real_post(cfg, r, n, runner=FakePostGh()))
    assert cli.main(["task", "post", "--repo", "o/c", "--issue", "2"]) == 0
    out = capsys.readouterr().out
    assert "bot tag replaced at post time" in out
    assert "label created: spare-change" in out
    assert "labels added: spare-change" in out
