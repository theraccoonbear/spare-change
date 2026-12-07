"""Command line entry point: `spare-change`."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

from spare_change import (
    __version__,
    agent,
    broker,
    client,
    clock,
    dispatcher,
    events,
    ghexec,
    guard,
    post,
    review,
    review_view,
    status,
    tasks,
)
from spare_change.config import ConfigError, config_from_bytes, load_config, read_config_bytes


def _load():
    try:
        return load_config()
    except ConfigError as exc:
        print(f"spare-change: {exc}", file=sys.stderr)
        return None


def _read_usage_arg(value: str | None) -> str | None:
    if value is None:
        return None
    if value == "-":
        return sys.stdin.read()
    return Path(value).read_text(encoding="utf-8")


def _snapshot_clock(usage_text: str | None):
    """The tick's clock: a --usage-file snapshot with a numeric "now" is
    evaluated at that time (a replay); otherwise the real clock."""
    if usage_text is not None:
        try:
            snap = json.loads(usage_text).get("now")
        except (ValueError, AttributeError):
            snap = None
        if isinstance(snap, int | float) and not isinstance(snap, bool):
            return lambda: float(snap)
    return clock.now


def cmd_dispatch(args) -> int:
    if not args.once:
        return dispatcher.run_loop(clock.now)
    try:
        usage_text = _read_usage_arg(args.usage_file)
    except OSError as exc:
        dispatcher._error(
            f"cannot read usage file {args.usage_file}: {exc.strerror}", sys.stdout, clock.now()
        )
        return 1
    result = dispatcher.tick(
        usage_text=usage_text, agent_state=args.agent_state, clock=_snapshot_clock(usage_text)
    )
    return 0 if result.ok else 1


def cmd_status(args) -> int:
    cfg = _load()
    if cfg is not None:
        return status.render(cfg, sys.stdout)
    # config.toml does not load. A running dispatcher keeps its last good
    # config (dispatcher.ConfigKeeper): show the status under that one.
    good = dispatcher.last_good_config(dispatcher.read_config_state())
    if good is None:
        return 2
    status.render(good, sys.stdout, config_invalid=True)
    return 1


def cmd_config(args) -> int:
    if args.check is not None:
        return check_config(args.check)
    cfg = _load()
    if cfg is None:
        return 2
    print(json.dumps(cfg.model_dump(), indent=2))
    return 0


def check_config(path: str) -> int:
    """`spare-change config --check PATH` (`-`: stdin): validate a config
    file with the dispatcher's loader. Prints OK and the short sha256 the
    dispatcher reports (error_hash), or INVALID and the redacted error."""
    try:
        if path == "-":
            where, raw = "<stdin>", sys.stdin.buffer.read()
        else:
            where, raw = read_config_bytes(path)
        config_from_bytes(raw, where)
    except ConfigError as exc:
        print(f"INVALID: {events.redact(str(exc))}")
        return 1
    print(f"OK: {where} (sha256 {dispatcher.config_digest(raw)})")
    return 0


def print_post(res: dict, cmd: str) -> int:
    """Print one post.post result (`task post`, `review approve`); 1 when the
    labels were not applied."""
    print(f"comment ({res['action']}): {res['url']}")
    if res["bot_tag"] != "kept":
        print(f"bot tag {res['bot_tag']} at post time (the draft file is unchanged)")
    if res["label_created"]:
        print(f"label created: {res['label_created']}")
    print(f"labels added: {', '.join(res['labels']) or 'none'}")
    if res["labels_already_present"]:
        print(f"labels already present: {', '.join(res['labels_already_present'])}")
    if res["labels_skipped"]:
        print(f"labels skipped (not in the repo, or the opt-in label): "
              f"{', '.join(res['labels_skipped'])}")  # fmt: skip
    if res["label_error"]:
        print(f"spare-change {cmd}: labels not applied: {res['label_error']}",
              file=sys.stderr)  # fmt: skip
        return 1
    return 0


def cmd_task(args) -> int:
    cfg = _load()
    if cfg is None:
        return 2
    if args.task_cmd == "next":
        try:
            task = tasks.next_task(cfg, warn=lambda m: print(f"warning: {m}", file=sys.stderr))
        except tasks.TaskError as exc:
            print(f"spare-change task next: {exc}", file=sys.stderr)
            return 2
        if task:
            print(json.dumps(task, indent=2))
        return 0
    if args.task_cmd == "done":
        labels = [x for x in (args.labels or "").split(",") if x.strip()]
        suggested = [x for x in (args.suggested_labels or "").split(",") if x.strip()]
        try:
            rec = tasks.mark_done(
                cfg,
                args.repo,
                args.issue,
                args.report,
                comment_url=args.comment_url,
                comment_action=args.comment_action,
                labels=labels,
                closed_as=args.closed_as,
                warn=lambda m: print(f"warning: {m}", file=sys.stderr),
                suggested_labels=suggested,
            )
        except tasks.TaskError as exc:
            print(f"spare-change task done: {exc}", file=sys.stderr)
            return 2
        print(f"recorded {args.repo}#{args.issue} ({rec['status']}): {rec['report']}")
        if rec["comment_url"]:
            print(f"comment ({rec['comment_action']}): {rec['comment_url']}")
        if rec["status"] == "held":
            print(f"held for owner review; comment draft: {rec['comment_path'] or 'none'}")
            if tasks.one_issue() is not None:
                print("one-issue run complete: reply that you are finished, then wait")
        return 0
    if args.task_cmd == "post":
        if not ghexec.is_broker():
            print(
                "spare-change task post: this is the owner path and runs in the broker"
                " container: make post REPO=OWNER/REPO ISSUE=N",
                file=sys.stderr,
            )
            return 2
        try:
            res = post.post(cfg, args.repo, args.issue)
        except post.PostError as exc:
            print(f"spare-change task post: {exc}", file=sys.stderr)
            return 2
        return print_post(res, "task post")
    if args.task_cmd == "template":
        _, data = tasks.Store.load()
        cur = data.get("current") or {}
        print(tasks.render_template({k: v for k, v in cur.items() if v}), end="")
        return 0
    if args.task_cmd == "comment-template":
        print(tasks.render_comment_template(), end="")
        return 0
    if args.task_cmd == "check-comment":
        if args.path:
            path = Path(args.path).expanduser()
        else:
            _, data = tasks.Store.load()
            cur = data.get("current") or {}
            if not cur:
                print("spare-change task check-comment: no current task; give --path",
                      file=sys.stderr)  # fmt: skip
                return 2
            path = tasks.comment_path(cur["repo"], int(cur["number"]))
        problems, warnings = tasks.check_comment(path)
        for warning in warnings:
            print(f"warning: {warning}", file=sys.stderr)
        for problem in problems:
            print(f"spare-change task check-comment: {problem}", file=sys.stderr)
        if problems:
            return 1
        print(f"comment draft {path} passes the checks")
        return 0
    if args.task_cmd == "retriage":
        if not ghexec.is_broker():
            print(
                "spare-change task retriage: this is an owner command and runs in the broker"
                " container: make retriage REPO=OWNER/REPO [ISSUES='N M']",
                file=sys.stderr,
            )
            return 2
        try:
            res = tasks.retriage(cfg, args.repo, args.issue)
        except tasks.TaskError as exc:
            print(f"spare-change task retriage: {exc}", file=sys.stderr)
            return 2
        queued = ", ".join(f"#{n}" for n in res["queued"]) or "none"
        print(f"{res['repo']}: queued for re-triage: {queued}")
        for n, why in res["skipped"].items():
            print(f"{res['repo']}#{n}: skipped ({why})")
        return 0
    if args.task_cmd == "reports":
        reports = tasks.list_reports()
        if not reports:
            print("no triage reports yet")
        for p in reports:
            title = ""
            try:
                first = p.read_text(encoding="utf-8").splitlines()[0]
                title = first.lstrip("# ").strip()
            except (OSError, IndexError):
                pass
            print(f"{p}  {title}")
        return 0
    if args.task_cmd == "progress":
        for row in tasks.progress(cfg):
            print(json.dumps(row))
        return 0
    return 2


# Review commands that change state; they run only in the broker container.
OWNER_REVIEW = ("approve", "reject", "import")


def cmd_review(args) -> int:
    cfg = _load()
    if cfg is None:
        return 2
    name = f"spare-change review {args.review_cmd}"
    if args.review_cmd in OWNER_REVIEW and not ghexec.is_broker():
        print(f"{name}: this is the owner path and runs in the broker container:"
              f" make review-{args.review_cmd} ...", file=sys.stderr)  # fmt: skip
        return 2
    try:
        if args.review_cmd == "list":
            items, reports = review.inbox(cfg, args.repo)
            # COLUMNS (passed in by make review) wins; else the TTY; else 100.
            width = shutil.get_terminal_size((100, 24)).columns
            color = review_view.use_color(args.color, dict(os.environ), sys.stdout.isatty())
            lines = review_view.format_list(
                items, clock.now(), reports, width=width, color=color, show_all=args.all
            )
            for line in lines:
                print(line)
            return 0
        if args.review_cmd == "show":
            it = review.item(cfg, args.repo, args.issue)
            print(f"# {it.ref} ({it.status}): {it.title}", file=sys.stderr)
            try:
                print(it.draft.read_text(encoding="utf-8", errors="replace"), end="")
            except OSError:
                print(f"{name}: comment draft {it.draft} cannot be read", file=sys.stderr)
                return 1
            if args.report:
                print(f"\n----- report: {it.report} -----\n")
                try:
                    print(it.report.read_text(encoding="utf-8", errors="replace"), end="")
                except (OSError, AttributeError):
                    print(f"{name}: report {it.report} cannot be read", file=sys.stderr)
                    return 1
            return 0
        if args.review_cmd == "approve":
            rc = 0
            for a in review.approve(cfg, args.repo, args.issue, force=args.force):
                if a.error:
                    print(f"{name}: {a.repo}#{a.number}: {a.error}", file=sys.stderr)
                    rc = max(rc, 2)
                    continue
                print(f"{a.repo}#{a.number}:")
                if a.forced:
                    print("posted with --force despite check-comment problems")
                rc = max(rc, print_post(a.result, "review approve"))
            return rc
        if args.review_cmd == "reject":
            review.reject(cfg, args.repo, args.issue, args.reason)
            print(f"{args.repo}#{args.issue}: rejected; not posted (make retriage queues it again)")
            return 0
        if args.review_cmd == "export":
            if args.dir == "-":
                names = review.export_tar(cfg, sys.stdout.buffer, clock.now(), args.repo)
            else:
                names = review.export_dir(cfg, Path(args.dir).expanduser(), args.repo)
            drafts = [n for n in names if n.endswith(".comment.md")]
            where = "stdout (tar)" if args.dir == "-" else args.dir
            print(f"exported {len(drafts)} draft(s) to {where}", file=sys.stderr)
            return 0
        if args.review_cmd == "import":
            if args.dir == "-":
                files = review.read_tar(sys.stdin.buffer)
            else:
                files = review.read_dir(Path(args.dir).expanduser())
            res = review.import_drafts(cfg, files)
            for w in res.warnings:
                print(f"warning: {w}", file=sys.stderr)
            for n in res.imported:
                print(f"imported: {n}")
            for n in res.unchanged:
                print(f"unchanged: {n}")
            return 0
    except review.ReviewError as exc:
        print(f"{name}: {exc}", file=sys.stderr)
        return 1 if args.review_cmd == "import" else 2
    return 2


def cmd_event(args) -> int:
    try:
        data = json.loads(args.data) if args.data else {}
    except ValueError as exc:
        print(f"spare-change event emit: --data is not JSON: {exc}", file=sys.stderr)
        return 2
    if not isinstance(data, dict):
        print("spare-change event emit: --data must be a JSON object", file=sys.stderr)
        return 2
    if not events.valid_type(args.type):
        print(f"spare-change event emit: invalid type '{args.type}'", file=sys.stderr)
        return 2
    events.emit(args.type, data, source=args.source)
    return 0


def cmd_agent(args) -> int:
    cfg = _load()
    if cfg is None:
        return 2
    if args.agent_cmd == "create":
        return agent.create(
            cfg, name=args.name, one_issue=args.one_issue, hold=args.hold, model=args.model
        )
    if args.agent_cmd == "seed":
        return agent.seed(cfg)
    if args.agent_cmd == "attach":
        return agent.attach(cfg)
    return 2


def cmd_broker(args) -> int:
    if args.broker_cmd == "serve":
        return broker.serve(args.socket)
    if args.broker_cmd in ("whoami", "info"):
        try:
            data = client.call(args.broker_cmd)
        except client.ClientError as exc:
            print(f"spare-change broker {args.broker_cmd}: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(data, indent=2, sort_keys=True))
        return 0
    if not ghexec.is_broker():
        print(
            f"spare-change broker {args.broker_cmd}: owner command; run it in the broker"
            " container (podman compose exec broker ...)",
            file=sys.stderr,
        )
        return 2
    reg = broker.Registry()
    if args.broker_cmd == "register":
        cfg = _load()
        if cfg is None:
            return 2
        one_issue = None
        if args.one_issue:
            try:
                repo_name, number = tasks.parse_issue_ref(args.one_issue)
            except tasks.TaskError as exc:
                print(f"spare-change broker register: {exc}", file=sys.stderr)
                return 2
            repo = cfg.repo(repo_name)
            if repo is None:
                print(f"spare-change broker register: {repo_name} is not in the config",
                      file=sys.stderr)  # fmt: skip
                return 2
            one_issue = f"{repo.name}#{number}"
        name = args.name or cfg.dispatcher.agent_name
        try:
            cap = reg.register(name, role="agent", hold=args.hold, one_issue=one_issue)
        except broker.BrokerError as exc:
            print(f"spare-change broker register: {exc}", file=sys.stderr)
            return 2
        events.emit(
            "broker.registered",
            {"agent": name, "hold": args.hold, "one_issue": one_issue},
            source="owner",
        )
        # The capability goes to stdout only, for scripts/agent-create.sh.
        print(cap)
        return 0
    if args.broker_cmd == "revoke":
        found = reg.revoke(args.name)
        if found:
            events.emit("broker.revoked", {"agent": args.name}, source="owner")
        print(f"{'revoked' if found else 'not registered'}: {args.name}")
        return 0
    if args.broker_cmd == "list":
        for row in reg.entries():
            print(json.dumps(row, sort_keys=True))
        return 0
    if args.broker_cmd == "check-token":
        info = broker.check_expiry()
        exp = (info.get("expires") or "")[:10] or "unknown"
        print(f"expires: {exp}  days_left: {info.get('days_left')}  error: {info.get('error')}")
        return 0 if not info.get("error") else 1
    return 2


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="spare-change", description=__doc__)
    p.add_argument("--version", action="version", version=f"spare-change {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("dispatch", help="run the dispatcher loop, or one tick with --once")
    d.add_argument("--once", action="store_true", help="run a single tick and exit")
    d.add_argument("--usage-file", help="read usage JSON from this file ('-' for stdin)")
    d.add_argument("--agent-state", help="use this agent state instead of `mngr list`")
    d.set_defaults(func=cmd_dispatch)

    s = sub.add_parser("status", help="config, usage, decision, agent and triage progress")
    s.set_defaults(func=cmd_status)

    c = sub.add_parser("config", help="validate the config and print it as JSON")
    c.add_argument(
        "--check",
        metavar="PATH",
        help="only validate PATH ('-' for stdin) and print OK or the error",
    )
    c.set_defaults(func=cmd_config)

    t = sub.add_parser("task", help="work selection for the agent")
    tsub = t.add_subparsers(dest="task_cmd", required=True)
    tsub.add_parser("next", help="print the next issue to triage as JSON; nothing when done")
    td = tsub.add_parser("done", help="record a finished triage report")
    td.add_argument("--repo", required=True)
    td.add_argument("--issue", required=True, type=int)
    td.add_argument("--report", required=True)
    td.add_argument("--comment-url", help="URL of the triage comment posted or updated")
    td.add_argument("--comment-action", choices=tasks.COMMENT_ACTIONS, help="default: created")
    td.add_argument("--labels", help="comma-separated labels the agent added")
    td.add_argument(
        "--suggested-labels", help="comma-separated labels the report suggests (held runs)"
    )
    td.add_argument("--closed-as", choices=tasks.CLOSED_AS, help="if the agent closed the issue")
    tp = tsub.add_parser(
        "post", help="owner: post a held comment draft and add its existing suggested labels"
    )
    tp.add_argument("--repo", required=True)
    tp.add_argument("--issue", required=True, type=int)
    tsub.add_parser("template", help="print the report template for the current task")
    tsub.add_parser("comment-template", help="print the GitHub grooming comment template")
    tc = tsub.add_parser(
        "check-comment", help="check a comment draft's sections and open questions"
    )
    tc.add_argument("--path", help="default: the current task's comment_path")
    tr = tsub.add_parser(
        "retriage", help="owner: queue triaged issues again (all in REPO, or each --issue)"
    )
    tr.add_argument("--repo", required=True)
    tr.add_argument("--issue", type=int, action="append", help="repeatable; default: all")
    tsub.add_parser("reports", help="list triage reports")
    tsub.add_parser("progress", help="per-repo triage progress as JSON lines")
    t.set_defaults(func=cmd_task)

    rv = sub.add_parser("review", help="owner's inbox for held grooming drafts")
    rsub = rv.add_subparsers(dest="review_cmd", required=True)
    rl = rsub.add_parser("list", help="held drafts: age, words, check-comment, ready, title")
    rl.add_argument("--repo", help="only this repo")
    rl.add_argument("--all", action="store_true", help="every draft, also those failing the check")
    rl.add_argument(
        "--color",
        choices=review_view.COLOR_MODES,
        default="auto",
        help="auto: on for a TTY (or SPARE_CHANGE_COLOR=always), off with NO_COLOR",
    )
    rs = rsub.add_parser("show", help="print a draft (and the report with --report)")
    rs.add_argument("repo")
    rs.add_argument("issue", type=int)
    rs.add_argument("--report", action="store_true", help="also print the triage report")
    ra = rsub.add_parser("approve", help="owner: post held drafts (the task post path)")
    ra.add_argument("repo")
    ra.add_argument("issue", type=int, nargs="+")
    ra.add_argument("--force", action="store_true", help="post drafts failing check-comment")
    rj = rsub.add_parser("reject", help="owner: mark a held draft rejected; never posted")
    rj.add_argument("repo")
    rj.add_argument("issue", type=int)
    rj.add_argument("--reason", required=True)
    rx = rsub.add_parser("export", help="write held drafts to DIR ('-': a tar stream on stdout)")
    rx.add_argument("--repo", help="only this repo")
    rx.add_argument("dir")
    ri = rsub.add_parser("import", help="owner: replace held drafts from DIR ('-': tar on stdin)")
    ri.add_argument("dir")
    rv.set_defaults(func=cmd_review)

    e = sub.add_parser("event", help="event log")
    esub = e.add_subparsers(dest="event_cmd", required=True)
    ee = esub.add_parser("emit", help="append one event to events.jsonl")
    ee.add_argument("type")
    ee.add_argument("--data", default="{}", help="JSON object")
    ee.add_argument("--source", default="cli")
    e.set_defaults(func=cmd_event)

    a = sub.add_parser("agent", help="agent lifecycle")
    asub = a.add_subparsers(dest="agent_cmd", required=True)
    ac = asub.add_parser("create", help="create the mngr agent (does not attach)")
    ac.add_argument("--name", help="agent name (default: dispatcher.agent_name)")
    ac.add_argument("--one-issue", metavar="OWNER/REPO#N", help="triage only this issue, then stop")
    ac.add_argument("--hold", action="store_true", help="hold every GitHub write for owner review")
    ac.add_argument("--model", help="Claude Code model (default: method.model)")
    asub.add_parser("seed", help="send one short prompt so mngr usage has data")
    asub.add_parser("attach", help="attach to the agent's tmux session")
    a.set_defaults(func=cmd_agent)

    b = sub.add_parser("broker", help="GitHub broker: serve, and owner commands")
    bsub = b.add_subparsers(dest="broker_cmd", required=True)
    bs = bsub.add_parser("serve", help="serve the broker socket (broker container)")
    bs.add_argument("--socket", help="socket path (default /run/spare-change/broker.sock)")
    br = bsub.add_parser("register", help="owner: register an agent; prints its capability")
    br.add_argument("--name", help="agent name (default: dispatcher.agent_name)")
    br.add_argument("--hold", action="store_true", help="hold every GitHub write")
    br.add_argument("--one-issue", metavar="OWNER/REPO#N", help="writes only to this issue")
    bv = bsub.add_parser("revoke", help="owner: revoke an agent's capability")
    bv.add_argument("name")
    bsub.add_parser("list", help="owner: list registered identities (no capabilities)")
    bsub.add_parser("check-token", help="owner: read the GitHub token's expiry now")
    bsub.add_parser("whoami", help="the identity of this process's capability")
    bsub.add_parser("info", help="identity plus the GitHub token's expiry")
    b.set_defaults(func=cmd_broker)

    g = sub.add_parser(
        "guard",
        help="check a gh or git call, then exec the real binary;"
        " `guard --check [--offline] gh|git ARGS` only prints the verdict",
    )
    g.add_argument("tool", choices=sorted(guard.REAL))
    g.add_argument("args", nargs=argparse.REMAINDER)
    g.set_defaults(func=lambda a: guard.run_guard(a.tool, a.args))
    return p


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    # The agent's gh wrapper: send the call to the broker, flags untouched.
    if argv and argv[0] == "gh":
        return client.main(argv[1:])
    # Guard calls bypass argparse so that gh/git flags pass through untouched.
    if len(argv) >= 2 and argv[0] == "guard" and argv[1] in guard.REAL:
        return guard.run_guard(argv[1], argv[2:])
    if len(argv) >= 3 and argv[0] == "guard" and argv[1] == "--check":
        offline = argv[2] == "--offline"
        rest = argv[3:] if offline else argv[2:]
        if rest and rest[0] in guard.REAL:
            return guard.check_only(rest[0], rest[1:], offline=offline)
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
