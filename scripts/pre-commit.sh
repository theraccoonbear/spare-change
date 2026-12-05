#!/usr/bin/env bash
# Git pre-commit hook (installed by `make hooks` as a symlink): blocks the
# commit if gitleaks finds a secret in the staged changes.
set -euo pipefail
here=$(cd "$(dirname "$(readlink -f "$0")")" && pwd)
if ! "$here/gitleaks.sh" staged; then
    echo "pre-commit: gitleaks reported a possible secret in the staged changes;" >&2
    echo "pre-commit: unstage it (git restore --staged FILE) and remove it." >&2
    exit 1
fi
