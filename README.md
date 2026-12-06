<p align="center"><img src="assets/logo-600.png" alt="Spare Change logo" width="300"></p>

# Spare Change

Uses otherwise-unused Claude subscription quota for background work. A dispatcher runs
in a container and starts or stops a Claude Code agent, managed by
[mngr](https://github.com/imbue-ai/mngr), based on how much of the 5-hour and
weekly limits is left. The agent triages open issues in the configured repos
and writes a local report for each. In repos set to `comment` mode it also
posts one short, clearly automated triage comment per issue and applies
existing labels; in `triage` mode it writes nothing to GitHub (see "Modes"
below and `skills/spare-change-triage/SKILL.md`). The issue lifecycle, from
grooming to merge, and the branch naming rule, is in
[docs/PROCESS.md](docs/PROCESS.md).

## Prerequisites

- podman with `podman compose` (podman-compose), and `make`. Nothing else is
  needed on the host: tests, lint and formatting run in a container.
  Docker with `docker compose` works too (`CONTAINER=docker`; see "Docker").
- A Claude subscription (Pro or Max). It is tested on Max only. Pro is
  expected to work because the thresholds are percentages of the 5-hour and
  weekly limits; that expectation is unverified.
- A GitHub fine-grained token for the configured repos (see below).

## Setup

1. `make setup` copies `.env.example` to `.env` (if absent) and builds the
   image (see "Building the image").
2. On any machine with a browser, run `claude setup-token`, then store the
   token with `make rotate-claude-token` (hidden prompt). It must be a
   subscription login token (Pro or Max), never an API key.
3. Create a GitHub fine-grained token and store it with `make
   rotate-gh-token`. Limit it to the repos listed in `config.toml`, give it
   the permissions of the highest mode any of them uses (table in "Modes"),
   and an expiry of 90 days. The agent posts as the owner of this token;
   there is no separate bot account. Both tokens are podman secrets; see
   "Secrets".
4. Review `config.toml` (walkthrough below). `make check-config` validates
   it in the image (no host Python, no running service); `make config`
   validates and prints it inside the running container.
5. `make up` starts the dispatcher, in dry run by default.
6. `make agent` registers the agent with the GitHub broker and creates the
   mngr agent (it does not attach). The agent is told
   to follow the `spare-change-triage` skill. `make seed` sends one short
   prompt so `mngr usage` has data.
7. `make logs` follows the dispatcher, `make status` shows everything at once,
   `make triage-report` lists the reports, `make attach` attaches to the
   agent's tmux session (detach with Ctrl-b d).

`.env` holds no tokens, only optional settings such as `DRY_RUN`. Older
variables such as `AGENT_NAME` or `TARGET_REPOS` are no longer read; their
settings are in `config.toml`. An older `.env` that still has the tokens is
migrated with `make secrets-import` (see "Secrets").

### Building the image

`make build` does two things:

1. `scripts/fetch-claude.sh` (also `make fetch-claude`) downloads the pinned
   Claude Code binary, about 420 MB, into a host cache:
   `${XDG_CACHE_HOME:-~/.cache}/spare-change/claude/<version>/claude`
   (set `CLAUDE_CACHE_ROOT` to use another directory). It verifies the sha256
   and refuses a file that does not match. An existing verified file means no
   network access at all. An interrupted download resumes from where it
   stopped (`curl -C -`) on the next run. Instead of a total time limit, an
   attempt is dropped only when it stalls (under 10 KB/s for 60 s); up to 20
   attempts (`CLAUDE_FETCH_ATTEMPTS`) each resume the partial file.
2. `podman build` with that directory as an additional build context named
   `claude` (`--build-context claude=DIR`). The Containerfile copies the
   binary from it and checks the sha256 again, so the build itself downloads
   nothing for Claude Code and a cache miss in the image build costs no
   re-download. `IMAGE=...` builds a different tag
   (default `localhost/spare-change:latest`).

The version and sha256 have one home, `claude.version`; the Makefile passes
both to the Containerfile as build args. To bump Claude Code, change both
lines there (the checksum is in the release's `manifest.json`, linux-x64),
then `make build`. Old versions stay in the cache until removed by hand.

Compose does not build or pull the image (`pull_policy: never`): run
`make build` before `make up`. Building through compose would also build the
same image once per service, in parallel.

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
  that may wrap midnight (empty means any time); `open_window_hours`, ranges
  in the same form in which the agent may open a new 5-hour window (see
  "Open window hours"; empty means never); `pause_until`, a date
  (midnight at the start of that day) or datetime in `timezone`. Outside
  active hours or while paused, a running agent is stopped.
- `[budget]`: the thresholds described in the next section, plus
  `max_data_age_minutes` and `probe_minutes` for stale data, and
  `reset_margin_seconds` and `min_run_seconds` for stopping before a reset.
- `[usage]`: `host_usage_file`, the host recorder's file inside the container
  (default `/var/lib/spare-change/host-usage/latest.json`); `""` disables it.
- `[agent]`: `harness` (only `"claude-code"` exists), `type`, the mngr agent
  type (default `"claude"`), and `args`, the agent command's arguments after
  `--` (default `["--model", "{model}"]`, with `{model}` replaced by
  `[method] model`). The defaults are the values used before this section
  existed, so leaving it out changes nothing. See "Harness interfaces".
- `[autonomy]`: `mode` is the global ceiling, `triage` < `comment` <
  `draft-pr`; `max_open_draft_prs` and `max_new_prs_per_day` apply in
  draft-pr mode; `attribution_label` (default `"spare-change"`, `""` turns
  it off) is the label the owner path adds to every issue it posts on (see
  "Bot tag and attribution label"). It may not be a repo's opt-in label, and
  at most 50 characters with no comma.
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

Before restarting, check the edit: `make check-config` (or `make
check-config CONFIG=path/to/file.toml`) runs `spare-change config --check`
in the image with the dispatcher's own loader, and prints `OK` with the
file's short sha256, or `INVALID:` and the redacted error (exit 1).

After editing, run `make restart`. The dispatcher re-reads the file every
tick, but a single-file bind mount can keep showing the old file when an
editor replaces it instead of writing in place.

A file that fails to load or validate does not stop a running dispatcher: it
keeps running on the last config that loaded, writes an `error` event (with
`where: config`, the validation message and the file's sha256) per distinct
bad file content, and `spare-change status` shows the problem (when the file
does not load, status runs on the dispatcher's last good config and exits
1). Once the file is valid again the dispatcher uses it from the next tick
and writes a `config.reloaded` event. At startup there is no last good
config, so a bad file still stops the dispatcher. The state is in
`~/.spare-change/config.json`; config.toml holds no secrets.

While the file is invalid the dispatcher fails safe. The broken edit may have
been meant to tighten the rules (`pause_until`, a lower ceiling, a repo
switched to triage or removed), so the looser last good config is used only
to stop, never to start:

- No START, resume or probe start: a START becomes KEEP with reason
  `config_invalid`.
- A running agent is stopped at the next tick (STOP, reason
  `config_invalid`), since what the owner wants it to do is unknown. A tick
  that errors or finds no usage data stops it too (`agent.stopped` with
  reasons `config_invalid` and `tick_error` or `nodata`, `failsafe: true`).
- Every STOP rule of the last good config still applies (`run_time_cap` and
  its cooldown, `reset_imminent`, `window_used_cap`, `paused`, the fail-safe
  stop before a reset, and the rest). `dry_run` only logs, as always.
- The `error` event (`reminder: true`) and an ERROR log line are repeated
  every hour until the file loads again.
- The host status line shows `⚠ spare-change config invalid` (see "Host
  quota recorder").

## Modes

What the agent may do on GitHub, per repo, by effective mode. Each mode
includes everything in the modes above it. Enforced by the guard (see
"Safety model"); the token permissions are what a fine-grained token needs
for that mode.

| Mode | Allows | Fine-grained token permissions |
| --- | --- | --- |
| `triage` | Reads only: `gh issue list/view`, `pr list/view`, `repo view/clone`, `label list`, `auth status`, `gh api` GET to api.github.com. git: anything local, and clones and fetches over plain https (no credentials). Reports stay local. | Contents: read, Issues: read, Metadata: read, Pull requests: read |
| `comment` | On that repo's issues only: `gh issue comment` (no `--edit-last`); editing the agent's own marked triage comment through `gh api -X PATCH .../issues/comments/ID`; `gh issue edit` with `--add-label` (labels that already exist in the repo only), `--remove-label`, `--title`, `--body`; `gh issue close` with a comment and `--reason "not planned"` or `--duplicate-of N` (same repo). Never on PRs, never the opt-in label, never creating labels. | Issues: read and write (plus the triage permissions) |
| `draft-pr` | Also: push agent branches (not supported yet: `git push` is always denied until pushes go through the broker, see `docs/ROADMAP.md`); `gh pr create --draft` within `max_open_draft_prs` and `max_new_prs_per_day`; `gh pr edit` and `gh pr comment` on the agent's own draft PRs only. Labels on PRs (`--label`, `--add-label`) must already exist. | Contents: read and write, Pull requests: read and write (plus the comment permissions) |

Never allowed in any mode: non-draft PRs, `gh pr ready`, `gh pr merge`
(including `--auto`), enabling auto-merge, pushing to the default branch,
force-push, deleting branches, issues, labels or repos, creating, editing or
copying labels (`gh label create`, `gh label edit`, `gh label clone`, label
writes through `gh api`), changing repo settings, branch protection or
rulesets, `gh api graphql`, releases, secrets and workflows. See "Labels:
agents never create them".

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
other repos of the owner can write there. The per-repo mode limit comes from
the guard policy, which the broker applies before it runs gh with the token
(see "GitHub broker"); the agent never holds the token, so calling
`/usr/bin/gh` directly gets it nothing beyond unauthenticated public reads.
For a limit enforced by GitHub itself, use one token per permission level
and restrict each to the repos at that level; this is not set up.

The permission names above follow GitHub's fine-grained token settings.
That applying labels, and the owner path's one label creation (the
attribution label), need Issues write (and no separate permission) is taken
from GitHub's documentation and has not been tested against these repos.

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
| `run_time_cap` | the current run is longer than `max_run_minutes`: STOP, and no START until the 5-hour window the run started in resets (no wait if that window has already reset) |
| `reset_imminent` | the agent is running and the 5-hour window resets within `interval_seconds` + `reset_margin_seconds`: STOP, so it never runs into (and opens) the next window |
| `reset_too_close` | the 5-hour window resets in less than `min_run_seconds`: no START |
| `config_invalid` | config.toml does not load and the dispatcher runs on its last good config: no START, a running agent is stopped (see "config.toml walkthrough") |
| `open_window_hours` | inside `open_window_hours`: START on an unknown window, or the near-reset gate waived (see "Open window hours") |
| `outside_open_window_hours` | added to `window_unknown` outside `open_window_hours` (when it is set) |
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
  unknown. A stopped agent is not started (KEEP, `window_unknown`), except
  inside `open_window_hours` (see "Open window hours"). Starting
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

### Open window hours

`schedule.open_window_hours` (currently `["22:00-07:00"]` in
`schedule.timezone`) names the hours in which the owner does not use Claude,
so opening a new 5-hour window then shifts nothing the owner relies on.
Outside these hours every rule above is unchanged. Inside them:

1. Unknown window. When the newest reading's 5-hour window has reset (stale
   or fresh, so no reading of the current window exists), the `window_unknown`
   rule is lifted: a stopped agent may START, and a running one is not stopped
   by `window_reset` (reason `open_window_hours`). It is not a probe: it runs
   until mngr reports the new window, within the normal caps
   (`max_run_minutes`, the weekly ceiling and pace, overage, pause and active
   hours).
2. Known window that resets by the end of the current open period. The
   near-reset gate (`window_not_near_reset`) is waived, so a freshly opened
   window, whose elapsed percentage is still small, is used: START, or keep
   running, while 5-hour used is below `start_below_window_used` and weekly
   is under pace and ceiling; STOP at `stop_at_window_used`. Reason
   `open_window_hours` is added.
3. Known window that resets after the open period ends. The normal rules
   apply, including the near-reset gate, so a run cannot use up the window
   the owner wakes into except in its last part, as by day.
4. `reset_imminent` and `reset_too_close` apply as always: each run stops
   before its window resets, and after the reset rule 1 can start the next.

With `max_run_minutes = 30` a night looks like this: the first tick after
22:00 finds the window unknown and starts the agent, which opens a window
(say 22:05 to 03:05) and works in it for 30 minutes (`run_time_cap`, then no
START until the window that run started in resets). After 03:05 the window is unknown again and
the agent starts and opens a window ending around 08:05; that window reaches
past 07:00, so rule 3 stops the agent at the next tick, and the normal
near-reset START uses its last half hour. Outside these hours an unknown
window is still never opened (`window_unknown`, `outside_open_window_hours`).
`tests/test_open_window.py` covers the rules and replays such a night.

### Stopping before a reset

A run must end before its 5-hour window resets: an agent still running after
the reset opens the next window at an arbitrary time. In the first live run
the dispatcher's last tick before a 17:30:00Z reset was at 17:29:42 and the
next at 17:35:02, so the agent ran five minutes into the new window. Two rules
prevent that:

- `reset_imminent` (above) stops a running agent at the last tick from which
  the next regular tick could land within `reset_margin_seconds` of the reset
  or after it.
- The tick sleep is adaptive: the next tick comes after
  min(`interval_seconds`, seconds until reset - `reset_margin_seconds`), never
  less than 15 seconds. A tick therefore always lands just before each reset,
  and a running agent is stopped there. Without a usable reset time (no data,
  or a reading whose window has already reset) the sleep is `interval_seconds`.
- A tick that fails (mngr or the quota source erroring, for example) or finds
  no usage data aims at the last known reset instead, so it is still pulled
  in. After an error the sleep is also at most a backoff of
  min(`interval_seconds`, 60 s), doubled per consecutive error up to
  `interval_seconds`. When such a tick lands within `interval_seconds` +
  `reset_margin_seconds` of the last known reset (the `reset_imminent`
  threshold) and the agent is running, or its state cannot be read, the
  dispatcher stops it as `reset_imminent` would (`agent.stopped` with reasons
  `reset_imminent`, `tick_error` or `nodata`, and `failsafe: true`). An
  unreadable state triggers this stop once per reset; `dry_run` only logs it.
  A failed stop is retried on every following tick until the reset passes.
  With no reset ever seen the dispatcher cannot know when to stop, and only
  the backoff applies.

`min_run_seconds` keeps the dispatcher from starting a run that could only
last a moment. Both rules are covered by `tests/test_reset_overrun.py`, which
replays the first live run's timeline; `tests/test_dispatcher_resilience.py`
and the error sweep in `tests/test_cap_sweep.py` cover failed ticks.

### From decision to action

A STOPPED agent on START runs `mngr start NAME --resume-message ...` (text in
`templates/resume-message.md`); a
RUNNING, WAITING or RUNNING_BACKGROUND agent on STOP runs `mngr stop NAME`.
Other states (MISSING, DONE, REPLACED, UNKNOWN and so on) are left alone. The
current run's start time and probe state are kept in
`~/.spare-change/run.json` on the volume.

Each tick prints one `key=value` line, for example:

```
timestamp=... decision=STOP state=MISSING action=none dry_run=true reasons=window_not_near_reset,stale_data el5=61.3 u5=7 open=6960 elw=36.2 uw=7 age=1296 src=mngr
```

Failing ticks print a `decision=ERROR` line and the loop continues.

## Harness interfaces

The dispatcher talks to two small interfaces, so another agent harness can be
added without touching the decision rules. Only the claude-code harness is
implemented; behaviour is unchanged.

- `QuotaSource` (`quota.py`): `read()` returns a normalized `usage.Reading`
  (five-hour and seven-day windows with used percentage and `resets_at`,
  `updated_at`, `is_stale`, overage, source name) or `None`.
  `ClaudeMngrQuota` wraps `mngr usage`, `HostStatuslineQuota` wraps the host
  recorder file, and `NullQuota` is for a harness with no readable quota.
  `merge_readings` takes the list: the newest `updated_at` wins and the
  earlier source wins ties.
- `AgentRunner` (`runner.py`): `create`, `start` (with a resume message),
  `stop`, `state` and `destroy`. `MngrRunner` drives the mngr CLI, with the
  type and agent arguments from `[agent]`. `destroy` runs `mngr destroy NAME`;
  that command line has not been checked against a real mngr, and nothing
  calls it yet.
- Prompts: Claude Code keeps using `skills/spare-change-triage/SKILL.md`.
  `templates/AGENTS.md` carries the same instructions without the skill
  wrapper, for a harness that reads a plain instructions file. The prompt
  messages in `templates/*-message.md` name the skill; a different harness
  needs its own messages.

### Schedule-only mode

When every quota source is a `NullQuota` there is no reading, and the
dispatcher decides from the schedule alone (`decide.decide_schedule_only`).
Nothing selects this mode in `config.toml` yet, since the only harness has a
quota; it is reachable by passing sources to `dispatcher.tick`.

- START when inside `open_window_hours` (when set), else inside
  `active_hours`; with neither set the agent never starts (`no_schedule`).
- STOP when `pause_until` is in effect, outside `active_hours`, outside
  `open_window_hours` (when set), or after `max_run_minutes`
  (`run_time_cap`). After a run-time stop the agent stays down until 5 hours
  after that run started.
- All usage rules (windows, weekly pace, overage, stale data) are skipped.
  Decision reasons carry `schedule_only` and the log line shows `src=none`.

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

### Config warning on the status line

The recorder also prints `⚠ spare-change config invalid` at the start of the
status line while the dispatcher reports that `config.toml` does not load.

The channel is one small file the dispatcher writes on every tick (and at
startup, also when it exits on a bad file):
`~/.local/state/spare-change/dispatcher/dispatcher-status.json`, mounted
`:rw,z,U` at `/var/lib/spare-change/dispatcher` (env
`SPARE_CHANGE_DISPATCHER_STATUS` in `compose.yaml` names the file). It is the
only host dir the container writes to; the host usage dir stays read-only.

```
{"config_ok": false, "error_hash": "<16 hex>", "since": "<ISO time>", "updated_at": <epoch>}
```

`error_hash` is the short sha256 of the bad file (as `make check-config` and
the `error` event show it), `since` when the config became invalid; with a
valid config both are `null`. Nothing else is written. The file is mode 644,
written atomically. `make host-dir` (run by `make up`) creates the dir with
mode 0755. Rootless podman maps the container user to a subordinate uid that
cannot write a dir owned by the host user, so the mount has `U`: podman
chowns the dir (and its contents) to that uid when the container starts. The
mode stays 0755, so the host user can still read the file; with 0700 it could
not. To delete the dir or the file from the host afterwards, use
`podman unshare rm -r ~/.local/state/spare-change/dispatcher`.

On each render the recorder reads the file with one `jq` call. When
`config_ok` is false it shows the warning, with ` (stale)` added if
`updated_at` is more than 2 hours old (the dispatcher may be down). A missing,
unreadable or malformed file, or a valid config, shows nothing.

## Triage work loop

Selection is deterministic Python; the agent only executes:

- `spare-change task next` prints the next open issue as JSON (repo, number,
  title, url, effective `mode`, `may_comment`, the comment marker, repo
  notes, report path, comment draft path, clone directory). It walks repos
  by priority, skips issues already triaged unless their `updatedAt` changed
  since, keeps returning the current issue until it is done (so a restarted
  agent resumes), and prints nothing when all are done. It uses read-only
  `gh issue list` calls.
- `spare-change task template` prints the report template
  (`templates/triage-report.md`); `spare-change task comment-template` prints
  the GitHub comment template (`templates/triage-comment.md`).
- `spare-change task done --repo X --issue N --report PATH` records
  completion; it rejects reports with missing sections. In comment mode the
  agent adds `--comment-url URL` (and `--comment-action updated` when it
  edited an earlier triage comment), `--labels a,b` and `--closed-as
  not-planned|duplicate` for the writes it made. These are refused for a
  repo whose effective mode is triage. After any write, `task done` reads
  the issue's `updatedAt` again, so the agent's own comment does not make
  the issue look changed. A human comment between pick and done is then
  missed until the next change.

All open issues are triaged, not only labeled ones. Triage here means
grooming: each issue should end up a ready-to-work ticket that the owner can
approve with one "yes", with fewer open questions than it started with. The
agent settles questions from the code and tests, `git log` and `git blame`,
related issues and PRs, the owner's earlier comments, and the repo's
conventions, and records each one as a numbered decision with its rationale.
At most 2 open questions may remain, only for owner preferences the evidence
cannot settle, and each carries a recommended answer.

Reports go to `~/.spare-change/triage/<owner>__<repo>/<number>.md` on the
volume and hold the full working (`templates/triage-report.md`): problem,
type, affected area, reproducibility, evidence consulted, suggested labels
(from the repo's own scheme), acceptance criteria, proposed solution,
alternatives rejected, plan, test plan, decisions made, size, risk and
dependencies, whether it is ready for an agent, open questions, what was not
verified, and a suggested next step. `make triage-report` lists them.

The comment (`templates/triage-comment.md`) is the short form, about 200
words: Problem, Acceptance criteria (a checklist), Plan (numbered steps naming
the files), Decisions (numbered, one line each), one line for size, risk,
dependencies and readiness, and Open questions only when there are any. It
ends with a link to [docs/PROCESS.md](docs/PROCESS.md), which explains how the
owner approves ("yes", or overrides by number, then the `agent-ok` label), so
the comment does not. `task done` and `spare-change task check-comment` refuse
a draft that lacks a section, has no checklist or numbered plan, or has more
than 2 open questions or one without a recommended answer; they warn when the
comment is over 300 words. The link's target is `tasks.PROCESS_URL`.

In comment mode the agent also posts the grooming comment on the issue,
starting with the hidden marker `<!-- spare-change:triage v1 -->` and then
the visible bot tag (see "Bot tag and attribution label"). There is at most
one per issue: on re-triage the agent finds its earlier comment by the marker
and edits it in place. It applies suggested labels that already exist in the
repo and never creates labels; a missing label is noted in the report's
"Suggested labels" section. The comment draft is kept next to the report as
`<number>.comment.md`.

### Held runs (one issue, writes held for review)

For a supervised run, create a separate agent for one issue with every
GitHub write held:

```
make agent-held NAME=sc-first ISSUE=theraccoonbear/exprforge#6
```

This runs `scripts/agent-create.sh --name sc-first --one-issue ... --hold`,
which registers the agent with the broker (hold and the one-issue target are
stored there, see "GitHub broker") and then creates it.

- `--one-issue OWNER/REPO#N` sets `SPARE_CHANGE_ONE_ISSUE` in the agent:
  `task next` returns only that issue (replacing any other current task),
  and nothing once it is done or held. The agent is told to reply that it is
  finished and wait after `task done`.
- `--hold` registers the agent as held with the broker, which denies every
  GitHub write (gh write commands, non-GET `gh api`) with a message saying
  writes are held for owner review, before any other check. The agent also
  gets `SPARE_CHANGE_HOLD_WRITES=1`, which only shapes `task next` and
  `task done`; the broker never reads it. `task next` prints `may_comment: false` and `draft_comment: true`
  (for repos whose mode allows comments), so the agent still writes the
  comment draft to `comment_path` but posts nothing. `task done` refuses
  write flags, needs the draft, takes `--suggested-labels a,b` and records
  the issue as `held`. Held issues are skipped by later runs like done ones.
- `--name` picks the agent name (the dispatcher only manages
  `dispatcher.agent_name`), and `--model` overrides `method.model`.

After reviewing the report and the draft, the owner posts it:

```
make post REPO=theraccoonbear/exprforge ISSUE=6
```

That runs `spare-change task post` inside the broker container (the owner
path; it refuses to run anywhere else). It checks every gh call against the
guard, so the normal comment-mode rules apply, and runs gh directly there. It
makes sure the comment starts with the bot tag; updates the earlier marked
triage comment by the token user, or posts a new one; adds the suggested
labels that exist in the repo and are not on the issue yet (never the opt-in
label, and it never creates a suggested label), plus the attribution label;
records the comment URL with status `done`; and emits `issue.commented`,
`issue.labeled` and `task.posted` with source `owner` (and `label.created`
the one time it creates the attribution label in a repo).
Suggested labels already on the issue are skipped and recorded as
`labels_already_present` (in the output, the task record and the
`task.posted` event), not reported as added.

`make post` posts one issue per call: it needs both `REPO` and `ISSUE`, and
`task post` acts only on that issue's record, which must have status
`held`. There is no per-repo or post-all mode; to post every held draft of
a repo, call it once per held issue.

### Re-triage

`task next` skips an issue once it is done or held, until its `updatedAt`
changes. To groom issues again (for example after the comment format
changed), the owner runs:

```
make retriage REPO=theraccoonbear/exprforge            # every done or held issue
make retriage REPO=theraccoonbear/exprforge ISSUES="8 9"
```

That runs `spare-change task retriage --repo R [--issue N ...]` in the broker
container (the owner path, like `task post`; it touches only local state and
makes no GitHub calls). Each done or held issue gets status `pending`, so
`task next` picks it again. The earlier record is appended to the issue's
`history` list in `tasks.json`, and its report and comment draft move to
`triage/<owner>__<repo>/history/<number>-<time>.md` and
`.comment.md`. Issues never triaged, already pending, or currently being
worked on are skipped and listed. It emits `task.retriage`.

A re-triaged issue that already has a posted comment keeps it: the next post
edits that comment in place, whether the agent posts in comment mode (it
looks for the marker first) or the owner runs `make post` for a held draft
(`task post` finds the marked comment by the token user and PATCHes it).
`task done` keeps the earlier comment URL as `previous_comment_url`.

### Bot tag and attribution label

Every posted grooming comment says, as its first visible line (right after
the hidden marker):

> 🤖 Groomed by Spare Change (automated; may be wrong).

This is the first line of `templates/triage-comment.md`, so new drafts carry
it. The marker keeps its `triage` name so later runs still find and update
earlier comments. Drafts written before the tag changed (with
`🤖 **Automated triage** by the repo owner's ...`, or the older two-line
header without the robot face) are fixed at post time:
`task post` replaces an old header with the tag (whatever its line
wrapping), keeps a draft that already has the tag as it is, and puts the tag
in front of the first visible line of a draft that has neither. The draft
file is not changed; a changed body is posted from a private temporary copy.
The output says `bot tag replaced` or `bot tag added` when that happened, and
the task record keeps `bot_tag` (`kept`, `replaced` or `added`).

`task post` also adds `autonomy.attribution_label` (default
`spare-change`) to every issue it posts on, in the same `gh issue edit
--add-label` call as the suggested labels; it is skipped (recorded as
already present) when the issue has it. If the repo has no label of that
name (compared without case), `task post` first creates exactly that label,
once:

```
gh label create spare-change -R OWNER/REPO --color ededed --description "Triaged by the Spare Change agent"
```

This runs through the same broker-side runner and token as the rest of
`task post`. It is the only label the system ever creates: the guard denies
`gh label create` to every caller, so this one owner-path call runs gh with
a fixed argv instead of going through the guard, and the name can only come
from the config. Suggested labels keep their rules: they must already exist,
and the opt-in label is never added. A failed creation is reported as
`labels not applied`, leaves the issue `held` and adds no labels; the
comment is already posted, and running `make post` again updates it in
place. Set `attribution_label = ""` to turn this off.

## Event log

`~/.spare-change/events.jsonl` is an append-only log, one JSON object per line:
`{"ts", "type", "source", "data"}`. Types include `dispatcher.decision`
(written only when the decision, action or reasons change, plus an hourly
heartbeat), `dispatcher.started`, `dispatcher.stopped`, `config.reloaded`
(config.toml loads again after a bad edit; while it is bad, an `error` event
with `where: config` is written per bad content and repeated hourly),
`agent.created`,
`agent.started`, `agent.stopped` (with reasons), `task.picked`, `task.done`
(with the report path, status `done` or `held`, and whether a comment was
posted), `task.posted` (the owner posted a held draft), `issue.commented`
(comment URL, created or updated), `issue.labeled`, `issue.closed`,
`label.created` (the owner path created the attribution label),
`guard.denied` (local git guard and the owner path), `broker.allowed` and
`broker.denied` (every gh decision in the broker, with the agent name),
`broker.registered`, `broker.revoked`, `token.expiring` and `error`. Anything that looks like
a token is redacted before writing. The file rotates at 5 MB, keeping three
old copies. `spare-change event emit TYPE --data JSON` appends an event.

## Commands

| Make target | Runs |
| --- | --- |
| `make up`, `down`, `restart`, `logs` | compose lifecycle (`up` also creates the host dirs, via `make host-dir`) |
| `make build`, `fetch-claude` | fetch the pinned Claude Code binary into the host cache if needed, then build the image from it (see "Building the image") |
| `make status` | `spare-change status`: config (secrets shown only as set/unset), usage, decision with reasons, agent state, triage progress |
| `make tick` | `spare-change dispatch --once`, one tick now |
| `make config` | `spare-change config`, validate and print the config |
| `make check-config [CONFIG=path]` | `spare-change config --check -` in the image on `config.toml` (or `path`): `OK` or the redacted error; no running service needed |
| `make agent` | `scripts/agent-create.sh`: register the dispatcher's agent with the broker, then `spare-change agent create` |
| `make agent-held NAME=N ISSUE=OWNER/REPO#N` | a held one-issue run (see "Held runs"); `scripts/agent-create.sh` also takes `--model M` |
| `make agent-revoke NAME=N`, `make broker-list` | revoke an agent's capability; list registered identities (never the capabilities) |
| `make post REPO=R ISSUE=N` | `spare-change task post` in the broker container: the owner posts a held draft and its existing suggested labels |
| `make retriage REPO=R [ISSUES="N M"]` | `spare-change task retriage` in the broker container: the owner queues groomed issues again (see "Re-triage") |
| (none) | `spare-change task check-comment [--path P]`: check a comment draft's sections and open questions (the agent's self-check; `task done` runs it too) |
| `make broker-logs` | follow the broker's log (one line per gh decision) |
| `make seed`, `attach` | `spare-change agent seed`, `attach` |
| `make triage-report` | `spare-change task reports` |
| `make shell` | a login shell in the dispatcher container (wrappers on PATH; no GitHub token) |
| (none) | `spare-change guard --check [--offline] gh\|git ARGS`: print the guard's verdict for a call without running it (evaluated locally as an unheld agent; the broker is authoritative); `--offline` skips the checks that call GitHub and lists them |
| (none) | `spare-change broker whoami` / `info`: the identity of this process's capability, and the GitHub token's expiry |
| `make secrets-import`, `rotate-gh-token`, `rotate-claude-token` | move the tokens from `.env` into podman secrets; replace one and recreate its service (see "Secrets") |
| `make hooks`, `make leaks` | install the gitleaks pre-commit hook; scan the full history (see "Leak hygiene") |
| `make test`, `lint`, `fmt` | pytest, ruff check plus ruff format --check, ruff format plus autofix |
| `make shellcheck` | shellcheck on the shell scripts, including the host recorder |

The container runs `tini -- spare-change dispatch`, which loops and exits
promptly on SIGTERM.

## Docker

Podman is the default and the tested setup. Docker works through one switch:
`CONTAINER=docker`, as a make argument (`make up CONTAINER=docker`) or
exported in the shell. With `CONTAINER` unset, make uses podman when it is
installed, otherwise docker, so podman stays the default when both are
present. `COMPOSE` defaults to `$(CONTAINER) compose`, here `docker compose`.

Status: Linux with rootful Docker (the usual install, your user in the
`docker` group) is verified in CI on every pull request (the `docker` job,
see "CI"). macOS (Docker Desktop), Windows and rootless Docker are
unverified.

Requirements: Docker Engine with buildx (`make build` passes
`--build-context`; `docker build` uses buildx by default) and Docker Compose
2.24 or later (`compose.docker.yaml` uses the `!override` tag).

With docker, make (and `scripts/rotate-secret.sh`) set
`COMPOSE_FILE=compose.yaml:compose.docker.yaml`, so every compose command
also reads the override file `compose.docker.yaml`. Podman never reads it,
and nothing changes for podman. Running compose by hand takes the same
files: `docker compose -f compose.yaml -f compose.docker.yaml ...`. The
override changes four things.

- **Secrets are files.** Plain `docker compose` has no `docker secret
  create` without Swarm. The two tokens live in
  `${XDG_CONFIG_HOME:-~/.config}/spare-change/secrets/` (directory mode 0700,
  files mode 0600; `SPARE_CHANGE_SECRETS_DIR` overrides the directory), and
  compose `secrets: file:` bind-mounts each read-only into its one service
  at the same `/run/secrets/NAME` path as under podman. `make
  secrets-import`, `make rotate-gh-token` and `make rotate-claude-token`
  write these files instead of podman secrets, with the same rules: values
  on stdin or a hidden prompt, lengths printed, never values. See "Secrets"
  for why this is weaker.
- **The image's user gets your uid.** The container runs as the user
  `agent`, uid 1000 in the podman image. With docker, `make build` passes
  `--build-arg AGENT_UID=$(id -u)` (override with `AGENT_UID=N`; uid 0 is
  refused). Rootful Docker does not remap uids, so the container user then
  owns what you own: it can read the 0600 secret files and write the
  dispatcher status directory. An image built for another uid cannot read
  the secret files; `make logs` then shows the token as `unreadable(...)`.
- **No `:U` on the dispatcher status mount.** Under podman, `:U` chowns
  `~/.local/state/spare-change/dispatcher` to the container user. Docker
  has no such option (`docker run` rejects it with `invalid mode`, seen in
  CI), so the override replaces that mount with one that is `rw,z` only. `make up` creates it mode 0755, owned by
  you and therefore by the container user, which writes
  `dispatcher-status.json` there for the host recorder. The host-usage
  directory stays read-only and needs no change: the recorder writes its
  files mode 0644. `:z` relabels for SELinux and is accepted on hosts
  without it.
- **The broker starts first.** Both services mount the agent-home volume.
  Docker seeds a new named volume from the image when a container first
  mounts it, and two containers doing that at once fail with `mkdir
  .../.claude: file exists` (seen in CI). The override adds `depends_on:
  broker` to the dispatcher so they are created one after the other.

The named volumes (agent home, broker state, broker socket) are created by
Docker from the image, owned by the image's `agent` uid. After rebuilding
with a different `AGENT_UID`, remove them (`docker compose down -v`, which
also deletes agent state) or they keep the old owner.

## Secrets

The two tokens are podman secrets, each mounted into only the service that
needs it, at `/run/secrets/NAME` (podman-compose 1.6.0 maps the compose
`secrets:` key with `external: true` to `podman run --secret`):

| Secret | Service | Read via |
| --- | --- | --- |
| `spare-change-gh-token` | `broker` only | `GH_TOKEN_FILE=/run/secrets/spare-change-gh-token` |
| `spare-change-claude-token` | `spare-change` only | `CLAUDE_CODE_OAUTH_TOKEN_FILE=/run/secrets/spare-change-claude-token` |

The app reads `GH_TOKEN_FILE` and `CLAUDE_CODE_OAUTH_TOKEN_FILE` first. The
plain `GH_TOKEN` and `CLAUDE_CODE_OAUTH_TOKEN` variables still work as a
fallback, with a warning; `spare-change status` and the dispatcher's
startup line show which source is used (and the length, never the value).

With Docker (`CONTAINER=docker`) the same names are files instead,
`${XDG_CONFIG_HOME:-~/.config}/spare-change/secrets/NAME`, mounted at the same
paths (see "Docker"). That fallback is weaker than podman secrets:

- The value sits in a plain file in your config directory, protected only by
  its mode (0600, directory 0700): any process running as you, and root, can
  read it, and backups or dotfile syncs of `~/.config` pick it up unless
  excluded. Podman keeps secrets in its own store, out of the way of such
  tools, and can hold them with an external driver (for example `pass`)
  instead of on disk. Podman's default `file` driver also stores the value
  unencrypted, in a 0700 directory under its storage, so the gap is smaller
  with that default.
- The container sees a read-only bind mount of the host file itself, not a
  copy made by the container engine.

Swarm's `docker secret` is not used, because it needs a Swarm.

- Migration: `make secrets-import` reads `CLAUDE_CODE_OAUTH_TOKEN` and
  `GH_TOKEN` from `.env` without printing them, creates the secrets, checks
  that each exists with the right length, and only then removes those two
  lines from `.env`, keeping everything else.
- Rotation: `make rotate-gh-token` and `make rotate-claude-token` read the
  new value from a hidden prompt (or from stdin, for example `make
  rotate-gh-token < file`), replace the secret, and recreate only the
  affected service (`podman compose up -d --no-deps --force-recreate`; a
  plain restart keeps the old secret mounted). Recreating `spare-change`
  stops running agents; existing mngr agents keep the old Claude token in
  their env file, so destroy and recreate them after a Claude rotation.
- Expiry: give the GitHub token a 90-day expiry and rotate it with `make
  rotate-gh-token`. The broker reads the token's expiry from GitHub's
  `github-authentication-token-expiration` response header (`gh api -i
  user`) at start and every 6 hours. `spare-change status` shows the date,
  and a `token.expiring` event is written once per day when fewer than 14
  days remain. `podman compose exec broker spare-change broker check-token`
  checks it now.
- The Claude token is still readable by the agent. Claude Code needs it, so
  mngr gets it by name (`--pass-env`) and stores it in the agent's env file
  (`~/.mngr/agents/<id>/env` on the agent-home volume), which the agent
  process sources. `agent create` runs mngr with umask 077 and sets the mngr
  env files to mode 0600, which keeps them from other users but not from the
  agent, which runs as the same user. mngr's `--env-file` option only copies
  a file's values into that same env file, so it does not help. A prompt
  injection could therefore read the Claude token. The mitigation is the
  egress allowlist proxy in `docs/ROADMAP.md`, which would keep it from
  being sent anywhere but Anthropic.

### Leak hygiene

- `make hooks` installs `.git/hooks/pre-commit` as a link to
  `scripts/pre-commit.sh`. It produces the staged patch on the host
  (`git diff --cached --unified=0`) and pipes it to `gitleaks stdin`, so it
  works in git worktrees, where the container could not follow the `.git`
  file. It blocks the commit on a finding, and also if the diff or the scan
  fails (fail closed); an empty diff passes. It refuses to replace an
  existing hook.
- `make leaks` scans the full git history (`gitleaks git`), mounting the
  common git dir (`git rev-parse --git-common-dir`) read-only, so it also
  works from a worktree.
- Both run `scripts/gitleaks.sh`: the gitleaks image pinned by digest
  (v8.30.1, from docker.io/zricethezav/gitleaks), with `--network=none`, nothing
  writable mounted, and findings redacted in the output.

## GitHub broker

The GitHub token exists in one place: the `broker` compose service. It runs
`spare-change broker serve` on a unix socket in the `broker-sock` volume,
which is mounted into both services. The `spare-change` service (dispatcher
and agents) has no GitHub token.

- The agent's `gh` (`/opt/spare-change/bin/gh`) is a thin client,
  `spare-change gh ARGS`. It sends the argv, its capability, the git remotes
  of the working directory (for repo resolution), `GH_REPO` if set, and the
  contents of any file the call names (`--body-file`/`-F FILE`, `gh api -F
  key=@FILE`, `--input FILE`, `-` for stdin), with size limits. It prints the
  stdout, stderr and exit code that come back.
- The broker evaluates the guard policy (modes, per-repo rules, the never
  list, hold, one-issue target) and only then runs the real gh with the
  token, in a minimal environment with its own gh config dir. File arguments
  are rewritten to private temp copies of what the client sent, so gh never
  reads a path the agent chose. `gh repo clone` is not sent: the client runs
  it as a plain https `git clone` through the local git guard.
- Identity: each agent gets a random capability. The owner creates it inside
  the broker container (`spare-change broker register`, run by
  `scripts/agent-create.sh`), together with the agent's name, hold flag and
  one-issue target. The broker stores only the capability's sha256 and looks
  the policy up by it; what the client says about hold or mode is never
  trusted, and requests with an unknown capability are denied. The agent
  receives its capability by env (`SPARE_CHANGE_CAPABILITY`, passed to mngr
  by name). `agent create` asks the broker (`whoami`) and refuses if the
  capability's policy does not match the requested agent.
- The dispatcher's own gh reads (`task next` when it runs outside an agent,
  `status`) use a read-only capability that the broker writes to
  `/run/spare-change/dispatcher.cap` at start. Every write is denied for it.
- Owner actions (`task post`) run inside the broker container
  (`make post ...`) and call gh directly there; they never use the socket.
- Protocol: JSON lines, one request and one response per connection.
  Requests are limited to 2 MiB (each file 512 KiB, all files 1 MiB, argv
  64 KiB), responses to 8 MiB (stdout is truncated to fit). Unknown request
  fields are rejected. See `src/spare_change/protocol.py`.
- Logging: every decision is an event, `broker.allowed` or `broker.denied`,
  with the agent name, the command (for example `gh issue view`), the repo
  and the reason, plus one line in the broker's container log. Each event
  also carries a boolean `write` (for `gh api`, the method is not GET;
  otherwise the command is on the write list) and, for `gh api`, `method`:
  the effective HTTP method as the guard parsed it (`-X`/`--method`, else
  POST with `-f`, `-F` or `--input`, else GET). Bodies,
  argument values and tokens are never logged; output is redacted for
  token shapes and the token's value.
- git: the agent has no Git credentials. Clones and fetches of the public
  repos use plain https with no credential helper. The local git guard
  (`spare-change guard git`) denies only network writes (`git push`, which
  is not supported yet, `send-email`, `http-push`, `daemon`) and operations
  that execute configuration (`git config` writes, `--upload-pack`,
  `--receive-pack`, `--exec`, `clone --template`, `clone --config`,
  `--exec-path`, `--config-env`).
- `git -c KEY=VALUE` is allowed only when every pair is on an exact
  allow-list of hardening and display settings (the ones Claude Code passes
  on its own background git calls: `core.askPass=`,
  `core.hooksPath=/dev/null`, `core.fsmonitor=` or `false`,
  `protocol.ext.allow=never`, `protocol.file.allow=never`,
  `submodule.recurse=false`, `log.showSignature=false`,
  `safe.bareRepository=explicit`, `log.mailmap=false`, `gc.auto=0`,
  `maintenance.auto=false`, `diff.autoRefreshIndex=false`,
  `hook.NAME.enabled=false`, `format.pretty` without `!`, backticks or
  `$(`, `color.*` and `core.quotePath` with boolean-like values, and the one
  exact `core.alternateRefsCommand` string Claude Code sends), the
  subcommand only reads (status, log, diff, show, ls-files, ls-tree,
  rev-parse, rev-list, for-each-ref, cat-file, branch listing, symbolic-ref
  reads, config reads, merge-base, describe, blame, check-ignore), and any
  `-C` or `--git-dir` stays inside `~/workspace`. No key that names a
  program (sshCommand, pager, editor, credential.*, alias.*, gitProxy,
  diff.external, *.command, *.textconv) is accepted. The list is
  `GIT_C_EXACT` in `src/spare_change/guard.py`.
- Limit: capabilities separate agents by policy, not by operating-system
  isolation. All agents run as the same user in one container, so an agent
  that reads another agent's mngr env file or process environment can use
  that agent's capability. Keep only the agents you mean to run registered
  (`make agent-revoke`), and do not run a held agent next to an unheld one if
  that matters.

## Safety model

- The broker (above) is the GitHub boundary: the agent never holds the
  GitHub token, and every gh call is checked broker-side with the policy
  registered for the agent. The rules are data in
  `src/spare_change/guard.py` (`GH_READ`, `GH_WRITES`, `GH_NEVER`,
  `API_WRITES`, `API_NEVER`, git tables) and follow the "Modes" table.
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
  agent's own marked triage comment). Any `gh api` call to a host other
  than api.github.com is denied.
- Write commands have a flag allow list, so an unknown flag is denied, and
  extra checks: the target is an issue and not a PR (one read-only
  `gh api` call), the opt-in label is never added or removed, a label
  being added must already exist, closing needs a comment and reason "not planned", and only a comment that
  already carries the marker and was written by the token user may be
  edited, keeping the marker. `gh auth token` and `gh auth status
  --show-token` are denied.
- Labels: see the next section.
- The wrappers are first on PATH for login and interactive shells and for the
  agent (set with `--env PATH=...` at create). The dispatcher process itself
  does not use them, because mngr needs plain git. Calling `/usr/bin/gh`
  directly bypasses the broker but has no token.
- Tokens are never logged, and are redacted from events and error messages.
  The Claude token is passed to mngr by name only (`--pass-env`); see
  "Secrets" for where it is stored and who can read it.
- `dry_run` defaults to true. The config and skill are mounted read-only.

### Labels: agents never create them

No agent may create a label, in any mode, held or not, read-only or
one-issue. Every path an agent has to GitHub goes through the broker's
guard, and:

- `gh label create` and `gh label clone` are on `GH_NEVER`, checked before
  mode, hold or repo, so they are denied everywhere with nothing sent to
  GitHub. `gh label edit` and `gh label delete` already were.
- `gh api`: every non-GET call must match `API_WRITES`, which has two
  entries (POST `repos/O/R/issues/N/comments`, PATCH
  `repos/O/R/issues/comments/ID`). So POST `repos/O/R/labels`, PATCH or
  DELETE `repos/O/R/labels/NAME`, POST or PUT `repos/O/R/issues/N/labels`,
  PATCH `repos/O/R/issues/N` (a `labels` field) and POST `repos/O/R/issues`
  are all denied in every mode, including draft-pr. GitHub's REST
  issue-labels endpoint may create a label it does not know; that is not
  verified here, and does not matter, because agents cannot call it.
  `gh api graphql` (where `createLabel` lives) is denied, as are
  method-override headers, encoded or relative path segments and hosts
  other than api.github.com.
- Commands that take label names check them against `gh label list` first:
  `gh issue edit --add-label`, `gh pr create --label` and `gh pr edit
  --add-label` are denied when a named label does not exist in the repo
  (and when the list cannot be read), whatever gh itself would do with an
  unknown name. `gh issue create` and other label-taking commands are not on
  the allow list.
- The skill tells the agent to raise a missing label as an open question
  for the owner.

The only label the system creates is the attribution label, on the owner
path (see "Bot tag and attribution label"), which runs in the broker
container and is not reachable through the broker socket.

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
- The broker enforces the policy per agent, but agents share one user and
  container (see "GitHub broker", Limit). The token's own permissions are
  the same for every repo it covers.
- Comment mode has not been tried live: the guard rules are tested with fake
  gh and git answers only, and the skill's comment flow has not run against
  GitHub.
- `model` applies when the agent is created. mngr stores the agent command, so
  it should persist across stop and start; that has been read in the mngr
  source but not verified live.
- Whether the agent's own shells pick up the guard PATH depends on how Claude
  Code starts its shell; this is configured three ways but not verified live.

## CI

`.github/workflows/ci.yml` runs on every pull request and every push to
`main`, as five jobs. Each calls a script in `scripts/` so the same steps can
be read and run outside Actions:

| Job | What it does |
| --- | --- |
| `lint` | `scripts/ci-dev.sh lint`: builds the Containerfile `dev` stage with docker, then `ruff check` and `ruff format --check` with no network. |
| `test` | `scripts/ci-dev.sh test`: the same image, `pytest` with no network. The `dev` stage does not use the Claude Code binary, so CI never downloads it. |
| `shellcheck` | `scripts/ci-shellcheck.sh`: shellcheck on the shell scripts. |
| `gitleaks` | `scripts/ci-gitleaks.sh`: `scripts/gitleaks.sh history` with docker, using the image pinned by digest, over the full history. |
| `docker` | `scripts/fetch-claude.sh` (the binary cached with `actions/cache`, sha256 checked), then `scripts/ci-docker.sh`: validates `compose.yaml` plus `compose.docker.yaml`, builds the runtime image with `make build CONTAINER=docker`, and runs a dry-run smoke test with dummy secret files (see "Docker"). No real tokens. |

The workflow needs no secrets and has read-only `contents` permission. Actions
are pinned to commit SHAs; update the SHA and the version comment together.

A workflow cannot block merges by itself. The repository owner makes the checks
required with a ruleset on `main` (a repository setting, not part of this
repo). Run once as an admin of the repository:

```sh
gh api --method POST repos/theraccoonbear/spare-change/rulesets --input - <<'JSON'
{
  "name": "main requires CI",
  "target": "branch",
  "enforcement": "active",
  "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
  "rules": [
    {"type": "pull_request", "parameters": {
      "required_approving_review_count": 0,
      "dismiss_stale_reviews_on_push": false,
      "require_code_owner_review": false,
      "require_last_push_approval": false,
      "required_review_thread_resolution": false}},
    {"type": "required_status_checks", "parameters": {
      "strict_required_status_checks_policy": false,
      "required_status_checks": [
        {"context": "lint"},
        {"context": "test"},
        {"context": "shellcheck"},
        {"context": "gitleaks"}]}},
    {"type": "non_fast_forward"}
  ]
}
JSON
```

Run the workflow on a pull request first so the check names exist.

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
- Code takes the time as a parameter (`now`, `clock`, `ts`); only entry
  points read `spare_change.clock.now()`. In tests the real clock raises
  (`tests/conftest.py`): pass the time in, or use the `fixed_clock` fixture
  for an entry point. `@pytest.mark.real_clock` opts a test out.

## Layout

- `src/spare_change/`: the package. `cli.py` (entry point), `config.py`,
  `usage.py`, `decide.py`, `dispatcher.py`, `mngr.py`, `events.py`,
  `guard.py` (policy), `broker.py` (socket server, capabilities, token
  expiry), `client.py` (agent-side gh client), `protocol.py`, `ghexec.py`
  (where gh runs), `tokens.py` (secret files), `tasks.py`, `post.py`,
  `status.py`, `agent.py`, `paths.py`.
- `templates/`: the report, comment and agent prompt templates as plain
  Markdown with `{placeholder}` slots, loaded by `templates.py` (a missing
  file or an unknown placeholder is an error). The image keeps them in
  `/opt/spare-change/templates`.
- `quota.py`, `runner.py`, `errors.py`: the quota source and agent runner
  interfaces and their claude-code implementations.
- `tests/`: pytest suite and JSON fixtures.
- `guard/`: the gh (broker client) and git (local guard) wrapper scripts and
  the PATH snippet for shells.
- `scripts/`: owner-side helper scripts called by the Makefile.
- `host/`: scripts that run on the host, not in the container
  (`statusline-recorder.sh`).
- `skills/spare-change-triage/SKILL.md`: the agent's instructions.
- `config.toml`, `.env.example`, `Containerfile`, `compose.yaml`, `Makefile`.
- `claude.version`: the pinned Claude Code version and sha256.
- `docs/ROADMAP.md`: notes on what comes next.
- `docs/background.md`: the original planning brief, kept for context.
