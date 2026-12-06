# shellcheck shell=bash
# Helpers shared by setup.sh (the first-run wizard) and scripts/doctor.sh (the
# health check). Sourced, not run.
#
# Portable on purpose: bash 3.2 (macOS /bin/bash) and bash 4+. No associative
# arrays, no ${var,,}, no GNU-only flags of sed, stat, date or readlink.
#
# Expects SC_REPO (the repository root) to be set before sourcing.

# Used by the scripts that source this file.
# shellcheck disable=SC2034
{
    SC_SECRET_CLAUDE=spare-change-claude-token
    SC_SECRET_GH=spare-change-gh-token
    SC_IMAGE=${IMAGE:-localhost/spare-change:latest}
    SC_STATE_ROOT=$HOME/.local/state/spare-change
    SC_HOST_USAGE_DIR=${HOST_USAGE_DIR:-$SC_STATE_ROOT/host-usage}
    SC_DISPATCHER_DIR=${DISPATCHER_DIR:-$SC_STATE_ROOT/dispatcher}
    SC_RECORDER=$SC_REPO/host/statusline-recorder.sh
    SC_CLAUDE_SETTINGS=$HOME/.claude/settings.json
}

# Run a command with a wall-clock limit: timeout(1), gtimeout (Homebrew
# coreutils), or perl's alarm (always present on macOS). stdin is passed on.
#   run_t SECONDS CMD [ARGS...]
run_t() {
    local secs=$1
    shift
    if command -v timeout >/dev/null 2>&1; then
        timeout "$secs" "$@"
    elif command -v gtimeout >/dev/null 2>&1; then
        gtimeout "$secs" "$@"
    elif command -v perl >/dev/null 2>&1; then
        perl -e 'alarm shift @ARGV; exec @ARGV or exit 127' "$secs" "$@"
    else
        "$@"
    fi
}

sc_os() {
    case "$(uname -s 2>/dev/null)" in
        Darwin) echo macos ;;
        Linux) echo linux ;;
        *) echo other ;;
    esac
}

# Linux distribution id from /etc/os-release (fedora, ubuntu, debian, arch...).
sc_distro() {
    local id=""
    if [ -r /etc/os-release ]; then
        id=$(sed -n 's/^ID=//p' /etc/os-release | tr -d '"' | head -n 1)
    fi
    printf '%s\n' "${id:-unknown}"
}

# Lowercase without ${var,,} (bash 4 only).
sc_lower() { printf '%s' "$1" | tr '[:upper:]' '[:lower:]'; }

# The container runtime: SETUP_RUNTIME or CONTAINER if set, else podman when
# installed, else docker when installed, else empty.
sc_detect_runtime() {
    local want=${SETUP_RUNTIME:-${CONTAINER:-}}
    if [ -n "$want" ]; then
        basename "$want"
        return
    fi
    if command -v podman >/dev/null 2>&1; then
        echo podman
    elif command -v docker >/dev/null 2>&1; then
        echo docker
    fi
}

# Whether this checkout has Docker support (PR #33 / issue #9): the compose
# override and the file-secrets backend.
sc_docker_supported() {
    [ -f "$SC_REPO/compose.docker.yaml" ] && [ -f "$SC_REPO/scripts/secret-store.sh" ]
}

# The compose command as words in the array SC_COMPOSE, from COMPOSE or
# "<runtime> compose". With docker, COMPOSE_FILE is exported as the Makefile
# does once Docker support is in.
sc_set_compose() {
    local runtime=$1
    # shellcheck disable=SC2206 # COMPOSE is a command line, split on purpose.
    SC_COMPOSE=(${COMPOSE:-$runtime compose})
    if [ "$runtime" = docker ] && [ -f "$SC_REPO/compose.docker.yaml" ]; then
        export COMPOSE_FILE=${COMPOSE_FILE:-compose.yaml:compose.docker.yaml}
    fi
}

# First line of `CMD --version`, or empty.
sc_version_of() {
    run_t 20 "$@" </dev/null 2>/dev/null | head -n 1
}

# Compose version line for the runtime, or empty when compose is missing.
sc_compose_version() {
    local out
    out=$(run_t 30 "${SC_COMPOSE[@]}" version </dev/null 2>/dev/null | grep -i -E 'compose|version' | tail -n 1)
    printf '%s\n' "$out"
}

# --- secrets ----------------------------------------------------------------
# The same store the make targets use. With scripts/secret-store.sh present
# (Docker support, PR #33) its functions are used for both backends. Without
# it the podman commands of scripts/rotate-secret.sh are used directly. Values
# only ever travel on stdin; they are never arguments.

