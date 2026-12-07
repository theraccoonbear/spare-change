"""The `review list` view: held drafts grouped by repo, sized to the terminal.

`make review` runs the command through `compose exec -T`, so the container has
no TTY. The Makefile passes the host terminal's width in COLUMNS and its colour
choice in SPARE_CHANGE_COLOR; `--color` overrides both.

- One bold header per repo with its counts, then one row per draft (`#N`).
- The default view lists the drafts that pass check-comment, ready ones first.
  Failing drafts are collapsed into one line per repo and kind: drafts in the
  old format (none of the grooming sections) point at `make retriage`, other
  failures at `make review ALL=1`. `--all` lists every row, each problem on
  one line below it.
- Held issues of repos whose mode cannot comment have a report and no draft;
  they are not inbox rows, only one dim line per repo.
- No line is longer than the width: the title (or the line) is cut with an
  ellipsis. Below 70 columns WORDS is dropped, below 56 AGE as well.
- Colour only when enabled; without it the output is plain ASCII.
"""

from __future__ import annotations

from dataclasses import dataclass

from spare_change import tasks
from spare_change.review import Item, age

# Colour choice passed in by the Makefile: always or never (host TTY and NO_COLOR).
COLOR_ENV = "SPARE_CHANGE_COLOR"
COLOR_MODES = ("auto", "always", "never")
WORDS_MIN_WIDTH = 70
AGE_MIN_WIDTH = 56

_SGR = {"bold": "1", "dim": "2", "red": "31", "green": "32", "yellow": "33"}


def use_color(mode: str, env: dict[str, str], isatty: bool) -> bool:
    """--color MODE: always or never as given; auto is off when NO_COLOR is set
    and not empty (no-color.org), else SPARE_CHANGE_COLOR (always or never),
    else whether stdout is a TTY."""
    if mode in ("always", "never"):
        return mode == "always"
    if env.get("NO_COLOR"):
        return False
    passed = env.get(COLOR_ENV, "").strip().lower()
    if passed in ("always", "never"):
        return passed == "always"
    return isatty


@dataclass(frozen=True)
class Style:
    color: bool

    @property
    def ok(self) -> str:
        return "✓" if self.color else "ok"

    @property
    def bad(self) -> str:
        return "✗" if self.color else "x"

    @property
    def sep(self) -> str:
        return " · " if self.color else ", "

    @property
    def arrow(self) -> str:
        return "→" if self.color else "->"

    @property
    def ellipsis(self) -> str:
        return "…" if self.color else "..."


Segment = tuple[str, str | None]


def render(segments: list[Segment], width: int, style: Style) -> str:
    """Join (text, style name) segments, cut to WIDTH visible characters with
    an ellipsis, with ANSI codes only when colour is on."""
    total = sum(len(t) for t, _ in segments)
    if total > width:
        room = max(0, width - len(style.ellipsis))
        cut: list[Segment] = []
        for text, sgr in segments:
            if room <= 0:
                break
            cut.append((text[:room], sgr))
            room -= len(text[:room])
        segments = [*cut, (style.ellipsis[: max(0, width)], None)]
    out = []
    for text, sgr in segments:
        if style.color and sgr and text:
            codes = ";".join(_SGR[s] for s in sgr.split("+"))
            out.append(f"\033[{codes}m{text}\033[0m")
        else:
            out.append(text)
    return "".join(out).rstrip()


def short_problem(problem: str) -> str:
    """A few words for the CHECK column."""
    if problem == f"missing sections: {', '.join(tasks.COMMENT_SECTIONS)}":
        return "old format"
    if problem.endswith("cannot be read"):
        return "no draft"
    if "marker" in problem:
        return "no marker"
    if problem.startswith("missing sections"):
        return "sections"
    if "open question" in problem.lower():
        return "questions"
    return problem.split()[0].lower()


