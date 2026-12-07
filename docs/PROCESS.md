# Issue process

How an issue moves from open to merged when Spare Change works on the repo.
Grooming comments link here instead of explaining it each time.

## Lifecycle

1. **Groomed.** The agent reads the issue, the code, its history and related
   issues, and posts one comment marked 🤖. It states the problem, acceptance
   criteria, a plan naming the files, and numbered decisions it made from the
   evidence. Open questions appear only when the evidence cannot settle them
   (at most two, each with a recommended answer).
   In a held run the comment waits in the owner's review inbox
   (`make review`), where it is approved (posted), edited or rejected.
2. **Owner replies.** "yes" accepts every decision. To override one, reply
   by number with the new choice, for example "2: use random sampling".
3. **Owner adds `agent-ok`.** This is the go-ahead for agent work. Only the
   owner adds it; the agent never does.
4. **Draft PR.** In repos whose mode is `draft-pr`, the agent picks up
   `agent-ok` issues and opens a draft pull request that follows the plan and
   the decisions as accepted. Not available yet: agent pushes are denied until
   they go through the broker (README, "Modes").
5. **Review and merge.** The owner reviews the draft PR and merges it, or asks
   for changes. The agent never merges.

## Labels

- `spare-change` (`autonomy.attribution_label`): the agent groomed this
  issue. Added when the owner posts a held comment with `make post`.
- `agent-ok`: the owner allows agent work on this issue.

Other suggested labels come from the repo's own label scheme. The agent never
creates labels other than `spare-change`.

## "Ready for agent"

"yes" means the issue is specified well enough for an agent to implement in
small, testable steps, at low enough risk, once the decisions stand. It is a
recommendation; only `agent-ok` allows the work. "no" says what is missing.

## Re-runs

An issue can be groomed again, for example after it changes or after the
owner asks for a fresh pass. The agent then edits its existing 🤖 comment in
place instead of adding a new one. An earlier "yes" covers the decisions as
they were; check the updated comment before relying on it.

## Branch names

Branches are named `<type>/<short-descriptive-slug>-<issue>`.

- `type` is one of `feat`, `bug`, `chore`, `docs`, `test`, `ci` or `refactor`.
- The slug is lowercase kebab-case, a few words.
- `<issue>` is the GitHub issue number.
- Example: `feat/equivalence-harness-8`.

Every branch maps to an issue; file one first if none exists. This applies to
people and to the agent's future draft-PR branches. It is documentation only
for now and is not enforced in code.

## Testing instructions in PRs

Every PR description has a **Testing** section (the PR template provides it)
with exact steps a person runs to try the change by hand:

```
git fetch origin && git checkout <branch>
<command> <flags...>          # expected: <what you should see>
...
# back to normal:
git checkout main && <restore commands>
```

- Start from a clean checkout of the branch.
- Every step is an exact command, not prose such as "run the tests".
- Each step states the expected result.
- Mark any step that changes the live system (rebuilding or recreating the
  running containers, posting to GitHub, enabling units) and give the exact
  restore steps.
- Prefer safe options: dry runs, scratch directories, `make -n`.
- Note anything that cannot be tested on the author's machine and why.