sc_secret_exists() {
    if [ -f "$SC_REPO/scripts/secret-store.sh" ]; then
        (
            CONTAINER=$SC_RUNTIME
            # shellcheck source=/dev/null
            . "$SC_REPO/scripts/secret-store.sh"
            secret_exists "$1"
        ) >/dev/null 2>&1
    elif [ "$SC_RUNTIME" = podman ]; then
        run_t 30 podman secret exists "$1" </dev/null >/dev/null 2>&1
    else
        return 1
    fi
}

sc_secret_length() {
    if [ -f "$SC_REPO/scripts/secret-store.sh" ]; then
        (
            CONTAINER=$SC_RUNTIME
            # shellcheck source=/dev/null
            . "$SC_REPO/scripts/secret-store.sh"
            secret_length "$1"
        ) 2>/dev/null | tr -d ' '
    else
        run_t 30 podman secret inspect --showsecret --format '{{.SecretData}}' "$1" \
            </dev/null 2>/dev/null | tr -d '\n' | wc -c | tr -d ' '
    fi
}

# Store stdin as secret NAME. Prints nothing about the value.
sc_secret_put() {
    if [ -f "$SC_REPO/scripts/secret-store.sh" ]; then
        (
            CONTAINER=$SC_RUNTIME
            # shellcheck source=/dev/null
            . "$SC_REPO/scripts/secret-store.sh"
            secret_put "$1"
        )
    elif [ "$SC_RUNTIME" = podman ]; then
        run_t 30 podman secret create --replace "$1" - >/dev/null
    else
        cat >/dev/null
        return 3
    fi
}

# Human-readable place of secret NAME.
sc_secret_where() {
    if [ -f "$SC_REPO/scripts/secret-store.sh" ]; then
        (
            CONTAINER=$SC_RUNTIME
            # shellcheck source=/dev/null
            . "$SC_REPO/scripts/secret-store.sh"
            secret_where "$1"
        )
    else
        echo "podman secret $1"
    fi
}

# --- GitHub API -------------------------------------------------------------
# The token goes to curl inside a config read from stdin (`curl --config -`),
# so it is never an argument of any process and `ps` cannot show it. printf is
# a shell builtin, so it does not appear in argv either.
#
#   sc_gh_api TOKEN PATH HEADERS_FILE BODY_FILE
sc_gh_api() {
    printf 'header = "Authorization: Bearer %s"\n' "$1" |
        run_t 30 curl -sS --config - \
            -H "Accept: application/vnd.github+json" \
            -H "X-GitHub-Api-Version: 2022-11-28" \
            -D "$3" -o "$4" -w '%{http_code}' \
            "https://api.github.com$2" 2>/dev/null
}

# --- misc -------------------------------------------------------------------

# Read KEY from claude.version without sourcing it.
sc_pin() {
    sed -n "s/^$1=\([^[:space:]]*\)[[:space:]]*\$/\1/p" "$SC_REPO/claude.version" | head -n 1
}

# sha256 of a file: sha256sum (GNU) or shasum -a 256 (macOS).
sc_sha256() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" | cut -d ' ' -f 1
    elif command -v shasum >/dev/null 2>&1; then
        shasum -a 256 "$1" | cut -d ' ' -f 1
    else
        return 1
    fi
}

# The compose project name compose derives from the directory name.
sc_project_name() {
    if [ -n "${COMPOSE_PROJECT_NAME:-}" ]; then
        printf '%s\n' "$COMPOSE_PROJECT_NAME"
        return
    fi
    sc_lower "$(basename "$SC_REPO")" | tr -cd 'a-z0-9_-'
    echo
}

# State of compose service SVC (running, exited...), or empty when absent.
sc_service_state() {
    run_t 30 "$SC_RUNTIME" ps -a \
        --filter "label=com.docker.compose.project=$(sc_project_name)" \
        --filter "label=com.docker.compose.service=$1" \
        --format '{{.State}}' </dev/null 2>/dev/null | head -n 1
}

sc_image_exists() {
    run_t 30 "$SC_RUNTIME" image inspect "$SC_IMAGE" </dev/null >/dev/null 2>&1
}

# Whether the Makefile has TARGET (so the wizard can use targets that other
# pull requests add, such as autostart-install, once they land).
sc_make_has() {
    grep -q -E "^$1:" "$SC_REPO/Makefile" 2>/dev/null
}

# Epoch seconds now (date +%s works with GNU and BSD date).
sc_now() { date +%s; }

# Free space in MiB of the file system holding PATH (POSIX df -P).
sc_free_mib() {
    local p=$1
    while [ ! -e "$p" ] && [ "$p" != / ]; do p=$(dirname "$p"); done
    df -P -k "$p" 2>/dev/null | awk 'NR == 2 { printf "%d\n", $4 / 1024 }'
}
