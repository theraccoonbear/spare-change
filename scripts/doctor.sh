#!/usr/bin/env bash
# Health check for a Spare Change install. Non-interactive and read-only: it
# changes nothing, starts nothing and never prints a token.
#
#   scripts/doctor.sh      (also ./setup.sh doctor and make doctor)
#
# Each check prints one line, ✓ (fine), ⚠ (worth a look) or ✗ (broken), and
# for ⚠ and ✗ a one-line fix. Exits 1 if any check is ✗, else 0.
#
# Runtime: CONTAINER (podman or docker) if set, else podman if installed, else
# docker. Portable: bash 3.2 (macOS) and bash 4+.
set -uo pipefail

SC_REPO=$(cd "$(dirname "$0")/.." && pwd)
# shellcheck source=/dev/null
. "$SC_REPO/scripts/setup-lib.sh"
set -f

failures=0
warnings=0
pass() { printf '\342\234\223 %s\n' "$1"; }
warn() {
    printf '\342\232\240 %s\n' "$1"
    printf '    fix: %s\n' "$2"
    warnings=$((warnings + 1))
}
fail() {
    printf '\342\234\227 %s\n' "$1"
    printf '    fix: %s\n' "$2"
    failures=$((failures + 1))
}

SC_TMP=$(umask 077 && mktemp -d "${TMPDIR:-/tmp}/spare-change-doctor.XXXXXX")
trap 'rm -rf "$SC_TMP"' EXIT
trap 'exit 130' INT TERM

# json_get FILE KEY: the scalar value of KEY (the first one in the file), as
# text; "null" and absent give nothing. jq when installed, else a sed fallback
# that is good enough for the small flat files read here.
json_get() {
    if command -v jq >/dev/null 2>&1; then
        jq -r --arg k "$2" '[.. | objects | select(has($k)) | .[$k]][0] | if . == null then empty else . end' "$1" 2>/dev/null
    else
        tr ',{}' '\n' <"$1" 2>/dev/null |
            sed -n "s/^[[:space:]]*\"$2\"[[:space:]]*:[[:space:]]*\"\{0,1\}\([^\"]*\)\"\{0,1\}[[:space:]]*\$/\1/p" |
            head -n 1 | sed 's/^null$//'
    fi
}

mk() {
    run_t "$1" make --no-print-directory -s -C "$SC_REPO" CONTAINER="$SC_RUNTIME" "${@:2}" </dev/null
}

# --- runtime and compose ------------------------------------------------------

SC_RUNTIME=$(sc_detect_runtime)
have_runtime=0
if [ -z "$SC_RUNTIME" ] || ! command -v "$SC_RUNTIME" >/dev/null 2>&1; then
    fail "container runtime: none found (podman or docker)" "install podman (README, \"Prerequisites\"), then ./setup.sh"
    SC_RUNTIME=${SC_RUNTIME:-podman}
else
    have_runtime=1
    pass "container runtime: $(sc_version_of "$SC_RUNTIME" --version)"
fi
sc_set_compose "$SC_RUNTIME"
compose_ok=0
if [ "$have_runtime" -eq 1 ]; then
    v=$(sc_compose_version)
    if [ -n "$v" ]; then
        compose_ok=1
        pass "compose: $v"
    else
        fail "compose: '${SC_COMPOSE[*]} version' failed" "install podman-compose (or the docker compose plugin)"
    fi
    if [ "$SC_RUNTIME" = docker ] && ! sc_docker_supported; then
        fail "docker selected, but this checkout has no Docker support" "use podman, or update once Docker support (PR #33) is merged"
    fi
fi

# --- secrets (names only) --------------------------------------------------------

if [ "$have_runtime" -eq 1 ]; then
    for pair in "$SC_SECRET_CLAUDE:rotate-claude-token" "$SC_SECRET_GH:rotate-gh-token"; do
        name=${pair%%:*}
        if sc_secret_exists "$name"; then
            pass "secret $name exists"
        else
            fail "secret $name missing" "make ${pair#*:} (or ./setup.sh --from claude)"
        fi
    done
else
    warn "secrets: not checked (no runtime)" "install a container runtime first"
fi

# --- containers --------------------------------------------------------------------

