#!/usr/bin/env bash
# Create a mngr agent with its own broker capability.
#
#   scripts/agent-create.sh [--name NAME] [--one-issue OWNER/REPO#N] [--hold] [--model M]
#
# 1. In the broker container, register the agent (name, hold, one-issue
#    target). The broker prints a new capability; it is kept in a shell
#    variable and never printed here.
# 2. In the spare-change container, run `spare-change agent create` with the
#    capability passed by name (podman exec --env NAME reads it from this
#    environment, so it is not on any command line). agent create checks with
#    the broker that the capability matches the requested agent and passes it
#    to the agent by name.
#
# Registering in the broker container is the owner's step: an agent cannot
# create or widen its own capability.
set -euo pipefail

# COMPOSE may hold several words ("podman compose").
read -r -a compose <<<"${COMPOSE:-podman compose}"
reg_args=()
create_args=()
while [ $# -gt 0 ]; do
    case "$1" in
        --name | --one-issue)
            [ $# -ge 2 ] || { echo "agent-create: $1 needs a value" >&2; exit 2; }
            reg_args+=("$1" "$2")
            create_args+=("$1" "$2")
            shift 2
            ;;
        --model)
            [ $# -ge 2 ] || { echo "agent-create: $1 needs a value" >&2; exit 2; }
            create_args+=("$1" "$2")
            shift 2
            ;;
        --hold)
            reg_args+=("--hold")
            create_args+=("--hold")
            shift
            ;;
        *)
            echo "agent-create: unknown argument $1" >&2
            exit 2
            ;;
    esac
done

cap=$(timeout 60 "${compose[@]}" exec -T broker spare-change broker register "${reg_args[@]}" </dev/null)
if [ -z "$cap" ]; then
    echo "agent-create: the broker returned no capability" >&2
    exit 1
fi
SPARE_CHANGE_CAPABILITY=$cap
export SPARE_CHANGE_CAPABILITY
unset cap
timeout 600 "${compose[@]}" exec -T -e SPARE_CHANGE_CAPABILITY spare-change \
    spare-change agent create "${create_args[@]}" </dev/null
