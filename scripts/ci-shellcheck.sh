#!/usr/bin/env bash
# CI helper: run the runner's preinstalled shellcheck over the repository's shell
# scripts. Keep the list in step with SHELL_SCRIPTS in the Makefile.
# SHELL_SCRIPTS in the Makefile.
set -euo pipefail

scripts=(
    guard/gh guard/git guard/profile.sh host/statusline-recorder.sh
    scripts/*.sh
)

shellcheck --version | head -n 2
for f in "${scripts[@]}"; do
    echo "shellcheck $f"
    timeout 60 shellcheck -s bash "$f" </dev/null
done
