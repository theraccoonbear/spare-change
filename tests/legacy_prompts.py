"""The prompt strings as they were in Python before they moved to templates/.

Kept verbatim as the reference the byte-identity tests compare against."""

from __future__ import annotations

REPORT_TEMPLATE = """\
# {repo}#{number}: {title}

- URL: {url}
- Triaged: {date}
- Issue updatedAt: {updated_at}

## Summary

One or two paragraphs: what the issue asks for, in your own words.

## Type

One of: bug, feature, chore, question.

## Affected area

Files, modules or features involved, with paths.

## Reproducibility

Reproducible, not reproducible, or not applicable, and why. Exact steps (or the
command and expected versus actual output) to reproduce.

## Suggested labels

Labels from the repo's existing label scheme (see `gh label list`). Do not
invent labels when the repo has a scheme; say so if a new one seems needed.

## Size

S, M or L, with one line of justification.

## Risk

Low, medium or high: what could break, and who would notice.

## agent-ok candidate

Yes or no, and why. A good candidate is well specified, testable, small to
medium, and low risk.

## Open questions for the owner

Numbered questions, or "None".

## Suggested next step

One concrete next action.
"""

# The bot tag line (one line in the template) is split here for line length.
COMMENT_TEMPLATE = (
    "{marker}\n"
    "🤖 **Automated triage** by the repo owner's Spare Change agent."
    " The owner reviews it; it may be wrong.\n"
    """
- **Type:** bug, feature, chore or question
- **Area:** files or features involved
- **Reproducibility:** one line
- **Size / risk:** S, M or L / low, medium or high
- **Suggested labels:** labels from this repo's scheme

**Summary:** one or two sentences in your own words.

**Questions:** numbered, only if something is unclear. Omit this line otherwise.

<sub>Triaged {date}. Re-triage updates this comment.</sub>
"""
)

RESUME_MESSAGE = (
    "Continue where you left off. Follow the spare-change-triage skill: run"
    " `spare-change task next` first."
)


def initial_message(cfg) -> str:
    return (
        "Follow the spare-change-triage skill. Run `spare-change task next`, triage that"
        " issue, write the report, run `spare-change task done`, and repeat until"
        " `spare-change task next` prints nothing. Write to GitHub only what the skill"
        " allows for the task's effective `mode`; in triage mode, nothing."
        f" The global ceiling is {cfg.autonomy.mode}."
    )


def one_issue_message(cfg, ref: str, hold: bool) -> str:
    text = (
        f"Follow the spare-change-triage skill for exactly one issue: {ref}."
        " Run `spare-change task next`; it returns only that issue. Triage it, write the"
        " report, and run `spare-change task done`."
    )
    if hold:
        text += (
            " GitHub writes are held for the owner's review: write the comment draft to"
            " `comment_path` (the task JSON has draft_comment=true), but do not post it, add"
            " labels, close or edit anything on GitHub. Record the suggested labels with"
            " `task done --suggested-labels a,b`. Never run `spare-change task post`; that is"
            " the owner's step."
        )
    else:
        text += (
            " Write to GitHub only what the skill allows for the task's effective `mode`."
            f" The global ceiling is {cfg.autonomy.mode}."
        )
    text += (
        " After `task done` succeeds, stop working: reply that you are finished and wait."
        " Do not pick other issues or start other work."
    )
    return text
