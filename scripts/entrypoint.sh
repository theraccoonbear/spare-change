#!/usr/bin/env bash
# Container entrypoint: validate env, write the mngr config, then run the
# dispatcher every INTERVAL_SECONDS until stopped.
#
# Environment (see .env.example): INTERVAL_SECONDS, DRY_RUN, AGENT_NAME,
# GH_TOKEN, TARGET_REPOS, WORK_LABEL, CLAUDE_CODE_OAUTH_TOKEN, thresholds.
set -uo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
dispatch="${DISPATCH_SCRIPT:-$script_dir/dispatch.sh}"

INTERVAL_SECONDS="${INTERVAL_SECONDS:-300}"
DRY_RUN="${DRY_RUN:-true}"
AGENT_NAME="${AGENT_NAME:-spare-change}"
WORK_LABEL="${WORK_LABEL:-agent-ok}"
TARGET_REPOS="${TARGET_REPOS:-}"
MNGR_HOST_DIR="${MNGR_HOST_DIR:-$HOME/.mngr}"
export INTERVAL_SECONDS DRY_RUN AGENT_NAME WORK_LABEL TARGET_REPOS MNGR_HOST_DIR

log() {
    printf 'timestamp=%s level=%s msg="%s"\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$1" "$2"
}

# redact <value>: "unset" for empty, otherwise "set(N chars)"; never the value.
redact() {
    if [[ -z "$1" ]]; then
        echo "unset"
    else
        echo "set(${#1} chars)"
    fi
}

validate() {
    local ok=0
    if ! [[ "$INTERVAL_SECONDS" =~ ^[0-9]+$ ]] || ((INTERVAL_SECONDS < 1)); then
        log ERROR "INTERVAL_SECONDS must be a positive integer, got '$INTERVAL_SECONDS'"
        ok=1
    fi
    if [[ "$DRY_RUN" != "true" && "$DRY_RUN" != "false" ]]; then
        log ERROR "DRY_RUN must be true or false, got '$DRY_RUN'"
        ok=1
    fi
    if [[ -z "$AGENT_NAME" ]]; then
        log ERROR "AGENT_NAME is empty"
        ok=1
    fi
    return "$ok"
}

summary() {
    log INFO "config AGENT_NAME=$AGENT_NAME INTERVAL_SECONDS=$INTERVAL_SECONDS DRY_RUN=$DRY_RUN WORK_LABEL=$WORK_LABEL TARGET_REPOS=${TARGET_REPOS:-unset}"
    log INFO "config START_MIN_WINDOW_ELAPSED=${START_MIN_WINDOW_ELAPSED:-90} START_MAX_WINDOW_USED=${START_MAX_WINDOW_USED:-80} WEEKLY_PACE_MARGIN=${WEEKLY_PACE_MARGIN:-0.30}"
    log INFO "config GH_TOKEN=$(redact "${GH_TOKEN:-}") CLAUDE_CODE_OAUTH_TOKEN=$(redact "${CLAUDE_CODE_OAUTH_TOKEN:-}")"
    [[ -n "${ANTHROPIC_API_KEY:-}" ]] && log WARN "ANTHROPIC_API_KEY is set; use the Max login token instead of an API key"
    [[ "$DRY_RUN" == "true" ]] && log INFO "DRY_RUN=true: the dispatcher logs decisions and never starts or stops the agent"
    return 0
}

# Write ~/.mngr/config.toml (profile pointer) and the profile settings.toml.
write_mngr_config() {
    local cfg="$MNGR_HOST_DIR/config.toml" profile profile_dir
    mkdir -p "$MNGR_HOST_DIR/profiles"
    profile="$(sed -n 's/^profile *= *"\(.*\)"$/\1/p' "$cfg" 2>/dev/null | head -n 1)"
    if [[ -z "$profile" ]]; then
        profile="spare-change"
        printf 'profile = "%s"\n' "$profile" > "$cfg"
    fi
    profile_dir="$MNGR_HOST_DIR/profiles/$profile"
    mkdir -p "$profile_dir"
    cat > "$profile_dir/settings.toml" <<TOML
[agent_types.claude]
auto_dismiss_dialogs_at_startup = true
update_policy = "NEVER"
TOML
    log INFO "wrote $profile_dir/settings.toml"
}

stop_requested=0
sleep_pid=""
# shellcheck disable=SC2329  # invoked via trap
on_term() {
    stop_requested=1
    [[ -n "$sleep_pid" ]] && kill "$sleep_pid" 2>/dev/null
    return 0
}
trap on_term TERM INT

main() {
    validate || exit 2
    summary
    write_mngr_config || { log ERROR "cannot write mngr config"; exit 2; }

    local rc
    while ((stop_requested == 0)); do
        bash "$dispatch" </dev/null
        rc=$?
        ((rc != 0)) && log WARN "dispatch tick exited with $rc; continuing"
        ((stop_requested == 1)) && break
        sleep "$INTERVAL_SECONDS" &
        sleep_pid=$!
        wait "$sleep_pid" 2>/dev/null
        sleep_pid=""
    done
    log INFO "stop requested; exiting"
    exit 0
}

main "$@"
