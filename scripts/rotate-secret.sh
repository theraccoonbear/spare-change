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
set -euo pipefail

podman=${CONTAINER:-podman}
read -r -a compose <<<"${COMPOSE:-podman compose}"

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

printf '%s' "$value" | timeout 30 "$podman" secret create --replace "$secret" - >/dev/null
got=$(timeout 30 "$podman" secret inspect --showsecret --format '{{.SecretData}}' "$secret" \
    </dev/null | tr -d '\n' | wc -c)
if [ "$got" -ne "${#value}" ]; then
    echo "rotate: secret $secret has $got chars, expected ${#value}" >&2
    exit 1
fi
unset value
echo "secret $secret replaced ($got chars); recreating service $service"
timeout 300 "${compose[@]}" up -d --no-deps --force-recreate "$service" </dev/null
if [ "$service" = spare-change ]; then
    echo "note: existing mngr agents keep the old Claude token in their env file;"
    echo "      destroy and recreate them to use the new one."
fi
