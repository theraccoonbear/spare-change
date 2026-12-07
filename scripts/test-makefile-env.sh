#!/usr/bin/env bash
# Check that user-overridable Makefile variables honour the environment, not only
# the `make VAR=x` argument form, and what the review targets pass to compose.
# Uses `make -n`, or COMPOSE set to printf/printenv, so nothing is built or run.
set -euo pipefail

cd "$(dirname "$0")/.."

fail=0
check() {
    local desc=$1 want=$2 out=$3
    if grep -qF -- "$want" <<<"$out"; then
        echo "ok: $desc"
    else
        echo "FAIL: $desc: '$want' not in make -n output" >&2
        fail=1
    fi
}

out=$(DEV_IMAGE=localhost/env-override-dev:t timeout 60 make -n test </dev/null)
check "DEV_IMAGE from the environment (build)" "-t localhost/env-override-dev:t" "$out"
check "DEV_IMAGE from the environment (run)" "localhost/env-override-dev:t uv run" "$out"

out=$(IMAGE=localhost/env-override:t CONFIG=env-override.toml timeout 60 make -n check-config </dev/null)
check "IMAGE from the environment" "localhost/env-override:t" "$out"
check "CONFIG from the environment" "env-override.toml" "$out"

out=$(timeout 60 make -n test </dev/null)
check "DEV_IMAGE default" "localhost/spare-change-dev:latest" "$out"

# make review passes the host terminal's width and colour choice into exec -T.
out=$(timeout 60 make -n review REPO=o/c ALL=1 </dev/null)
check "review passes the width" "-e COLUMNS=\$(tput cols" "$out"
check "review passes the colour choice" "-e SPARE_CHANGE_COLOR=\$color" "$out"
# shellcheck disable=SC2016 # the literal recipe text, not an expansion
check "review honours NO_COLOR" '[ -z "${NO_COLOR-}" ]' "$out"
check "review passes ALL and REPO" '--repo "o/c" --all' "$out"

out=$(timeout 60 make COMPOSE="printf '[%s]\\n'" review </dev/null)
check "review without a TTY: no colour" "[SPARE_CHANGE_COLOR=never]" "$out"
check "review without a TTY: a width" "[COLUMNS=" "$out"
out=$(timeout 60 make COMPOSE="printf '[%s]\\n'" review COLOR=always </dev/null)
check "review COLOR=always" "[--color=always]" "$out"

# The compose provider banner is switched off for every target.
out=$(timeout 60 make COMPOSE='printenv PODMAN_COMPOSE_WARNING_LOGS' status </dev/null 2>/dev/null || true)
check "compose banner off" "false" "$out"

# REASON reaches review reject as one argument, quotes and all.
# shellcheck disable=SC2016 # a literal backquote, to show it is not run
reason='dup of "#2"; it'"'"'s `x`'
out=$(timeout 60 make COMPOSE="printf '[%s]\\n'" review-reject REPO=o/c ISSUE=3 REASON="$reason" </dev/null)
check "review-reject keeps quotes in REASON" "[$reason]" "$out"

exit "$fail"
