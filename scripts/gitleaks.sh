#!/usr/bin/env bash
# Secret scanning with gitleaks in a container (no network, nothing writable).
#
#   scripts/gitleaks.sh staged    staged changes (the pre-commit hook), as a patch piped to stdin
#   scripts/gitleaks.sh history   every commit in the repo's history
#
# The image is pinned by digest. To update: podman pull
# docker.io/zricethezav/gitleaks:latest, take the digest from
# `podman image inspect --format '{{.Digest}}'`, check `gitleaks version`,
# and update both lines below.
#   version: v8.30.1
set -euo pipefail

image=docker.io/zricethezav/gitleaks@sha256:b109bc5f8f76a38196a3e413704fc5b9e3c32360bce4e4b603bd6f45b3721dbb
podman=${CONTAINER:-podman}

# Exit code gitleaks uses for "leaks found". Its default (1) is also the code
# for errors, so a distinct value keeps the two apart (fail closed on errors).
leak_code=99

# Both modes avoid the container reading the repo's .git file: in a git
# worktree that file points into the main repo's .git/worktrees/, which a
# mount of the worktree does not include.
run() {
    timeout 300 "$podman" run --rm --network=none "$@" </dev/null
}

case "${1:-}" in
    staged)
        # The staged patch is produced on the host and piped to gitleaks,
        # so the container needs no repository mount at all.
        patch=$(mktemp)
        trap 'rm -f "$patch"' EXIT
        if ! git diff --cached --no-color --unified=0 >"$patch"; then
            echo "gitleaks.sh: could not produce the staged diff; failing closed" >&2
            exit 2
        fi
        if [ ! -s "$patch" ]; then
            echo "gitleaks.sh: nothing staged; nothing to scan" >&2
            exit 0
        fi
        rc=0
        timeout 300 "$podman" run --rm -i --network=none "$image" \
            stdin --exit-code "$leak_code" --redact --no-banner --verbose \
            <"$patch" || rc=$?
        ;;
    history)
        # Mount the common git dir (the same for the main checkout and any
        # worktree) read-only; gitleaks reads the history from it directly.
        gitdir=$(git rev-parse --path-format=absolute --git-common-dir)
        rc=0
        run -v "$gitdir:/gitdir:ro,z" "$image" \
            git --exit-code "$leak_code" --redact --no-banner --verbose \
            /gitdir || rc=$?
        ;;
    *)
        echo "usage: $0 staged|history" >&2
        exit 2
        ;;
esac

case "$rc" in
    0) ;;
    "$leak_code")
        echo "gitleaks.sh: possible secret found" >&2
        exit 1
        ;;
    *)
        echo "gitleaks.sh: gitleaks failed (exit $rc); failing closed" >&2
        exit 2
        ;;
esac