def _order(i: Item) -> tuple:
    return (bool(i.problems), {"yes": 0, "no": 1}.get(i.ready, 2), i.number)


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def format_list(
    items: list[Item],
    now: float,
    reports: dict[str, int] | None = None,
    width: int = 100,
    color: bool = False,
    show_all: bool = False,
) -> list[str]:
    """The `review list` view as lines, none longer than WIDTH."""
    st = Style(color)
    width = max(width, 1)
    reports = reports or {}
    lines: list[str] = []

    def emit(*segments: Segment) -> None:
        lines.append(render(list(segments), width, st))

    if not items and not reports:
        return ["no held drafts"]

    shown = [i for i in items if show_all or not i.problems]
    num_w = max([len(f"#{i.number}") for i in shown] + [len("#")])
    check_w = max(
        [len("CHECK")]
        + [len(f"{st.bad} {short_problem(i.problems[0])}") for i in shown if i.problems]
    )
    show_age = width >= AGE_MIN_WIDTH
    show_words = width >= WORDS_MIN_WIDTH

    def row(i: Item) -> list[Segment]:
        segs: list[Segment] = [("  ", None), (f"{f'#{i.number}':<{num_w}}", None)]
        if show_age:
            segs.append((f"  {age(i.held_at, now):>4}", "dim"))
        if show_words:
            over = i.words > tasks.MAX_COMMENT_WORDS
            segs.append((f"  {f'{i.words}!' if over else i.words:>5}", "yellow" if over else "dim"))
        if i.problems:
            check, sgr = f"{st.bad} {short_problem(i.problems[0])}", "red"
        else:
            check, sgr = st.ok, "green"
        segs += [("  ", None), (f"{check:<{check_w}}", sgr), ("  ", None)]
        segs.append((f"{i.ready:<5}", {"yes": "green", "no": "yellow"}.get(i.ready, "dim")))
        segs.append((f"  {i.title}", None))
        return segs

    if shown:
        head = f"  {'#':<{num_w}}"
        if show_age:
            head += f"  {'AGE':>4}"
        if show_words:
            head += f"  {'WORDS':>5}"
        emit((f"{head}  {'CHECK':<{check_w}}  READY  TITLE", "dim"))

    by_repo: dict[str, list[Item]] = {}
    for i in items:
        by_repo.setdefault(i.repo, []).append(i)
    for name in sorted({*by_repo, *reports}, key=str.lower):
        group = by_repo.get(name, [])
        if group:
            passing = [i for i in group if not i.problems]
            ready = sum(1 for i in passing if i.ready == "yes")
            counts = [f"{ready} ready"]
            if len(passing) > ready:
                counts.append(f"{len(passing) - ready} not ready")
            counts.append(f"{len(group) - len(passing)} need work")
            emit((name, "bold"), ("  " + st.sep.join(counts), None))
            for i in sorted(group, key=_order):
                if i.problems and not show_all:
                    continue
                emit(*row(i))
                if show_all:
                    for p in i.problems:
                        emit((" " * (num_w + 4) + f"- {p}", "dim"))
            old = sum(1 for i in group if i.old_format)
            other = sum(1 for i in group if i.problems and not i.old_format)
            if old:
                emit(
                    (f"  {_plural(old, 'draft uses', 'drafts use')} the old format ", "yellow"),
                    (f"{st.arrow} make retriage REPO={name}", None),
                )
            if other and not show_all:
                emit(
                    (f"  {_plural(other, 'draft fails', 'drafts fail')} check-comment ", "yellow"),
                    (f"{st.arrow} make review ALL=1 REPO={name}", None),
                )
            if name in reports:
                emit((f"  {_report_line(reports[name], st)}", "dim"))
        else:
            emit((f"{name}  {_report_line(reports[name], st)}", "dim"))

    lines.append("")
    passing = [i for i in items if not i.problems]
    ready = [i for i in sorted(passing, key=_order) if i.ready == "yes"]
    summary = [
        f"{_plural(len(passing), 'draft passes', 'drafts pass')} the check ({len(ready)} ready)",
        f"{len(items) - len(passing)} need work",
    ]
    if reports:
        summary.append(f"{sum(reports.values())} report-only")
    emit((st.sep.join(summary), None))
    pick = (ready or passing or items or [None])[0]
    repo = pick.repo if pick else "owner/repo"
    n = str(pick.number) if pick else "N"
    emit((f"next: make review-show REPO={repo} ISSUE={n}", None))
    emit((f'      make review-approve REPO={repo} ISSUES="{n} ..."', None))
    hidden = sum(1 for i in items if i.problems)
    if hidden and not show_all:
        emit((f"      make review ALL=1 lists the {hidden} collapsed drafts", "dim"))
    return lines


def _report_line(n: int, st: Style) -> str:
    return (
        f"{_plural(n, 'report', 'reports')} (triage mode, nothing to post) "
        f"{st.arrow} make triage-report"
    )