broker_state=""
disp_state=""
if [ "$have_runtime" -eq 1 ]; then
    broker_state=$(sc_service_state broker)
    disp_state=$(sc_service_state spare-change)
    for pair in "broker:$broker_state" "spare-change:$disp_state"; do
        svc=${pair%%:*}
        st=${pair#*:}
        if [ "$st" = running ]; then
            pass "container $svc: running"
        else
            fail "container $svc: ${st:-not created}" "make up (logs: make logs / make broker-logs)"
        fi
    done
fi

# --- GitHub token, via the broker -------------------------------------------------
# `spare-change broker info` asks the broker over its socket, from the
# dispatcher container (which holds a broker capability). The reply has the
# token's expiry, never the token.

if [ "$broker_state" = running ] && [ "$disp_state" = running ] && [ "$compose_ok" -eq 1 ]; then
    if run_t 60 "${SC_COMPOSE[@]}" exec -T spare-change spare-change broker info \
        </dev/null >"$SC_TMP/info" 2>/dev/null && grep -q '"token"' "$SC_TMP/info"; then
        days=$(json_get "$SC_TMP/info" days_left)
        expires=$(json_get "$SC_TMP/info" expires)
        terr=$(json_get "$SC_TMP/info" error | head -c 200)
        case "$days" in *[!0-9-]*) days="" ;; esac
        if [ -n "$terr" ]; then
            fail "GitHub token: the broker's check failed: $terr" "create a new token, then make rotate-gh-token"
        elif [ -z "$days" ]; then
            warn "GitHub token: no expiry known yet (not checked, or a token without expiry)" "wait for the broker's next check, or set an expiry on the token"
        elif [ "$days" -lt 0 ]; then
            fail "GitHub token: expired ($expires)" "create a new token, then make rotate-gh-token"
        elif [ "$days" -le 14 ]; then
            warn "GitHub token: expires in $days days ($expires)" "create a new token soon, then make rotate-gh-token"
        else
            pass "GitHub token: valid, $days days to expiry ($expires)"
        fi
    else
        fail "GitHub token: spare-change broker info failed" "make broker-logs; check the broker"
    fi
else
    warn "GitHub token: skipped (broker or dispatcher not running)" "make up, then run doctor again"
fi

# --- config ------------------------------------------------------------------------

image_ok=0
if [ "$have_runtime" -eq 1 ] && sc_image_exists; then
    image_ok=1
fi
if [ ! -f "$SC_REPO/config.toml" ]; then
    fail "config.toml missing" "./setup.sh --from config"
elif [ "$image_ok" -eq 1 ]; then
    if mk 120 check-config CONFIG=config.toml >"$SC_TMP/check" 2>&1; then
        pass "config.toml valid (make check-config)"
    else
        fail "config.toml invalid: $(grep -v '^[[:space:]]*$' "$SC_TMP/check" | tail -n 1 | head -c 200)" "edit config.toml, then make check-config"
    fi
else
    warn "config.toml: not validated (no image to run the check in)" "make build, then make check-config"
fi
status_file=$SC_DISPATCHER_DIR/dispatcher-status.json
if [ -r "$status_file" ]; then
    if [ "$(json_get "$status_file" config_ok)" = false ]; then
        fail "dispatcher reports config_invalid since $(json_get "$status_file" since)" "fix config.toml (make check-config); the dispatcher re-reads it every tick"
    fi
fi

# --- image and Claude Code binary ----------------------------------------------------

if [ "$image_ok" -eq 1 ]; then
    pass "image $SC_IMAGE built"
elif [ "$have_runtime" -eq 1 ]; then
    fail "image $SC_IMAGE not built" "make build"
fi
version=$(sc_pin CLAUDE_CODE_VERSION)
want=$(sc_pin CLAUDE_CODE_SHA256)
cache_dir=$("$BASH" "$SC_REPO/scripts/fetch-claude.sh" --print-dir 2>/dev/null </dev/null)
if [ -z "$cache_dir" ] || [ ! -f "$cache_dir/claude" ]; then
    fail "Claude Code $version: not cached" "make fetch-claude (or make build)"
else
    got=$(sc_sha256 "$cache_dir/claude" 2>/dev/null)
    if [ -z "$got" ]; then
        warn "Claude Code $version: cached, not verified (no sha256sum or shasum)" "install coreutils"
    elif [ "$got" = "$want" ]; then
        pass "Claude Code $version: cached and verified ($cache_dir)"
    else
        fail "Claude Code $version: cached file fails sha256" "make fetch-claude (it moves the bad file aside)"
    fi
fi

# --- host dirs ---------------------------------------------------------------------

for d in "$SC_HOST_USAGE_DIR" "$SC_DISPATCHER_DIR"; do
    if [ -d "$d" ] && [ -r "$d" ] && [ -x "$d" ]; then
        pass "host dir $d"
    else
        fail "host dir $d missing or unreadable" "make host-dir"
    fi
done

# --- status-line recorder --------------------------------------------------------------

recorder_cmd=""
if [ -r "$SC_CLAUDE_SETTINGS" ] && command -v jq >/dev/null 2>&1; then
    recorder_cmd=$(jq -r '.statusLine.command // empty' "$SC_CLAUDE_SETTINGS" 2>/dev/null)
