#!/usr/bin/env bash
# CI helper: scan the full git history with the gitleaks image pinned in
# scripts/gitleaks.sh, run by docker on the runner. The checkout must have the
# full history (fetch-depth: 0).
set -euo pipefail

cd "$(dirname "$0")/.."
CONTAINER=docker exec scripts/gitleaks.sh history
