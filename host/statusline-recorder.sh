#!/usr/bin/env bash
# Claude Code statusLine command that records subscription quota for the
# spare-change dispatcher, then prints the status line.
#
# Claude Code pipes a JSON payload to the statusLine command on every render.
# On Pro/Max plans it has a rate_limits object (five_hour and seven_day, each
# with used_percentage and resets_at in epoch seconds) once the session has had
# its first API response. This script copies only that object to
#
#     $HOME/.local/state/spare-change/host-usage/latest.json
#
# as {"source":"host-statusline","updated_at":<epoch>,"rate_limits":{...}}.
# Nothing else from the payload is written: no session id, paths or costs.
# The dispatcher container mounts that directory read-only.
#
# A new file is written only when it adds information:
#   - both five_hour.resets_at and seven_day.resets_at are numbers (Claude
#     Code drops a window from the payload once its reset time passes);
#   - the rate_limits differ from the recorded ones, so a re-render of an idle
#     session does not make old numbers look fresh;
#   - it is not older than the recorded reading: an earlier 5-hour window, or
#     the same window with a lower used percentage (usage only grows within a
#     window), is skipped. This keeps an idle second session from replacing
#     the reading of an active one.
#
# Status line output: if SPARE_CHANGE_STATUSLINE_NEXT is set, it is run as a
# shell command with the same payload on stdin, and its output and exit status
# are passed through. Otherwise, if ~/.config/spare-change/statusline-next.sh
# is executable, it is run the same way. Otherwise the model's display name is
# printed (an empty output leaves the status line blank).
#
# Config warning: the dispatcher writes
#
#     $HOME/.local/state/spare-change/dispatcher/dispatcher-status.json
#
# as {"config_ok":<bool>,"error_hash":...,"since":...,"updated_at":<epoch>}
# on every tick. When config_ok is false, the status line starts with
# "⚠ spare-change config invalid", or with "⚠ spare-change config invalid
# (stale)" when the file was last written more than 2 hours ago (the
# dispatcher may be down). A missing, unreadable or malformed file, or a
# valid config, adds nothing. The check is one jq call on a small file.
#
# Recording never fails the status line: every error there is ignored, and
# without jq nothing is recorded and no warning is shown.

payload=$(cat 2>/dev/null) || payload=""
tmp=""
trap 'rm -f "$tmp" 2>/dev/null' EXIT
trap 'exit 1' TERM INT

record() {
    command -v jq >/dev/null 2>&1 || return 0
    local dir="${HOME}/.local/state/spare-change/host-usage"
    local file="${dir}/latest.json"
    local old doc
    old=$(jq -c . "$file" 2>/dev/null) || old="null"
    [ -n "$old" ] || old="null"
    doc=$(printf '%s' "$payload" | jq -c --argjson old "$old" --argjson now "$(date +%s)" '
        def num: type == "number";
        def win($rl; $k): ($rl | if type == "object" then .[$k] else null end)
            | if type == "object" then . else {} end;
        (try .rate_limits catch null) as $rl
        | ($old | if type == "object" then .rate_limits else null end) as $prev
        | win($rl; "five_hour") as $n5 | win($rl; "seven_day") as $n7
        | win($prev; "five_hour") as $o5 | win($prev; "seven_day") as $o7
        | if (($n5.resets_at | num) and ($n7.resets_at | num)) | not then empty
          elif $rl == $prev then empty
          elif ($o5.resets_at | num) and $n5.resets_at < $o5.resets_at then empty
          elif $n5.resets_at == $o5.resets_at
               and ($n5.used_percentage | num) and ($o5.used_percentage | num)
               and $n5.used_percentage < $o5.used_percentage then empty
          elif $n7.resets_at == $o7.resets_at
               and ($n7.used_percentage | num) and ($o7.used_percentage | num)
               and $n7.used_percentage < $o7.used_percentage then empty
          else {source: "host-statusline", updated_at: $now, rate_limits: $rl}
          end
    ' 2>/dev/null) || return 0
    [ -n "$doc" ] || return 0
    mkdir -p "$dir" || return 0
    tmp=$(mktemp "${dir}/.latest.json.XXXXXX") || return 0
    # mktemp creates mode 0600; the container user must be able to read it.
    if printf '%s\n' "$doc" >"$tmp" && chmod 644 "$tmp" && mv -f "$tmp" "$file"; then
        tmp=""
    fi
    return 0
}

# Prints the config warning (no newline), or nothing.
config_warning() {
    command -v jq >/dev/null 2>&1 || return 0
    local file="${HOME}/.local/state/spare-change/dispatcher/dispatcher-status.json"
    [ -f "$file" ] || return 0
    jq -j --argjson stale 7200 '
        if type == "object" and .config_ok == false then
            "⚠ spare-change config invalid"
            + (if (.updated_at | type) == "number" and now - .updated_at <= $stale
               then "" else " (stale)" end)
            + " "
        else empty end
    ' "$file" 2>/dev/null || return 0
}

record >/dev/null 2>&1 || true
config_warning 2>/dev/null || true

next="${SPARE_CHANGE_STATUSLINE_NEXT:-}"
next_file="${HOME}/.config/spare-change/statusline-next.sh"
if [ -n "$next" ]; then
    printf '%s' "$payload" | sh -c "$next"
    exit $?
elif [ -x "$next_file" ]; then
    printf '%s' "$payload" | "$next_file"
    exit $?
fi

if command -v jq >/dev/null 2>&1; then
    printf '%s' "$payload" | jq -r '.model.display_name // empty' 2>/dev/null
fi
exit 0
