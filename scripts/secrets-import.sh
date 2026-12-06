#!/usr/bin/env bash
# Move the two tokens from .env into podman secrets (or, with CONTAINER=docker,
# into secret files; see scripts/secret-store.sh).
#
#   scripts/secrets-import.sh [ENV_FILE]     (default: .env)
#
# For each of CLAUDE_CODE_OAUTH_TOKEN and GH_TOKEN found in ENV_FILE:
#   1. create (or replace) the secret from the value, on stdin;
#   2. verify that the secret exists and has the same length;
# and only when every token found was verified, remove those lines from
# ENV_FILE. Other lines (DRY_RUN and so on) are kept. No value is printed:
# the script reports names and lengths only.
set -euo pipefail

env_file=${1:-.env}
# shellcheck source=/dev/null
. "$(dirname "${BASH_SOURCE[0]}")/secret-store.sh"

declare -A secret_for=(
    [CLAUDE_CODE_OAUTH_TOKEN]=spare-change-claude-token
    [GH_TOKEN]=spare-change-gh-token
)

if [ ! -f "$env_file" ]; then
    echo "secrets-import: $env_file not found" >&2
    exit 2
fi

# Value of VAR from the env file (last assignment wins), without surrounding
# quotes. Printed only into a command substitution.
value_of() {
    local line
    line=$(grep -E "^$1=" "$env_file" | tail -n 1 || true)
    line=${line#*=}
    line=${line%$'\r'}
    case "$line" in
        \"*\") line=${line:1:${#line}-2} ;;
        \'*\') line=${line:1:${#line}-2} ;;
    esac
    printf '%s' "$line"
}

verified=()
for var in CLAUDE_CODE_OAUTH_TOKEN GH_TOKEN; do
    secret=${secret_for[$var]}
    value=$(value_of "$var")
    if [ -z "$value" ]; then
        if secret_exists "$secret"; then
            echo "$var: not in $env_file; $(secret_where "$secret") already exists ($(secret_length "$secret") chars)"
        else
            echo "$var: not in $env_file and no $(secret_where "$secret"); set it with make rotate-*-token" >&2
        fi
        continue
    fi
    printf '%s' "$value" | secret_put "$secret"
    got=$(secret_length "$secret")
    if [ "$got" -ne "${#value}" ]; then
        echo "$var: $(secret_where "$secret") has $got chars, expected ${#value}; $env_file left unchanged" >&2
        exit 1
    fi
    echo "$var: stored as $(secret_where "$secret") (${#value} chars, verified)"
    verified+=("$var")
done
unset value

if [ "${#verified[@]}" -eq 0 ]; then
    echo "nothing to remove from $env_file"
    exit 0
fi

pattern=$(IFS='|'; printf '^(%s)=' "${verified[*]}")
tmp=$(mktemp "${env_file}.XXXXXX")
chmod 600 "$tmp"
grep -v -E "$pattern" "$env_file" >"$tmp" || true
mv "$tmp" "$env_file"
echo "removed ${verified[*]} from $env_file; kept $(grep -c -v -E '^[[:space:]]*(#|$)' "$env_file" || true) other setting lines"
