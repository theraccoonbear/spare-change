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

out=$(CONTAINER=docker AGENT_UID=4242 timeout 60 make -n build </dev/null)
check "CONTAINER=docker builds with docker" "docker build -f Containerfile" "$out"
check "CONTAINER=docker passes AGENT_UID" "--build-arg AGENT_UID=4242" "$out"

# What recipes and scripts see in their environment.
# shellcheck disable=SC2016 # make expands $$VAR, not the shell
show_env='show-env: ; @echo "files=$$COMPOSE_FILE secrets=$$SPARE_CHANGE_SECRETS_DIR"'
out=$(env -u COMPOSE_FILE -u SPARE_CHANGE_SECRETS_DIR CONTAINER=docker XDG_CONFIG_HOME=/xdg \
    timeout 60 make -s --eval "$show_env" show-env </dev/null)
check "CONTAINER=docker selects the compose override" "files=compose.yaml:compose.docker.yaml" "$out"
check "CONTAINER=docker secret files dir" "secrets=/xdg/spare-change/secrets" "$out"
out=$(env -u COMPOSE_FILE -u SPARE_CHANGE_SECRETS_DIR CONTAINER=podman \
    timeout 60 make -s --eval "$show_env" show-env </dev/null)
check "CONTAINER=podman leaves compose alone" "files= secrets=" "$out"

out=$(CONTAINER=podman timeout 60 make -n build </dev/null)
if grep -qF -- "--build-arg AGENT_UID" <<<"$out"; then
    echo "FAIL: CONTAINER=podman passes AGENT_UID" >&2
    fail=1
else
    echo "ok: CONTAINER=podman keeps the image's default uid"
fi

exit "$fail"
