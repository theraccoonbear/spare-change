# Spare Change

Uses otherwise-unused Claude Max quota for background work. A small
dispatcher runs in a container and starts or stops a Claude Code agent,
managed by [mngr](https://github.com/imbue-ai/mngr), based on how much of the
5-hour and weekly limits are left. The agent grooms and fixes issues labeled
`agent-ok` in your own repos and opens draft PRs only (see
`skills/groom-agent-ok/SKILL.md`).

## Prerequisites

- podman or docker, with the compose plugin (`podman compose` or
  `docker compose`). The Makefile uses podman by default; override with
  `make CONTAINER=docker ...` or `make COMPOSE="docker-compose" ...`.
- `make`, and bash plus jq on the host for `make test`.
- A Claude Max subscription, and a GitHub fine-grained token for the repos the
  agent may touch.

## Setup

1. `make setup` copies `.env.example` to `.env` (if absent) and builds the image.
2. On any machine with a browser, run `claude setup-token` and paste the token
   into `.env` as `CLAUDE_CODE_OAUTH_TOKEN`. It must be a Max login token, never
   an API key.
   - Unverified: whether mngr and the Claude statusline usage writer work with
     this token. If they do not, use the fallback: run `make up`, then
     `make shell`, run `claude` and log in interactively. The login is stored in
     `~/.claude` inside the named volume and survives restarts.
3. Fill in `GH_TOKEN` (fine-grained, only the target repos, Issues and Pull
   requests read/write, Contents read/write), `TARGET_REPOS` (comma-separated
   `owner/repo`) and optionally `WORK_LABEL`.
4. `make up` starts the dispatcher (still in dry-run mode, see below).
5. `make agent` creates the mngr agent inside the container. It passes
   `CLAUDE_CODE_OAUTH_TOKEN`, `GH_TOKEN`, `TARGET_REPOS` and `WORK_LABEL` and an
   initial message telling the agent to use the `groom-agent-ok` skill. It does
   not attach.
6. `make seed` sends one short prompt so `mngr usage` has data to report.
7. `make logs` follows the dispatcher. `make status` runs one tick on demand.
   `make attach` attaches to the agent's tmux session (detach with Ctrl-b d).

### From dry run to live

`DRY_RUN=true` is the default. The dispatcher logs the action it would take and
executes nothing. Watch `make logs` for a few ticks and check that the
decisions look right (`decision=`, `state=`, `action=`). Then set `DRY_RUN=false`
in `.env` and run `make up` again to recreate the container with the new value.

## How the start/stop decision works

Every `INTERVAL_SECONDS` (default 300) the dispatcher reads
`mngr usage --format json` and the agent state, then decides:

- STOP when the 5-hour window has reset or has not yet passed
  `START_MIN_WINDOW_ELAPSED` percent (default 90), or when weekly usage is ahead
  of the weekly pace line.
- START when 5-hour usage is below `START_MAX_WINDOW_USED` percent (default 80)
  and weekly usage is under the pace line, reduced by the `WEEKLY_PACE_MARGIN`
  headroom (default 0.30).
- KEEP otherwise.
- NODATA when `mngr usage` has no Claude data. Nothing is done.

The decision becomes an action only for a matching agent state: a STOPPED agent
on START runs `mngr start NAME --resume-message "continue where you left off"`;
a RUNNING or WAITING agent on STOP runs `mngr stop NAME`. Any other state is
left alone. Each tick prints one `key=value` line. Failing ticks are logged and
the loop continues.

## Safety notes

- Draft PRs only. The skill forbids marking PRs ready, merging, pushing to the
  default branch, force-pushing and touching repos outside `TARGET_REPOS`. A
  human decides what merges.
- Scope the GitHub token to the target repos only, with the minimum permissions
  listed above. The skill is a prompt-level rule; the token scope is the real
  boundary.
- The Claude token and `GH_TOKEN` live in `.env` (git-ignored) and in the
  container environment. Startup logs redact them.
- `DRY_RUN` defaults to `true`.
- The skill directory is mounted read-only into the container.

## Known limitations

- Usage data is only refreshed while an agent is running. While the agent is
  stopped, the dispatcher's used-percentages can be stale, and they do not
  include interactive Claude use on other machines.
- First run: until a mngr-managed agent has run once on a subscription login,
  `mngr usage` returns no sources and every tick logs `decision=NODATA`. Run
  `make agent` and `make seed` to produce data.
- The skill mount path `/home/agent/.claude/skills/groom-agent-ok` is the
  documented location for personal skills but has not been verified against a
  running agent here.

## Layout

- `scripts/dispatch.sh`: one dispatcher tick. `scripts/entrypoint.sh`: config
  and loop. `scripts/create-agent.sh`, `seed-usage.sh`, `attach.sh`: helpers for
  the Makefile targets.
- `Containerfile`, `compose.yaml`, `Makefile`, `.env.example`.
- `tests/`: `make test` runs the dispatcher against fixtures with a stub mngr.
