#!/usr/bin/env bash
# CI helper: build the Containerfile dev stage with docker and run a tool in it
# with no network, as `make test` and `make lint` do locally.
#
#   scripts/ci-dev.sh test    pytest
#   scripts/ci-dev.sh lint    ruff check and ruff format --check
set -euo pipefail

image=localhost/spare-change-dev:ci
run() { timeout 600 docker run --rm --network=none "$image" "$@" </dev/null; }

case "${1:-}" in
    test | lint) ;;
    *)
        echo "usage: $0 test|lint" >&2
        exit 2
        ;;
esac

timeout 60 docker buildx version </dev/null
timeout 60 docker build --help </dev/null | grep -- --build-context
timeout 900 docker build --target dev -t "$image" -f Containerfile . </dev/null

case "$1" in
    test)
        run uv run --no-sync pytest
        ;;
    lint)
        run uv run --no-sync ruff check src tests
        run uv run --no-sync ruff format --check src tests
        ;;
esac
