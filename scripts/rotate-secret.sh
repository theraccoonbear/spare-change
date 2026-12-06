#!/usr/bin/env bash
# Replace one token and restart only the service that uses it.
#
#   scripts/rotate-secret.sh gh       GitHub token -> secret spare-change-gh-token,
#                                     recreates the broker service
#   scripts/rotate-secret.sh claude   Claude token -> secret spare-change-claude-token,
#                                     recreates the spare-change service
#
# The new value is read from a hidden prompt when stdin is a terminal,
# otherwise from the first line of stdin. It is never printed. A plain
# restart keeps the old secret mounted; the service is recreated so the new
# one is mounted.
#
# The secret is a podman secret, or with CONTAINER=docker a secret file (see
# scripts/secret-store.sh). With docker, COMPOSE_FILE defaults to
# compose.yaml:compose.docker.yaml, as the Makefile sets it.
set -euo pipefail

# shellcheck source=/dev/null
. "$(dirname "${BASH_SOURCE[0]}")/secret-store.sh"
read -r -a compose <<<"${COMPOSE:-${CONTAINER:-podman} compose}"
if [ "$(secret_backend)" = file ]; then
    export COMPOSE_FILE=${COMPOSE_FILE:-compose.yaml:compose.docker.yaml}
fi

case "${1:-}" in
    gh)
        secret=spare-change-gh-token
        service=broker
        label="GitHub token"
        ;;
    claude)
        secret=spare-change-claude-token
        service=spare-change
        label="Claude token (from claude setup-token)"
        ;;
    *)
        echo "usage: $0 gh|claude" >&2
        exit 2
        ;;
esac

if [ -t 0 ]; then
    read -r -s -p "New $label: " value
    echo
else
    IFS= read -r value || true
fi
value=${value%$'\r'}
if [ -z "$value" ]; then
    echo "rotate: no value given; nothing changed" >&2
    exit 2
fi
case "$1:$value" in
    gh:github_pat_* | gh:ghp_* | claude:sk-ant-*) ;;
    *) echo "rotate: warning: the value does not look like a $label" >&2 ;;
esac

printf '%s' "$value" | secret_put "$secret"
got=$(secret_length "$secret")
if [ "$got" -ne "${#value}" ]; then
    echo "rotate: $(secret_where "$secret") has $got chars, expected ${#value}" >&2
    exit 1
fi
unset value
echo "$(secret_where "$secret") replaced ($got chars); recreating service $service"
timeout 300 "${compose[@]}" up -d --no-deps --force-recreate "$service" </dev/null
if [ "$service" = spare-change ]; then
    echo "note: existing mngr agents keep the old Claude token in their env file;"
    echo "      destroy and recreate them to use the new one."
fi
