#!/usr/bin/env bash
# Render the autostart unit and check it with systemd-analyze, plus the ordering
# of the two compose starts. Writes nothing outside a temp dir; starts nothing.
set -euo pipefail

cd "$(dirname "$0")/.."
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

PODMAN=/usr/bin/podman scripts/autostart.sh render >"$tmp/spare-change.service"

if grep -q '@[A-Z]*@' "$tmp/spare-change.service"; then
    echo "FAIL: unfilled placeholder in rendered unit" >&2
    exit 1
fi
broker=$(grep -n 'up -d broker' "$tmp/spare-change.service" | head -n 1 | cut -d: -f1)
disp=$(grep -n 'up -d spare-change' "$tmp/spare-change.service" | head -n 1 | cut -d: -f1)
if [[ -z $broker || -z $disp || $broker -ge $disp ]]; then
    echo "FAIL: broker must start before the dispatcher" >&2
    exit 1
fi
echo "ok: rendered, broker (line $broker) before dispatcher (line $disp)"

timeout 60 systemd-analyze --user verify "$tmp/spare-change.service" </dev/null
echo "ok: systemd-analyze --user verify"
