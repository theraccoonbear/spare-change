#!/usr/bin/env bash
# Secret scanning with gitleaks in a container (no network, repo read-only).
#
#   scripts/gitleaks.sh staged    staged changes (the pre-commit hook)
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

case "${1:-}" in
    staged) scan=(git --staged) ;;
    history) scan=(git) ;;
    *)
        echo "usage: $0 staged|history" >&2
        exit 2
        ;;
esac

top=$(git rev-parse --show-toplevel)
# :ro mounts the repo read-only; :z lets the container read it under SELinux.
timeout 300 "$podman" run --rm --network=none -v "$top:/repo:ro,z" "$image" \
    "${scan[@]}" --redact --no-banner --verbose /repo </dev/null
