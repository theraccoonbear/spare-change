# {repo}#{number}: {title}

- URL: {url}
- Groomed: {date}
- Issue updatedAt: {updated_at}

The full working behind the grooming comment. The comment is the short form;
this report records the evidence, the alternatives and what was not verified.

## Problem

What is wrong or wanted, refined from the issue, in your own words.

## Type

One of: bug, feature, chore, question.

## Affected area

Files, modules or features involved, with paths that exist in the clone.

## Reproducibility

Reproducible, not reproducible, or not applicable, and why. Exact steps (or the
command and expected versus actual output). Say plainly what was read from the
code rather than run.

## Evidence consulted

What was read to settle the questions, one line each with what it showed: code
and tests, `git log` and `git blame` for the area, related issues and PRs, the
owner's earlier comments and decisions, README, CONTRIBUTING, CLAUDE.md,
AGENTS.md, and how similar things are done elsewhere in the codebase.

## Suggested labels

Labels from the repo's existing label scheme (see `gh label list`). Do not
invent labels when the repo has a scheme; say so if a new one seems needed.

## Acceptance criteria

A checklist of testable outcomes (`- [ ] ...`), the same as in the comment.

## Proposed solution

The concrete change: files, functions, data and behaviour, in more detail than
the comment.

## Alternatives rejected

Other ways to do it, and the evidence for rejecting each. "None" only when
there is no real alternative.

## Plan

Ordered implementation steps, each small enough for one PR. If the work is too
big for that, the proposed split into sub-issues (proposed only; never
created).

## Test plan

Tests to add or change, and the command that runs them (the repo's
`test_command` when set). Not run during grooming.

## Decisions made

Numbered. Each item: the decision in bold, then the evidence that settled it.
These are the same items as in the comment. "None" when the plan needs no
choices.

## Size, risk and dependencies

Size S, M or L and risk low, medium or high, each with one line of
justification; what could break and who would notice; blocking or related
issues and PRs.

## Ready for agent

Yes or no, with the condition. A good candidate is well specified, testable,
small to medium, and low risk. Only the owner adds the opt-in label.

## Open questions for the owner

At most 2, only for owner preferences the evidence cannot settle. Each gives a
recommended answer that work can proceed on. "None" is the target.

## Not verified

What this grooming did not check or run, and any guard denials met.

## Suggested next step

One concrete next action.
