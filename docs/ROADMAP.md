# Roadmap

Notes only. Nothing here is implemented yet, except the first host-side piece
named below.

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
- Events that toast: `task.picked`, a PR opened (future `pr.opened` event),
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
- Actions per report: approve, edit, or discard. Approving could, as a
  separate explicit step, apply the suggested labels or add `agent-ok`.
- Any write to GitHub from the inbox is done by the owner's action, not the
  agent's.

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
- The guard rules for draft-pr mode already exist and are tested; they need a
  live trial with a token that has write access to one test repo first.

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