fi
case "$recorder_cmd" in
    *statusline-recorder.sh*) pass "status-line recorder installed" ;;
    *) warn "status-line recorder not installed (optional; quota then comes from mngr only)" "./setup.sh --from host" ;;
esac
usage_file=$SC_HOST_USAGE_DIR/latest.json
if [ -r "$usage_file" ]; then
    updated=$(json_get "$usage_file" updated_at)
    case "$updated" in
        "" | *[!0-9]*) warn "host usage data: unreadable timestamp" "open an interactive Claude Code session" ;;
        *)
            age=$((($(sc_now) - updated) / 60))
            if [ "$age" -le 30 ]; then
                pass "host usage data: $age min old"
            else
                warn "host usage data: $age min old (stale after 30)" "open an interactive Claude Code session to refresh it"
            fi
            ;;
    esac
else
    warn "host usage data: none yet" "open an interactive Claude Code session (needs the recorder and jq)"
fi

# --- last decision and DRY_RUN ---------------------------------------------------------

if [ "$disp_state" = running ] && [ "$compose_ok" -eq 1 ]; then
    line=$(run_t 60 "${SC_COMPOSE[@]}" logs --tail=300 spare-change </dev/null 2>&1 | grep 'decision=' | tail -n 1)
    if [ -z "$line" ]; then
        warn "dispatcher: no decision logged yet" "wait one tick, or make tick"
    else
        dec=$(printf '%s\n' "$line" | sed -n 's/.*decision=\([^ ]*\).*/\1/p')
        act=$(printf '%s\n' "$line" | sed -n 's/.* action=\([^ ]*\).*/\1/p')
        reasons=$(printf '%s\n' "$line" | sed -n 's/.* reasons=\([^ ]*\).*/\1/p')
        ts=$(printf '%s\n' "$line" | sed -n 's/.*timestamp=\([^ ]*\).*/\1/p')
        case ",$reasons," in
            *,config_invalid,*) fail "dispatcher: last decision $dec at $ts, config_invalid" "fix config.toml (make check-config)" ;;
            *) pass "dispatcher: last decision $dec, action $act at $ts (reasons: ${reasons:-none})" ;;
        esac
    fi
fi
dry=""
src=""
if [ -f "$SC_REPO/.env" ]; then
    dry=$(sed -n 's/^DRY_RUN=//p' "$SC_REPO/.env" | tail -n 1)
    src=".env"
fi
if [ -z "$dry" ] && [ -f "$SC_REPO/config.toml" ]; then
    dry=$(sed -n 's/^dry_run *= *\([a-z]*\).*/\1/p' "$SC_REPO/config.toml" | head -n 1)
    src="config.toml"
fi
case "$(sc_lower "${dry:-}")" in
    true | 1 | yes) pass "DRY_RUN: true ($src): decisions are logged, nothing is started or stopped" ;;
    false | 0 | no) pass "DRY_RUN: false ($src): live, the dispatcher starts and stops the agent" ;;
    *) warn "DRY_RUN: unknown" "set DRY_RUN=true in .env" ;;
esac

# --- disk space ---------------------------------------------------------------------------

store=""
if [ "$have_runtime" -eq 1 ]; then
    if [ "$SC_RUNTIME" = podman ]; then
        store=$(run_t 30 podman info --format '{{.Store.GraphRoot}}' </dev/null 2>/dev/null)
    else
        store=$(run_t 30 docker info --format '{{.DockerRootDir}}' </dev/null 2>/dev/null)
    fi
fi
cache_root=${CLAUDE_CACHE_ROOT:-${XDG_CACHE_HOME:-$HOME/.cache}/spare-change/claude}
for pair in "image store:${store:-}" "Claude Code cache:$cache_root"; do
    label=${pair%%:*}
    path=${pair#*:}
    # Docker Desktop and podman machine keep the store inside a VM.
    [ -n "$path" ] && [ "${path#/}" != "$path" ] || continue
    free=$(sc_free_mib "$path")
    case "$free" in "" | *[!0-9]*) continue ;; esac
    if [ "$free" -lt 1024 ]; then
        fail "disk: $free MiB free for the $label ($path)" "free space; the image and cache need about 3 GiB"
    elif [ "$free" -lt 3072 ]; then
        warn "disk: $free MiB free for the $label ($path)" "free space; the image and cache need about 3 GiB"
    else
        pass "disk: $((free / 1024)) GiB free for the $label"
    fi
done

echo
if [ "$failures" -gt 0 ]; then
    echo "doctor: $failures problem(s), $warnings warning(s)"
    exit 1
fi
echo "doctor: healthy ($warnings warning(s))"
