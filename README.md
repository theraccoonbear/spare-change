# Spare Change

Uses otherwise-unused Claude Max quota for background work. A dispatcher runs
in a container and starts or stops a Claude Code agent, managed by
[mngr](https://github.com/imbue-ai/mngr), based on how much of the 5-hour and
weekly limits is left. The agent triages open issues in the configured repos
and writes a local report for each. In repos set to `comment` mode it also
posts one short, clearly automated triage comment per issue and applies
existing labels; in `triage` mode it writes nothing to GitHub (see "Modes"
below and `skills/spare-change-triage/SKILL.md`).

## Prerequisites

- podman with `podman compose` (podman-compose), and `make`. Nothing else is
  needed on the host: tests, lint and formatting run in a container.
- A Claude Max subscription.
- A GitHub fine-grained token for the configured repos (see below).

## Setup

1. `make setup` copies `.env.example` to `.env` (if absent) and builds the image.
2. On any machine with a browser, run `claude setup-token` and put the token in
   `.env` as `CLAUDE_CODE_OAUTH_TOKEN`. It must be a Max login token, never an
   API key.
3. Create a GitHub fine-grained token and put it in `.env` as `GH_TOKEN`.
   Limit it to the repos listed in `config.toml` and give it the permissions
   of the highest mode any of them uses (table in "Modes"). The agent posts
   as the owner of this token; there is no separate bot account.
4. Review `config.toml` (walkthrough below). `make config` validates it inside
   the container.
5. `make up` starts the dispatcher, in dry run by default.
6. `make agent` creates the mngr agent (it does not attach). The agent is told
   to follow the `spare-change-triage` skill. `make seed` sends one short
   prompt so `mngr usage` has data.
7. `make logs` follows the dispatcher, `make status` shows everything at once,
   `make triage-report` lists the reports, `make attach` attaches to the
   agent's tmux session (detach with Ctrl-b d).

`.env` holds only the two secrets (and optionally `DRY_RUN`). Older variables
such as `AGENT_NAME` or `TARGET_REPOS` are no longer read; their settings are
in `config.toml`.

### From dry run to live

`dry_run = true` is the default. The dispatcher logs the action it would take
and executes nothing. Watch `make logs` for a while and check the decisions
and reasons. Then set `dry_run = false` in `config.toml` (or `DRY_RUN=false` in
`.env`, which overrides it) and run `make restart`.

## config.toml walkthrough

The file is committed and mounted read-only at
`/etc/spare-change/config.toml` (override the path with env
`SPARE_CHANGE_CONFIG`). Every setting's comment says how it is enforced:
`dispatcher` (the Python dispatcher acts on it), `guard` (the gh/git wrappers
deny calls that break it) or `agent instruction` (the agent is told; nothing
technical stops it). Unknown keys are errors, so typos do not pass silently.

- `[dispatcher]`: `agent_name`, `interval_seconds` between ticks, `dry_run`.
- `[schedule]`: `timezone`; `active_hours`, a list of `"HH:MM-HH:MM"` ranges
  that may wrap midnight (empty means any time); `pause_until`, a date
  (midnight at the start of that day) or datetime in `timezone`. Outside
  active hours or while paused, a running agent is stopped.
- `[budget]`: the thresholds described in the next section, plus
  `max_data_age_minutes` and `probe_minutes` for stale data.
- `[usage]`: `host_usage_file`, the host recorder's file inside the container
  (default `/var/lib/spare-change/host-usage/latest.json`); `""` disables it.
- `[autonomy]`: `mode` is the global ceiling, `triage` < `comment` <
  `draft-pr`; `max_open_draft_prs` and `max_new_prs_per_day` apply in
  draft-pr mode.
- `[method]`: `model` is passed to Claude Code as `-- --model MODEL` when the
  agent is created; `require_repro` and `one_issue_at_a_time`.
- `[[repos]]`: `name`, `label` (the opt-in label for later draft-PR work),
  `mode`, `max_mode`, `priority` (lower first), `test_command`, `notes`. The
  effective mode for a repo is min(`autonomy.mode`, repo `mode`); repos not
  listed are read-only. Loading fails with a clear message if a repo's `mode`
  exceeds its `max_mode`. `autonomy.mode` may exceed a repo's `max_mode`:
  the effective mode is capped by the repo's `mode`, which is capped by its
  `max_mode`.

Current setting: `autonomy.mode = "comment"`; exprforge, FunBunRun and
Simcockify are `comment`; Super-Spaceguy-Shooter is `triage` with
`max_mode = "triage"`. No repo is in draft-pr mode. `spare-change status`
shows each repo's effective mode.

After editing, run `make restart`. The dispatcher re-reads the file every
tick, but a single-file bind mount can keep showing the old file when an
editor replaces it instead of writing in place.

## Modes

What the agent may do on GitHub, per repo, by effective mode. Each mode
includes everything in the modes above it. Enforced by the guard (see
"Safety model"); the token permissions are what a fine-grained token needs
for that mode.

| Mode | Allows | Fine-grained token permissions |
| --- | --- | --- |
| `triage` | Reads only: `gh issue list/view`, `pr list/view`, `repo view/clone`, `label list`, `auth status`, `gh api` GET; git reads, plus clone, fetch, pull, checkout and branch inside `~/workspace`. Reports stay local. | Contents: read, Issues: read, Metadata: read, Pull requests: read |
| `comment` | On that repo's issues only: `gh issue comment` (no `--edit-last`); editing the agent's own marked triage comment through `gh api -X PATCH .../issues/comments/ID`; `gh issue edit` with `--add-label`, `--remove-label`, `--title`, `--body`; `gh issue close` with a comment and `--reason "not planned"` or `--duplicate-of N` (same repo); `gh label create` without `--force`. Never on PRs, never the opt-in label. | Issues: read and write (plus the triage permissions) |
| `draft-pr` | Also: push agent branches (not the default branch, no force, no deletes, no tags); `gh pr create --draft` within `max_open_draft_prs` and `max_new_prs_per_day`; `gh pr edit` and `gh pr comment` on the agent's own draft PRs only. | Contents: read and write, Pull requests: read and write (plus the comment permissions) |

Never allowed in any mode: non-draft PRs, `gh pr ready`, `gh pr merge`
(including `--auto`), enabling auto-merge, pushing to the default branch,
force-push, deleting branches, issues, labels or repos, changing repo
settings, branch protection or rulesets, `gh api graphql`, releases,
secrets and workflows.

Closing issues: allowed in comment mode only through `gh issue close` with a
comment and either reason "not planned" or `--duplicate-of N` (an issue in the
same repo; `--reason duplicate` alone is denied so the original is always
named). The image installs a pinned gh release (`GH_VERSION` in the
Containerfile, verified against the release's checksums file) at
`/usr/bin/gh`, the path the guard execs. Closing as completed, and closing or reopening
through `gh api`, are denied: `gh issue close` is the one path, so the guard
can insist on a comment and a reason. The skill limits closing further, to
certain duplicates and issues the owner already marked as not planned.

The token caveat, plainly: a fine-grained token has the same permissions on
every repo it covers. One token for all four repos with Issues read and
write can write issues in Super-Spaceguy-Shooter too, and a token covering
other repos of the owner can write there. The per-repo mode limit comes only
from the guard, and the guard can be bypassed by calling `/usr/bin/gh` or
`/usr/bin/git` directly. The owner accepts this for their own repos. For a
hard per-repo limit, use one token per permission level and restrict each
to the repos at that level; this is not set up.

The permission names above follow GitHub's fine-grained token settings.
That creating and applying labels needs Issues write (and no separate
permission) is taken from GitHub's documentation and has not been tested
against these repos.

### Draft PRs only

The agent may only ever open draft PRs. GitHub behaviour, not verified
against these repos' settings:

- A draft PR cannot be merged until it is marked ready for review, and the
  guard never marks one ready; the owner does.
- Opening a draft PR does not automatically request reviews from code
  owners.
- Auto-merge cannot be enabled on a draft PR.

Non-draft PRs may be allowed later, per repo, and only for repos whose
branch protection requires the owner's approval before merging.

## How decisions work

Every `interval_seconds` the dispatcher reads the quota and the agent state,
then decides START, STOP or KEEP, each with machine-readable reason codes.
The quota comes from two sources, and the reading with the newest
`updated_at` wins:

- `mngr`: `mngr usage --format json` (with `--stale-after` set to
  `max_data_age_minutes`), refreshed while a mngr-managed agent runs.
- `host`: `latest.json` from the host status-line recorder (see "Host quota
  recorder" below), refreshed while the owner uses Claude Code interactively
  on the host.

The winning source is shown as `src=mngr|host` in the tick line, in the
`dispatcher.decision` event metrics and in `make status`. A missing host file
is ignored; an unreadable or malformed one is ignored and reported once as an
`error` event.

The core is the mngr cron recipe from the original handoff, with u5/el5 the
5-hour used/elapsed percentages and uw/elw the weekly ones:

- STOP when the 5-hour window has reset (`window_reset`), when no more than
  `start_after_window_elapsed` percent of it has elapsed
  (`window_not_near_reset`), or when uw > elw (`weekly_ahead_of_pace`).
- START when u5 < `start_below_window_used` and
  uw < elw * (1 - `weekly_pace_margin` * (100 - elw) / 100).
  Otherwise KEEP (`window_used_high`, `weekly_pace_margin`).

Extensions:

| Reason | Effect |
| --- | --- |
| `overage` | any window reports `is_using_overage`: STOP, never START |
| `paused` | `pause_until` is in the future: STOP |
| `outside_active_hours` | now is outside `active_hours`: STOP |
| `window_used_cap` | u5 >= `stop_at_window_used`: STOP, even mid-window |
| `weekly_ceiling` | uw > `weekly_ceiling`: STOP; uw >= it: no START |
| `run_time_cap` | the current run is longer than `max_run_minutes`: STOP, and no START until that 5-hour window resets |
| `stale_data` | the reading is stale (added to every decision on stale data) |
| `stale_projected` | START on stale data as a probe (below) |
| `window_unknown` | stale reading whose 5-hour window has reset: KEEP, no START (below) |
| `probe_running`, `probe_timeout` | probe bookkeeping (below) |
| `nodata` | neither source has Claude data yet: nothing is done |
| `start_ok` | START on fresh data |

### The stale-data rule

mngr usage only refreshes while a mngr-managed agent runs, and the host file
only while the owner uses Claude Code on the host, so while the agent is
stopped the data is often stale. A reading is fresh when `now - updated_at` is at most
`max_data_age_minutes` and mngr does not flag it `is_stale`. Two facts make
stale readings usable:

1. Time fields never go stale. Elapsed percentage and seconds until reset are
   recomputed from `resets_at` and the clock.
2. Within one window, used percentages only grow, so a stale used percentage
   is a lower bound. STOP and KEEP rules that trigger on a lower bound are
   sound; a START on a lower bound is optimistic, so it is treated as a probe.

The rule for a stale reading:

- Every STOP and KEEP rule is applied to the projected times and lower-bound
  usage. If the weekly window has rolled over since the reading, its new reset
  time follows from the fixed weekly cadence and its usage counts from 0.
- If the reading's 5-hour window is still open and all rules pass, START as a
  probe (`stale_projected`). Within a tick or two the running agent refreshes
  the data and the fresh rules (for example `window_used_cap`) apply.
- If the reading's 5-hour window has already reset, the current window is
  unknown. A stopped agent is not started (KEEP, `window_unknown`). Starting
  it would open a new 5-hour window at an arbitrary time and shift the
  owner's own window schedule, which defeats the point of only using quota
  that would otherwise expire. The next fresher reading ends this state:
  usually the host recorder, as soon as the owner uses Claude Code on the
  host. A running agent whose stale window has reset is stopped by
  `window_reset`.
- A probe that still has no fresh data after `probe_minutes` is stopped
  (`probe_timeout`); until then it is left running (`probe_running`).

The cost of a probe is a few minutes of agent work inside a 5-hour window
that is already open. The code is in `src/spare_change/decide.py` and is
covered by `tests/test_decide.py` and `tests/test_host_usage.py`.

### From decision to action

A STOPPED agent on START runs `mngr start NAME --resume-message ...`; a
RUNNING, WAITING or RUNNING_BACKGROUND agent on STOP runs `mngr stop NAME`.
Other states (MISSING, DONE, REPLACED, UNKNOWN and so on) are left alone. The
current run's start time and probe state are kept in
`~/.spare-change/run.json` on the volume.

Each tick prints one `key=value` line, for example:

```
timestamp=... decision=STOP state=MISSING action=none dry_run=true reasons=window_not_near_reset,stale_data el5=61.3 u5=7 open=6960 elw=36.2 uw=7 age=1296 src=mngr
```

Failing ticks print a `decision=ERROR` line and the loop continues.

## Host quota recorder

`host/statusline-recorder.sh` runs on the host as the Claude Code
`statusLine` command. Claude Code pipes a JSON payload to it on every status
line render; on Pro/Max plans that payload has a `rate_limits` object after
the session's first API response.

What it records: only the `rate_limits` object (`five_hour` and `seven_day`,
each with `used_percentage` and `resets_at` in epoch seconds), plus the
record time:

```
{"source":"host-statusline","updated_at":<epoch>,"rate_limits":{...}}
```

Nothing else from the payload is written: no session id, paths or costs.

Where: `~/.local/state/spare-change/host-usage/latest.json`, written
atomically (temp file in the same dir, then rename) with mode 644.
`compose.yaml` mounts that dir read-only at `/var/lib/spare-change/host-usage`
(with `:z`, which relabels only this dedicated dir); `make up` creates it.

When it writes: only when both windows have a `resets_at` (Claude Code drops a
window from the payload once it resets), the values differ from the recorded
ones (so re-rendering an idle session does not make old numbers look fresh),
and they are not older than the recorded ones (an earlier 5-hour window, or
the same window with a lower used percentage, is skipped). Recording errors
are swallowed, and without `jq` nothing is recorded.

Output: if `SPARE_CHANGE_STATUSLINE_NEXT` is set, it runs as a shell command
with the same payload on stdin, and its output and exit status are passed
through. Otherwise `~/.config/spare-change/statusline-next.sh`, if
executable, runs the same way. Otherwise the model's display name is printed.
To keep an existing status line, put its command in that file (or the env
var) and point `statusLine` at the recorder.

Install: in `~/.claude/settings.json` set

```json
"statusLine": {
  "type": "command",
  "command": "/path/to/spare-change/host/statusline-recorder.sh"
}
```

The file appears at the next status line render of an interactive session.

Uninstall: remove the `statusLine` key from `~/.claude/settings.json` (or put
back the previous one), for example

```
jq 'del(.statusLine)' ~/.claude/settings.json > ~/.claude/settings.json.new \
  && mv ~/.claude/settings.json.new ~/.claude/settings.json
```

or restore the backup made at install time:

```
cp ~/.claude/settings.json.bak-spare-change-<timestamp> ~/.claude/settings.json
```

Then delete `~/.local/state/spare-change/host-usage` if wanted, and set
`host_usage_file = ""` in `config.toml` (or leave it; a missing file is
ignored).

## Triage work loop

Selection is deterministic Python; the agent only executes:

- `spare-change task next` prints the next open issue as JSON (repo, number,
  title, url, effective `mode`, `may_comment`, the comment marker, repo
  notes, report path, comment draft path, clone directory). It walks repos
  by priority, skips issues already triaged unless their `updatedAt` changed
  since, keeps returning the current issue until it is done (so a restarted
  agent resumes), and prints nothing when all are done. It uses read-only
  `gh issue list` calls.
- `spare-change task template` prints the report template;
  `spare-change task comment-template` prints the GitHub comment template.
- `spare-change task done --repo X --issue N --report PATH` records
  completion; it rejects reports with missing sections. In comment mode the
  agent adds `--comment-url URL` (and `--comment-action updated` when it
  edited an earlier triage comment), `--labels a,b` and `--closed-as
  not-planned|duplicate` for the writes it made. These are refused for a
  repo whose effective mode is triage. After any write, `task done` reads
  the issue's `updatedAt` again, so the agent's own comment does not make
  the issue look changed. A human comment between pick and done is then
  missed until the next change.

All open issues are triaged, not only labeled ones. Reports go to
`~/.spare-change/triage/<owner>__<repo>/<number>.md` on the volume and list:
summary, type, affected area, reproducibility, suggested labels (from the
repo's own scheme), size, risk, whether it is a good `agent-ok` candidate,
open questions for the owner, and a suggested next step. `make triage-report`
lists them.

In comment mode the agent also posts a short triage comment on the issue,
marked as an automated triage by the owner's agent and starting with the
hidden marker `<!-- spare-change:triage v1 -->`. There is at most one per
issue: on re-triage the agent finds its earlier comment by the marker and
edits it in place. It applies suggested labels that already exist in the
repo, and creates a label only when the report suggests one the repo lacks.
The comment draft is kept next to the report as `<number>.comment.md`.

### Held runs (one issue, writes held for review)

For a supervised run, create a separate agent for one issue with every
GitHub write held:

```
podman compose exec -T spare-change spare-change agent create \
    --name sc-first --one-issue theraccoonbear/exprforge#6 --hold
```

- `--one-issue OWNER/REPO#N` sets `SPARE_CHANGE_ONE_ISSUE` in the agent:
  `task next` returns only that issue (replacing any other current task),
  and nothing once it is done or held. The agent is told to reply that it is
  finished and wait after `task done`.
- `--hold` sets `SPARE_CHANGE_HOLD_WRITES=1` in the agent. The guard denies
  every GitHub write (gh write commands, non-GET `gh api`, `git push`) with
  a message saying writes are held for owner review, before any other
  check. `task next` prints `may_comment: false` and `draft_comment: true`
  (for repos whose mode allows comments), so the agent still writes the
  comment draft to `comment_path` but posts nothing. `task done` refuses
  write flags, needs the draft, takes `--suggested-labels a,b` and records
  the issue as `held`. Held issues are skipped by later runs like done ones.
- `--name` picks the agent name (the dispatcher only manages
  `dispatcher.agent_name`), and `--model` overrides `method.model`.

After reviewing the report and the draft, the owner posts it:

```
podman compose exec -T spare-change spare-change task post \
    --repo theraccoonbear/exprforge --issue 6
```

`task post` refuses to run with `SPARE_CHANGE_HOLD_WRITES` set, and sends
every gh call through the guard, so the normal comment-mode rules apply. It
updates the earlier marked triage comment by the token user, or posts a new
one, from `comment_path`; adds the suggested labels that already exist in
the repo (never the opt-in label, and it never creates labels); records the
comment URL with status `done`; and emits `issue.commented`,
`issue.labeled` and `task.posted` with source `owner`.

## Event log

`~/.spare-change/events.jsonl` is an append-only log, one JSON object per line:
`{"ts", "type", "source", "data"}`. Types include `dispatcher.decision`
(written only when the decision, action or reasons change, plus an hourly
heartbeat), `dispatcher.started`, `dispatcher.stopped`, `agent.created`,
`agent.started`, `agent.stopped` (with reasons), `task.picked`, `task.done`
(with the report path, status `done` or `held`, and whether a comment was
posted), `task.posted` (the owner posted a held draft), `issue.commented`
(comment URL, created or updated), `issue.labeled`, `issue.closed`,
`guard.denied` and `error`. Anything that looks like
a token is redacted before writing. The file rotates at 5 MB, keeping three
old copies. `spare-change event emit TYPE --data JSON` appends an event.

## Commands

| Make target | Runs |
| --- | --- |
| `make up`, `down`, `restart`, `build`, `logs` | compose lifecycle (`up` also creates the host usage dir) |
| `make status` | `spare-change status`: config (secrets shown only as set/unset), usage, decision with reasons, agent state, triage progress |
| `make tick` | `spare-change dispatch --once`, one tick now |
| `make config` | `spare-change config`, validate and print the config |
| `make agent`, `seed`, `attach` | `spare-change agent create`, `seed`, `attach` |
| (none) | `spare-change agent create --name NAME --one-issue OWNER/REPO#N --hold [--model M]`: a held one-issue run (see "Held runs") |
| (none) | `spare-change task post --repo R --issue N`: the owner posts a held draft and its existing suggested labels |
| `make triage-report` | `spare-change task reports` |
| `make shell` | a login shell in the container (guard wrappers on PATH) |
| (none) | `spare-change guard --check [--offline] gh\|git ARGS`: print the guard's verdict for a call without running it; `--offline` skips the checks that call GitHub and lists them |
| `make test`, `lint`, `fmt` | pytest, ruff check plus ruff format --check, ruff format plus autofix |
| `make shellcheck` | shellcheck on the shell scripts, including the host recorder |

The container runs `tini -- spare-change dispatch`, which loops and exits
promptly on SIGTERM.

## Safety model

- The guard: `/opt/spare-change/bin/gh` and `git` are wrappers that run
  `spare-change guard gh|git ...`, which checks the call and then runs
  `/usr/bin/gh` or `/usr/bin/git`. Denials print a clear message and log a
  `guard.denied` event. The rules are data in `src/spare_change/guard.py`
  (`GH_READ`, `GH_WRITES`, `GH_NEVER`, `API_WRITES`, `API_NEVER`, git
  tables) and follow the "Modes" table.
- Per-repo enforcement: reads are allowed for any repo. Every write is
  resolved to one target repo, in this order: an issue or PR URL argument,
  `-R/--repo`, `GH_REPO`, then the GitHub remote of the working directory
  (only if all its GitHub remotes point to the same repo). A URL that
  disagrees with `-R`, targets in two repos, or no repo at all is denied. The
  write is then judged by that repo's effective mode; repos not in the
  config are read-only. For `gh api`, the method (the last `-X`, or POST
  when fields are given) and the `repos/OWNER/REPO/...` path decide, with
  `{owner}/{repo}` placeholders resolved like the working directory; any
  non-GET call must match an allowed endpoint (comment on an issue, edit the
  agent's own marked triage comment).
- Write commands have a flag allow list, so an unknown flag is denied, and
  extra checks: the target is an issue and not a PR (one read-only
  `gh api` call), the opt-in label is never added, removed or created,
  closing needs a comment and reason "not planned", and only a comment that
  already carries the marker and was written by the token user may be
  edited, keeping the marker.
- The wrappers are first on PATH for login and interactive shells and for the
  agent (set with `--env PATH=...` at create). The dispatcher process itself
  does not use them, because mngr needs plain git.
- The guard can be bypassed by calling the real binary by absolute path
  (`/usr/bin/gh`, `/usr/bin/git`). It is a guard rail, not a sandbox. The
  token's permissions are the hard limit, and they apply equally to every
  repo the token covers (see "Modes").
- The wrappers are first on PATH for login and interactive shells and for the
  agent (set with `--env PATH=...` at create). The dispatcher process itself
  does not use them, because mngr needs plain git.
- Tokens live in `.env` (git-ignored) and the container environment. They are
  passed to mngr by name only (`--pass-env`), never logged, and redacted from
  events and error messages.
- `dry_run` defaults to true. The config and skill are mounted read-only.

## Limits

- Stale data: usage refreshes only while a mngr agent runs or the owner uses
  Claude Code on this host. Use on other machines or on claude.ai is not seen
  until one of those reports again. The stale-data rule above bounds the risk
  but cannot remove it. After a 5-hour window resets with no fresher reading,
  the agent waits (`window_unknown`) until one arrives.
- The host recorder stamps `updated_at` when it writes, not when Claude Code
  received the numbers. The write rules above keep a re-rendered idle session
  from refreshing old data, but a first render of a long-idle session can
  still record older numbers as new if they differ from the file.
- First run: until a mngr-managed agent has run once or the host recorder has
  written its file, there is no reading and every tick logs
  `decision=NODATA`. Use `make agent` and `make seed`, or use Claude Code on
  the host.
- The guard is bypassable (see above); the token's permissions are the real
  limit, and they are the same for every repo the token covers.
- Comment mode has not been tried live: the guard rules are tested with fake
  gh and git answers only, and the skill's comment flow has not run against
  GitHub.
- `model` applies when the agent is created. mngr stores the agent command, so
  it should persist across stop and start; that has been read in the mngr
  source but not verified live.
- Whether the agent's own shells pick up the guard PATH depends on how Claude
  Code starts its shell; this is configured three ways but not verified live.

## Python tooling in this repo

For readers who know pip but not uv:

- [uv](https://docs.astral.sh/uv/) replaces pip and venv. `pyproject.toml`
  declares the dependencies (pydantic at runtime; pytest and ruff for
  development). `uv.lock` pins every version, so the image always installs the
  same packages.
- The image runs `uv sync --frozen`, which installs exactly what `uv.lock`
  says into a virtualenv and fails if the lock is out of date.
- You do not need uv or Python on the host. `make test`, `make lint` and
  `make fmt` build the `dev` stage of the Containerfile and run the tools
  there. To change dependencies, edit `pyproject.toml` and regenerate
  `uv.lock` with `uv lock` inside a container.
- ruff is both the linter (`ruff check`) and the formatter (`ruff format`).

## Layout

- `src/spare_change/`: the package. `cli.py` (entry point), `config.py`,
  `usage.py`, `decide.py`, `dispatcher.py`, `mngr.py`, `events.py`,
  `guard.py`, `tasks.py`, `post.py`, `status.py`, `agent.py`, `paths.py`.
- `tests/`: pytest suite and JSON fixtures.
- `guard/`: the gh/git wrapper scripts and the PATH snippet for shells.
- `host/`: scripts that run on the host, not in the container
  (`statusline-recorder.sh`).
- `skills/spare-change-triage/SKILL.md`: the agent's instructions.
- `config.toml`, `.env.example`, `Containerfile`, `compose.yaml`, `Makefile`.
- `docs/ROADMAP.md`: notes on what comes next.
- `docs/background.md`: the original planning brief, kept for context.
