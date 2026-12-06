#!/usr/bin/env bash
# CI helper: Docker support end to end, on a runner with rootful Docker.
#
#   1. Print the docker, compose and buildx versions.
#   2. Validate compose.yaml + compose.docker.yaml (`docker compose config`)
#      and check what the override changes: secrets are files, not external,
#      and the dispatcher status mount has no U.
#   3. `make build CONTAINER=docker`: the runtime image, with the pinned
#      Claude Code binary that scripts/fetch-claude.sh fetched and verified
#      (the workflow caches it), and AGENT_UID set to the runner's uid.
#   4. Probe the :z and :U bind mount options on `docker run`.
#   5. Smoke test with dummy values, never real tokens: `make secrets-import`
#      from a throwaway .env, `make up` with DRY_RUN=true, then expect the
#      broker to start and read its secret file, the dispatcher to read its
#      secret file and log a decision line (or a clean ERROR line), and the
#      dispatcher status file to appear in the host dir. Then rotate the
#      GitHub secret with `make rotate-gh-token` and expect the recreated
#      broker to read the new value's length.
#
# Overwrites .env in the checkout and writes under $HOME, so it runs only
# where CI=true (GitHub Actions sets it).
set -euo pipefail

cd "$(dirname "$0")/.."
if [ "${CI:-}" != true ]; then
    echo "ci-docker: CI is not true; refusing to overwrite .env outside CI" >&2
    exit 2
fi

export CONTAINER=docker
work=${RUNNER_TEMP:-/tmp}/spare-change-docker-ci
export SPARE_CHANGE_SECRETS_DIR=$work/secrets
# The Makefile sets this for make targets; the direct docker compose calls
# below use -f instead.
compose=(docker compose -f compose.yaml -f compose.docker.yaml)
status_file=$HOME/.local/state/spare-change/dispatcher/dispatcher-status.json

# Dummy values. They only need a known length; none is a real token.
dummy_gh=dummy-gh-value-for-docker-ci
dummy_claude=dummy-claude-value-for-docker-ci
dummy_gh_rotated=dummy-gh-rotated-value-for-docker-ci

step() { echo "::group::$*"; }
endstep() { echo "::endgroup::"; }
fail() {
    echo "::error::$*"
    exit 1
}

cleanup() {
    status=$?
    if [ "$status" -ne 0 ]; then
        echo "--- dispatcher log (tail)"
        timeout 30 "${compose[@]}" logs --no-color --tail=60 spare-change </dev/null || true
        echo "--- broker log (tail)"
        timeout 30 "${compose[@]}" logs --no-color --tail=60 broker </dev/null || true
    fi
    timeout 120 "${compose[@]}" down -v </dev/null || true
    rm -rf "$work"
    exit "$status"
}
trap cleanup EXIT

mkdir -p "$work"
printf 'DRY_RUN=true\n' >.env

step "versions"
timeout 30 docker version --format 'docker client {{.Client.Version}} server {{.Server.Version}}' </dev/null
timeout 30 docker compose version </dev/null
timeout 30 docker buildx version </dev/null
echo "runner uid $(id -u)"
endstep

step "compose config"
timeout 60 "${compose[@]}" config -q </dev/null
cfg=$(timeout 60 "${compose[@]}" config --format json </dev/null)
for s in spare-change-gh-token spare-change-claude-token; do
    file=$(jq -r --arg s "$s" '.secrets[$s].file // empty' <<<"$cfg")
    external=$(jq -r --arg s "$s" '.secrets[$s].external // false' <<<"$cfg")
    [ "$file" = "$SPARE_CHANGE_SECRETS_DIR/$s" ] || fail "secret $s: file is '$file'"
    [ "$external" = false ] || fail "secret $s is still external"
    echo "secret $s -> $file"
done
mounts=$(jq -c '[.services["spare-change"].volumes[]
    | select(.target == "/var/lib/spare-change/dispatcher")]' <<<"$cfg")
echo "dispatcher status mount: $mounts"
[ "$(jq length <<<"$mounts")" -eq 1 ] || fail "expected one dispatcher status mount"
[ "$(jq -r '.[0].read_only // false' <<<"$mounts")" = false ] || fail "status mount is read-only"
endstep

step "build"
timeout 900 make build CONTAINER=docker </dev/null
uid=$(timeout 60 docker run --rm --entrypoint id localhost/spare-change:latest -u </dev/null)
echo "image agent uid $uid"
[ "$uid" = "$(id -u)" ] || fail "image agent uid $uid, runner uid $(id -u)"
endstep

step "mount options"
mkdir -p "$work/probe"
timeout 60 docker run --rm --entrypoint true -v "$work/probe:/probe:rw,z" \
    localhost/spare-change:latest </dev/null || fail "docker run rejects :z"
echo "docker run accepts :rw,z"
if out=$(timeout 60 docker run --rm --entrypoint true -v "$work/probe:/probe:rw,z,U" \
    localhost/spare-change:latest </dev/null 2>&1); then
    echo "docker run accepts :rw,z,U"
else
    echo "docker run rejects :rw,z,U: $out"
fi
endstep

step "secrets-import"
printf 'GH_TOKEN=%s\nCLAUDE_CODE_OAUTH_TOKEN=%s\n' "$dummy_gh" "$dummy_claude" >>.env
timeout 60 make secrets-import CONTAINER=docker </dev/null
grep -qE '^(GH_TOKEN|CLAUDE_CODE_OAUTH_TOKEN)=' .env && fail ".env still has token lines"
[ "$(stat -c %a "$SPARE_CHANGE_SECRETS_DIR")" = 700 ] || fail "secrets dir is not 0700"
for f in "$SPARE_CHANGE_SECRETS_DIR"/*; do
    [ "$(stat -c %a "$f")" = 600 ] || fail "$f is not 0600"
done
ls -ln "$SPARE_CHANGE_SECRETS_DIR"
endstep

# Wait up to $1 seconds for service $2's log to match ERE $3.
wait_log() {
    local deadline=$((SECONDS + $1))
    until timeout 30 "${compose[@]}" logs --no-color "$2" </dev/null 2>&1 | grep -qE -- "$3"; do
        [ "$SECONDS" -lt "$deadline" ] || fail "$2: no log line matching '$3' within $1 s"
        sleep 3
    done
}

step "smoke test"
timeout 300 make up CONTAINER=docker </dev/null
wait_log 120 broker "broker starting .* GH_TOKEN=set\(file, ${#dummy_gh} chars\)"
wait_log 120 spare-change "CLAUDE_CODE_OAUTH_TOKEN=set\(file, ${#dummy_claude} chars\)"
wait_log 240 spare-change ' decision=[A-Z]+ | level=ERROR '
timeout 30 "${compose[@]}" logs --no-color spare-change </dev/null |
    grep -E ' decision=[A-Z]+ | level=ERROR ' | head -n 3
deadline=$((SECONDS + 60))
until [ -s "$status_file" ]; do
    [ "$SECONDS" -lt "$deadline" ] || fail "no dispatcher status file at $status_file"
    sleep 3
done
echo "dispatcher status file: $(cat "$status_file")"
ls -ln "$status_file"
endstep

step "rotate-gh-token"
printf '%s\n' "$dummy_gh_rotated" | timeout 300 make rotate-gh-token CONTAINER=docker
wait_log 120 broker "GH_TOKEN=set\(file, ${#dummy_gh_rotated} chars\)"
echo "recreated broker reads the rotated secret file"
endstep

echo "docker smoke test passed"
