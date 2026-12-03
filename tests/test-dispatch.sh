#!/usr/bin/env bash
# Runs scripts/dispatch.sh against fixtures and agent states with DRY_RUN=true.
# A stub mngr on PATH fails loudly (and records the call) if ever invoked.
set -uo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
dispatch="$root/scripts/dispatch.sh"
fx="$root/tests/fixtures"

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
mkdir "$work/bin"
cat > "$work/bin/mngr" <<STUB
#!/usr/bin/env bash
echo "mngr \$*" >> "$work/mngr-called"
echo "FATAL: real mngr invoked by test: mngr \$*" >&2
exit 99
STUB
chmod +x "$work/bin/mngr"
export PATH="$work/bin:$PATH"

pass=0
fail=0

# run_case <label> <fixture> <state> <decision> <action> [VAR=value ...]
run_case() {
    local label="$1" fixture="$2" state="$3" want_d="$4" want_a="$5"
    shift 5
    local out rc
    out="$(env DRY_RUN=true USAGE_JSON_FILE="$fx/$fixture.json" MNGR_STATE="$state" "$@" \
        bash "$dispatch" </dev/null 2>&1)"
    rc=$?
    local lines
    lines="$(wc -l <<<"$out")"
    if [[ "$rc" -eq 0 && "$lines" -eq 1 \
        && "$out" == *" decision=$want_d "* && "$out" == *" action=$want_a "* \
        && "$out" == *" dry_run=true "* ]]; then
        echo "PASS $label"
        pass=$((pass + 1))
    else
        echo "FAIL $label (rc=$rc) want decision=$want_d action=$want_a got: $out"
        fail=$((fail + 1))
    fi
}

# run_error <label> <fixture> [VAR=value ...]
run_error() {
    local label="$1" fixture="$2"
    shift 2
    local out rc
    out="$(env DRY_RUN=true USAGE_JSON_FILE="$fx/$fixture.json" MNGR_STATE=RUNNING "$@" \
        bash "$dispatch" </dev/null 2>&1)"
    rc=$?
    if [[ "$rc" -ne 0 && "$(wc -l <<<"$out")" -eq 1 && "$out" == *" decision=ERROR reason="* ]]; then
        echo "PASS $label"
        pass=$((pass + 1))
    else
        echo "FAIL $label (rc=$rc) want decision=ERROR got: $out"
        fail=$((fail + 1))
    fi
}

# Decision matrix: fixture, expected decision. Checked against every state.
decisions=(
    "start START"
    "stop-window-reset STOP"
    "stop-weekly-ahead STOP"
    "keep KEEP"
    "boundary-el5-eq-min STOP"
    "boundary-el5-above-min START"
    "boundary-u5-eq-max KEEP"
    "boundary-u5-below-max START"
    "boundary-open-zero STOP"
    "boundary-uw-eq-elw KEEP"
    "boundary-uw-below-elw START"
    "boundary-uw-above-elw STOP"
)

for entry in "${decisions[@]}"; do
    read -r fixture decision <<<"$entry"
    for state in STOPPED RUNNING WAITING MISSING DONE REPLACED UNKNOWN; do
        action=none
        [[ "$state" == STOPPED && "$decision" == START ]] && action=start
        [[ ( "$state" == RUNNING || "$state" == WAITING ) && "$decision" == STOP ]] && action=stop
        run_case "$fixture/$state" "$fixture" "$state" "$decision" "$action"
    done
done

# Threshold overrides via env.
run_case "override/min-elapsed-96" start STOPPED STOP none START_MIN_WINDOW_ELAPSED=96
run_case "override/max-used-50" start STOPPED KEEP none START_MAX_WINDOW_USED=50
run_case "override/margin-0" boundary-uw-eq-elw STOPPED KEEP none WEEKLY_PACE_MARGIN=0

# No claude data: normal NODATA line, no action, exit 0, for every state.
for state in STOPPED RUNNING WAITING MISSING; do
    run_case "nodata/empty-sources/$state" empty-sources "$state" NODATA none
    run_case "nodata/missing-claude/$state" missing-claude "$state" NODATA none
done
out="$(DRY_RUN=true USAGE_JSON_FILE="$fx/empty-sources.json" MNGR_STATE=STOPPED bash "$dispatch" </dev/null 2>&1)"
if [[ "$out" != *ERROR* ]]; then
    echo "PASS nodata is not logged as ERROR"
    pass=$((pass + 1))
else
    echo "FAIL nodata logged as ERROR: $out"
    fail=$((fail + 1))
fi

# Error paths.
run_error "error/malformed-json" malformed
run_error "error/no-such-file" does-not-exist
run_error "error/bad-numeric" start START_MIN_WINDOW_ELAPSED=abc
run_error "error/bad-dry-run" start DRY_RUN=maybe

# Stdin mode.
out="$(DRY_RUN=true USAGE_JSON_FILE=- MNGR_STATE=STOPPED bash "$dispatch" <"$fx/start.json" 2>&1)"
if [[ "$out" == *" decision=START "* && "$out" == *" action=start "* ]]; then
    echo "PASS stdin"
    pass=$((pass + 1))
else
    echo "FAIL stdin: $out"
    fail=$((fail + 1))
fi

# `mngr usage` warning on stderr must not corrupt the JSON read from stdout.
cat > "$work/bin/mngr" <<STUB
#!/usr/bin/env bash
echo "warning: no usage data" >&2
echo '{"now":"x","since_seconds":0,"sources":[]}'
STUB
out="$(DRY_RUN=true MNGR_STATE=STOPPED bash "$dispatch" </dev/null 2>&1)"
if [[ "$out" == *" decision=NODATA "* ]]; then
    echo "PASS stderr warning from mngr usage ignored"
    pass=$((pass + 1))
else
    echo "FAIL stderr warning: $out"
    fail=$((fail + 1))
fi

# Live START: a single `mngr start NAME --resume-message TEXT` call, nothing else.
cat > "$work/bin/mngr" <<STUB
#!/usr/bin/env bash
echo "mngr \$*" >> "$work/mngr-live"
STUB
out="$(DRY_RUN=false USAGE_JSON_FILE="$fx/start.json" MNGR_STATE=STOPPED AGENT_NAME=a1 \
    bash "$dispatch" </dev/null 2>&1)"
want='mngr start a1 --resume-message continue where you left off'
if [[ "$out" == *" action=start "* && "$(cat "$work/mngr-live" 2>/dev/null)" == "$want" ]]; then
    echo "PASS live start is one mngr start --resume-message call"
    pass=$((pass + 1))
else
    echo "FAIL live start: out=$out calls=$(cat "$work/mngr-live" 2>/dev/null)"
    fail=$((fail + 1))
fi

# The stub must never have been called.
if [[ -e "$work/mngr-called" ]]; then
    echo "FAIL mngr was invoked:"
    head -5 "$work/mngr-called"
    fail=$((fail + 1))
else
    echo "PASS mngr never invoked"
    pass=$((pass + 1))
fi

echo "SUMMARY: $pass passed, $fail failed"
[[ "$fail" -eq 0 ]]
