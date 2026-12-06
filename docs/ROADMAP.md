# Roadmap

Notes only. Nothing here is implemented yet, except the first host-side piece
named below. Comment mode (see README, "Modes") is implemented and enabled for
three repos; its first live run is listed below.

## Egress allowlist proxy

- The agent process can read the Claude token (Claude Code needs it; see
  README, "Secrets"). A prompt injection could try to send it, or anything
  else the agent can read, to an outside host.
- Mitigation: the `spare-change` service gets no direct internet access; its
  traffic goes through an HTTP(S) proxy (a third compose service) that allows
  only the hosts it needs: the Anthropic API and Claude login hosts, and
  github.com for plain https clones. The broker keeps its own direct access
  to api.github.com.
- To decide: CONNECT-only allowlisting by host name versus TLS inspection
  (not wanted), how mngr and Claude Code pick up `HTTPS_PROXY`, and logging
  of denied hosts as events.

## Host-side pieces

`host/statusline-recorder.sh` (see README, "Host quota recorder") is the first
piece that runs on the host rather than in the container. Toasts below need a
host-side component too; keep the same pattern: a small script in `host/`,
installed by the owner, that talks to the container only through files, with
read-only mounts or volume reads in one direction.

## Host toasts

- Goal: desktop notifications on Mac, Windows and Linux. Design to be done
  later; a small cross-platform notifier is preferred over per-OS scripts.
- A host-side watcher tails `~/.spare-change/events.jsonl`. It reads the file
  from the named volume (for example via `podman volume inspect` for the
  mount point, or a read-only export), never by giving the container access
  to the host.
- The container gets no access to host D-Bus or any notification socket.
- Events that toast: `task.picked`, `issue.commented` and `issue.closed`, a
  PR opened (future `pr.opened` event),
  `agent.started` and `agent.stopped` with their reasons, and `error`.
- Respect the dedupe already in the log (decisions are written only on
  change, plus an hourly heartbeat); add a quiet-hours setting on the host.
- Could live next to the status-line recorder in `host/`, with the same
  install and uninstall notes.

## Local dashboard

- Python, FastAPI or Starlette, server-sent events, no frontend build step
  (plain HTML plus a little JavaScript).
- Bound to 127.0.0.1 only. View-only at first.
- Shows:
  - the current issue and the agent's progress notes (`agent.note` events);
  - a live transcript tail from `mngr transcript`;
  - a usage graph of 5-hour and weekly usage against the configured
    thresholds;
  - recent dispatcher decisions with their reason codes;
  - the triage reports, rendered.

## Review inbox

- A queue of triage reports waiting for the owner.
- Actions per report: approve, edit, or discard. In comment-mode repos the
  agent already applies existing suggested labels and posts its comment;
  approving could, as a separate explicit step, add `agent-ok` or create
  labels the agent did not.
- Any write to GitHub from the inbox is done by the owner's action, not the
  agent's.
- First piece done: held runs (`agent create --hold`, see README "Held
  runs"). The agent's drafts and suggested labels wait as status `held`;
  `spare-change task post` is the owner's approve action. Still to come: a
  list of held items, edit and discard. Missing suggested labels are not
  created: the only label the system creates is the attribution label
  (`autonomy.attribution_label`), on the owner path.

## Comment mode, first live run

- Watch the first comments on exprforge, FunBunRun and Simcockify: wording,
  length, labels chosen, and that a re-triage edits the earlier comment
  instead of adding one.
- Check live that the guard's `gh api` reads (issue versus PR, comment
  author) work with the real token, and that `gh issue comment` prints the
  comment URL that `task done --comment-url` expects.
- Consider per-level tokens (one restricted to the comment-mode repos) so
  the per-repo limit does not rest on the guard alone.

## Draft-PR mode spike

- Repos have their own Containerfiles. To build and test them the agent
  needs a container runtime. Options to compare:
  - nested rootless podman inside the spare-change container (needs
    `/dev/fuse`, subuid/subgid ranges, and probably a relaxed seccomp or
    SELinux setting for the container);
  - mngr's docker provider, so each agent gets its own host.
- Mounting the host podman socket into the container is rejected: it would
  give the agent control of the host's containers.
- Super-Spaceguy-Shooter is written in BASIC and needs a BASIC toolchain
  (likely QB64) in whatever image builds it. It stays at `max_mode = "triage"`
  until the owner is closely involved.
- The gh guard rules for draft-pr mode already exist and are tested; they
  need a live trial with a token that has write access to one test repo
  first.
- Pushes go through the GitHub broker. The agent has no Git credentials and
  the local git guard denies every `git push`. Draft-PR pushes need a broker
  operation that receives the commits from the agent (for example a bundle
  of the agent branch), checks them against the push rules (agent branch
  only, never the default branch, no force, no deletes, no tags) and pushes
  with the token. The earlier local push rules (in `guard.py` before the
  broker change, with their tests) are the starting point.
- Non-draft PRs stay out of scope. If ever allowed, it is per repo and only
  where branch protection requires the owner's approval to merge.

## Docker CI build

- A CI job that builds the image with docker (not only podman) and runs
  `make test` and `make lint`, to keep the Containerfile portable.

## Model passthrough

- `spare-change agent create` passes `-- --model MODEL` to `mngr create`,
  which appends it to the claude command (checked in `mngr create --help` and
  the mngr_claude source). mngr stores the agent command, so it should apply
  after stop and start too. Verify both live once the agent is created, and
  decide how to change the model of an existing agent (probably destroy and
  recreate).

## Second harness

- The quota source and agent runner interfaces exist (README, "Harness
  interfaces"); only claude-code is implemented.
- The cheapest second harness to try is Codex through mngr: `MngrRunner` with
  a different `[agent] type` and `args`, `templates/AGENTS.md` as its
  instructions, and `NullQuota` (schedule-only mode) until its quota is
  readable.
- Gemini and Copilot: whether their quota or rate-limit state can be read at
  all is unverified.
- To do for any new harness: its own prompt messages (the current ones name
  the Claude skill), and a config route to choose the quota sources.
