#!/usr/bin/env bash
# Attach to the agent's tmux session (run via `make attach`).
set -euo pipefail

AGENT_NAME="${AGENT_NAME:-spare-change}"
exec mngr connect "$AGENT_NAME"
