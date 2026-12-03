#!/usr/bin/env bash
# Send one short prompt to the agent so `mngr usage` has data (run via `make seed`).
set -euo pipefail

AGENT_NAME="${AGENT_NAME:-spare-change}"
mngr message "$AGENT_NAME" --message "Reply with the single word ok. Do not use any tools."
