#!/usr/bin/env bash
# Git pre-commit hook (installed by `make hooks` as a symlink): blocks the
# commit if gitleaks finds a secret in the staged changes.
set -euo pipefail
here=$(cd "$(dirname "$(readlink -f "$0")")" && pwd)
rc=0
"$here/gitleaks.sh" staged || rc=$?
case "$rc" in
    0) ;;
    1)
        echo "pre-commit: gitleaks reported a possible secret in the staged changes;" >&2
        echo "pre-commit: unstage it (git restore --staged FILE) and remove it." >&2
        exit 1
        ;;
    *)
        echo "pre-commit: the secret scan could not run (exit $rc); commit blocked." >&2
        exit 1
        ;;
esac
