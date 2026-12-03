#!/usr/bin/env bash
# One tick of the Spare Change dispatcher.
#
# Reads Claude quota from `mngr usage --format json`, decides START / STOP /
# KEEP, looks up the agent state, and starts or stops the agent accordingly.
# When the snapshot has no claude source (empty "sources", as before any
# managed agent has run), the decision is NODATA and nothing is done; this is a
# normal line with exit 0. Malformed JSON is still an ERROR.
# Emits exactly one key=value log line per tick. A separate entrypoint loops it.
#
# Environment:
#   AGENT_NAME               agent to manage (default: spare-change)
#   START_MIN_WINDOW_ELAPSED percent of 5h window that must have elapsed (90)
#   START_MAX_WINDOW_USED    percent of 5h window that may be used (80)
#   WEEKLY_PACE_MARGIN       fraction of pace headroom required, 0..1 (0.30)
#   DRY_RUN                  true: log only, execute nothing (default: true)
#
# Test overrides:
#   USAGE_JSON_FILE          read usage JSON from this file ("-" for stdin)
#                            instead of calling `mngr usage`
#   MNGR_STATE               use this agent state instead of `mngr list`
set -euo pipefail

AGENT_NAME="${AGENT_NAME:-spare-change}"
START_MIN_WINDOW_ELAPSED="${START_MIN_WINDOW_ELAPSED:-90}"
START_MAX_WINDOW_USED="${START_MAX_WINDOW_USED:-80}"
WEEKLY_PACE_MARGIN="${WEEKLY_PACE_MARGIN:-0.30}"
DRY_RUN="${DRY_RUN:-true}"

ts="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

# Print the single ERROR line and exit non-zero.
fail() {
    local reason="${1//\"/\'}"
    reason="${reason//$'\n'/ }"
    printf 'timestamp=%s decision=ERROR reason="%s"\n' "$ts" "$reason"
    exit 1
}

is_number() {
    [[ "$1" =~ ^[0-9]+([.][0-9]+)?$ ]]
}

# decide <usage-json>
# Pure function: prints "DECISION el5 u5 open elw uw" (space separated) for the
# claude source, or nothing if there is no claude source. Fails on bad JSON.
decide() {
    local json="$1"
    jq -r \
        --argjson min_el "$START_MIN_WINDOW_ELAPSED" \
        --argjson max_used "$START_MAX_WINDOW_USED" \
        --argjson margin "$WEEKLY_PACE_MARGIN" '
        [.sources[] | select(.source == "claude")][0] // empty
        | (.five_hour.seconds_until_reset // 0) as $open
        | (.five_hour.elapsed_percentage // 0) as $el5
        | (.five_hour.used_percentage // 100) as $u5
        | (.seven_day.elapsed_percentage // 0) as $elw
        | (.seven_day.used_percentage // 100) as $uw
        | (if ($open <= 0 or $el5 <= $min_el or $uw > $elw) then "STOP"
           elif ($u5 < $max_used and $uw < $elw * (1 - $margin * (100 - $elw) / 100)) then "START"
           else "KEEP"
           end) as $d
        | [$d, $el5, $u5, $open, $elw, $uw] | map(tostring) | join(" ")
    ' <<<"$json"
}

# plan_action <decision> <state>
# Prints the action: start, stop or none.
plan_action() {
    local decision="$1" state="$2"
    case "$state" in
        STOPPED)
            [[ "$decision" == "START" ]] && echo start || echo none
            ;;
        RUNNING | WAITING)
            [[ "$decision" == "STOP" ]] && echo stop || echo none
            ;;
        *)
            echo none
            ;;
    esac
}

main() {
    local name var
    for var in START_MIN_WINDOW_ELAPSED START_MAX_WINDOW_USED WEEKLY_PACE_MARGIN; do
        is_number "${!var}" || fail "invalid numeric env $var=${!var}"
    done
    [[ "$DRY_RUN" == "true" || "$DRY_RUN" == "false" ]] || fail "DRY_RUN must be true or false"
    [[ -n "$AGENT_NAME" ]] || fail "AGENT_NAME is empty"
    name="$AGENT_NAME"

    local snapshot
    if [[ -n "${USAGE_JSON_FILE:-}" ]]; then
        if [[ "$USAGE_JSON_FILE" == "-" ]]; then
            snapshot="$(cat)" || fail "cannot read usage JSON from stdin"
        else
            snapshot="$(cat "$USAGE_JSON_FILE" 2>/dev/null)" || fail "cannot read usage file $USAGE_JSON_FILE"
        fi
    else
        # stderr carries warnings (for example "no usage data") and must not
        # be mixed into the JSON on stdout.
        local errfile
        errfile="$(mktemp)"
        snapshot="$(mngr usage --format json 2>"$errfile")" \
            || { local err; err="$(head -c 200 "$errfile")"; rm -f "$errfile"; fail "mngr usage failed: $err"; }
        rm -f "$errfile"
    fi

    local verdict
    verdict="$(decide "$snapshot" 2>&1)" || fail "bad usage JSON: ${verdict:0:200}"

    if [[ -z "$verdict" ]]; then
        printf 'timestamp=%s decision=NODATA state=n/a action=none dry_run=%s reason="no claude usage data yet"\n' \
            "$ts" "$DRY_RUN"
        return 0
    fi

    local decision el5 u5 open elw uw
    read -r decision el5 u5 open elw uw <<<"$verdict"

    local state
    if [[ -n "${MNGR_STATE:-}" ]]; then
        state="$MNGR_STATE"
    else
        local listing
        listing="$(mngr list --include "name == \"$name\"" --format json 2>&1)" \
            || fail "mngr list failed: ${listing:0:200}"
        state="$(jq -r '.agents[0].state // "MISSING"' <<<"$listing" 2>&1)" \
            || fail "bad mngr list JSON: ${state:0:200}"
    fi

    local action
    action="$(plan_action "$decision" "$state")"

    if [[ "$DRY_RUN" == "false" ]]; then
        case "$action" in
            start)
                mngr start "$name" --resume-message "continue where you left off" \
                    >/dev/null 2>&1 || fail "mngr start failed for $name"
                ;;
            stop)
                mngr stop "$name" >/dev/null 2>&1 || fail "mngr stop failed for $name"
                ;;
        esac
    fi

    printf 'timestamp=%s decision=%s state=%s action=%s dry_run=%s el5=%s u5=%s open=%s elw=%s uw=%s\n' \
        "$ts" "$decision" "$state" "$action" "$DRY_RUN" "$el5" "$u5" "$open" "$elw" "$uw"
}

main "$@"
