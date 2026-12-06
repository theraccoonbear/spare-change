#!/usr/bin/env bash
# Check that user-overridable Makefile variables honour the environment, not only
# the `make VAR=x` argument form. Uses `make -n`, so nothing is built or run.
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

exit "$fail"
