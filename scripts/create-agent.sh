#!/usr/bin/env bash
# Create the managed agent inside the container (run via `make agent`).
# Needs credentials in the container environment; never started automatically.
set -euo pipefail

AGENT_NAME="${AGENT_NAME:-spare-change}"
WORK_LABEL="${WORK_LABEL:-agent-ok}"
export WORK_LABEL
workspace="$HOME/workspace"

mkdir -p "$workspace"
cd "$workspace"
if [[ ! -d .git ]]; then
    git init -q
    git -c user.name=spare-change -c user.email=spare-change@localhost \
        commit -q --allow-empty -m "Initial workspace"
fi

message="Use the groom-agent-ok skill to work the issues labeled $WORK_LABEL in TARGET_REPOS. Open draft PRs only."

pass=()
for var in CLAUDE_CODE_OAUTH_TOKEN GH_TOKEN TARGET_REPOS WORK_LABEL; do
    pass+=(--pass-env "$var")
done

exec mngr create "$AGENT_NAME" --type claude --transfer none --no-ensure-clean \
    --no-connect --yes "${pass[@]}" --message "$message"
