#!/usr/bin/env bash
# First-run setup for Spare Change, and a health check.
#
#   ./setup.sh                 guided setup (interactive)
#   ./setup.sh --yes           non-interactive: answers from SETUP_* env vars
#   ./setup.sh --from STEP     start at STEP (prereqs claude github config host start)
#   ./setup.sh doctor          health check (scripts/doctor.sh); also `make doctor`
#
# Safe to re-run: every step looks at what exists first (secrets, config.toml,
# settings.json, .env) and changes nothing unless asked. Non-secret answers
# are saved to ~/.local/state/spare-change/setup-answers (mode 0600) and offered
# as defaults on the next run. The wizard drives the existing make targets
# (host-dir, build, check-config, up, autostart-install) and the secret store
# of scripts/secret-store.sh or scripts/rotate-secret.sh; it installs nothing
# on the host.
#
# Tokens: read with hidden input (or, with --yes, from SETUP_*_TOKEN_FILE or
# SETUP_*_TOKEN, which are unset at once so no child process inherits them).
# They are passed on stdin only: to the secret store, and to curl inside a
# config read from stdin (`curl --config -`). They are never arguments of a
# process, never printed and never written to .env, a log or the answers file.
#
# --yes answers (all optional):
#   SETUP_RUNTIME               podman or docker (default: podman if installed)
#   SETUP_CLAUDE_TOKEN_FILE     file whose first line is the Claude token
#   SETUP_CLAUDE_TOKEN          the Claude token itself (prefer the _FILE form)
#   SETUP_GH_TOKEN_FILE         file whose first line is the GitHub token
#   SETUP_GH_TOKEN              the GitHub token itself (prefer the _FILE form)
#   SETUP_REPLACE_SECRETS=y     replace secrets that already exist
#   SETUP_VALIDATE_GH=n         skip the GitHub API check of the token
#   SETUP_TIMEZONE              e.g. Europe/Berlin (default: detected)
#   SETUP_ACTIVE_HOURS          e.g. "08:00-18:00,20:00-23:00"; "none" = any time
#   SETUP_OPEN_WINDOW_HOURS     e.g. "22:00-07:00"; "none" = never
#   SETUP_MODE                  triage, comment or draft-pr (default triage)
#   SETUP_REPOS                 "owner/a:comment:1,owner/b" (name[:mode[:priority]])
#   SETUP_REPLACE_CONFIG=y      replace a different config.toml (backup kept)
#   SETUP_STATUSLINE=y          install the Claude Code status-line recorder
#   SETUP_AUTOSTART=y           install autostart, when the checkout has it
#   SETUP_BUILD=n               skip make build
#   SETUP_START=n               skip make up
set -euo pipefail

SC_REPO=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=/dev/null
. "$SC_REPO/scripts/setup-lib.sh"
# No pathname expansion: answers are split on commas and spaces, never globbed.
set -f

SC_STEPS="prereqs claude github config host start"
SC_ANSWERS=${XDG_STATE_HOME:-$HOME/.local/state}/spare-change/setup-answers

usage() {
    sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//'
}

# --- arguments ----------------------------------------------------------------

SC_YES=${SETUP_YES:-}
SC_FROM=prereqs
while [ $# -gt 0 ]; do
    case "$1" in
        doctor)
            shift
            exec "$BASH" "$SC_REPO/scripts/doctor.sh" "$@"
            ;;
        -y | --yes) SC_YES=1 ;;
        --from)
            [ $# -ge 2 ] || {
                usage >&2
                exit 2
            }
            SC_FROM=$2
            shift
            ;;
        -h | --help)
            usage
            exit 0
            ;;
        *)
            echo "setup: unknown argument '$1'" >&2
            usage >&2
            exit 2
            ;;
    esac
    shift
done
case " $SC_STEPS " in
    *" $SC_FROM "*) ;;
    *)
        echo "setup: unknown step '$SC_FROM' (one of: $SC_STEPS)" >&2
        exit 2
        ;;
esac
if [ -z "$SC_YES" ] && [ ! -t 0 ]; then
    echo "setup: stdin is not a terminal; run ./setup.sh --yes with SETUP_* answers" >&2
    exit 2
fi

# Take the tokens out of the environment at once, so that no child process
# (make, podman, curl) inherits them.
sc_claude_in=${SETUP_CLAUDE_TOKEN:-}
sc_gh_in=${SETUP_GH_TOKEN:-}
unset SETUP_CLAUDE_TOKEN SETUP_GH_TOKEN

# Private scratch space, removed on exit.
SC_TMP=$(umask 077 && mktemp -d "${TMPDIR:-/tmp}/spare-change-setup.XXXXXX")
cleanup() {
    rm -rf "$SC_TMP"
}
trap cleanup EXIT
# A Ctrl-C during a hidden read must not leave the terminal without echo.
trap '[ -t 0 ] && stty echo 2>/dev/null; exit 130' INT TERM

# --- output and prompts ---------------------------------------------------------

SC_SUMMARY=""
SC_INCOMPLETE=0
say() { printf '%s\n' "$*"; }
ok() { printf '  \342\234\223 %s\n' "$*"; }
warn() { printf '  \342\232\240 %s\n' "$*"; }
bad() { printf '  \342\234\227 %s\n' "$*"; }
step() {
    printf '\n== %s ==\n' "$*"
}
# Record one line for the final summary.
note() { SC_SUMMARY="$SC_SUMMARY$1"$'\n'; }

# ask VAR ENVNAME PROMPT DEFAULT: an answer, from the prompt or (--yes) ENVNAME.
ask() {
    local __var=$1 __env=$2 __prompt=$3 __def=$4 __ans=""
    if [ -n "$SC_YES" ]; then
        __ans=${!__env:-$__def}
    else
        read -r -p "$__prompt [$__def]: " __ans || true
        __ans=${__ans:-$__def}
    fi
    printf -v "$__var" '%s' "$__ans"
}

# ask_yn ENVNAME PROMPT DEFAULT(y|n): true for yes. With --yes, only the env
# var (or the default) counts.
ask_yn() {
    local env=$1 prompt=$2 def=$3 ans="" hint="[y/N]"
    [ "$def" = y ] && hint="[Y/n]"
    if [ -n "$SC_YES" ]; then
        ans=${!env:-$def}
    else
        read -r -p "$prompt $hint " ans || true
        ans=${ans:-$def}
    fi
    case "$ans" in
        y | Y | yes | YES | Yes) return 0 ;;
        *) return 1 ;;
    esac
}

# ask_secret VAR LABEL FILE_VALUE DIRECT_VALUE: a token, hidden, never echoed.
# With --yes it comes from the file (first line) or the captured env value.
ask_secret() {
    local __var=$1 __label=$2 __file=$3 __direct=$4 __val=""
    if [ -n "$SC_YES" ]; then
        if [ -n "$__file" ]; then
            if [ ! -r "$__file" ]; then
                bad "$__label: cannot read the token file named in the environment"
                return 1
            fi
            IFS= read -r __val <"$__file" || true
        else
            __val=$__direct
        fi
    else
        IFS= read -r -s -p "$__label (hidden, Enter to skip): " __val || true
        printf '\n'
    fi
    __val=${__val%$'\r'}
    printf -v "$__var" '%s' "$__val"
}

# --- saved answers (no secrets) -------------------------------------------------

sa_runtime="" sa_timezone="" sa_active_hours="" sa_open_window_hours=""
sa_mode="" sa_repos="" sa_last_step=""

load_answers() {
    local key val
    [ -f "$SC_ANSWERS" ] || return 0
    while IFS='=' read -r key val; do
        # Only plain values are accepted; the file is data, never sourced.
        case "$val" in
            *[!A-Za-z0-9_+/:,.\ -]*) continue ;;
        esac
        case "$key" in
            runtime) sa_runtime=$val ;;
            timezone) sa_timezone=$val ;;
            active_hours) sa_active_hours=$val ;;
            open_window_hours) sa_open_window_hours=$val ;;
            mode) sa_mode=$val ;;
            repos) sa_repos=$val ;;
            last_step) sa_last_step=$val ;;
        esac
    done <"$SC_ANSWERS"
}

save_answers() {
    local dir tmp
    dir=$(dirname "$SC_ANSWERS")
    mkdir -p "$dir"
    tmp=$(umask 077 && mktemp "$dir/.setup-answers.XXXXXX")
    {
        printf 'runtime=%s\n' "$sa_runtime"
        printf 'timezone=%s\n' "$sa_timezone"
        printf 'active_hours=%s\n' "$sa_active_hours"
        printf 'open_window_hours=%s\n' "$sa_open_window_hours"
        printf 'mode=%s\n' "$sa_mode"
        printf 'repos=%s\n' "$sa_repos"
        printf 'last_step=%s\n' "$sa_last_step"
    } >"$tmp"
    chmod 600 "$tmp"
    mv -f "$tmp" "$SC_ANSWERS"
}

# make with the chosen runtime, bounded in time, stdin from /dev/null.
mk() {
    local secs=$1
    shift
    run_t "$secs" make --no-print-directory -C "$SC_REPO" CONTAINER="$SC_RUNTIME" "$@" </dev/null
}

# --- install hints ---------------------------------------------------------------

hint() {
    local tool=$1 os distro
    os=$(sc_os)
    distro=$(sc_distro)
    case "$os:$tool" in
        macos:podman) echo "brew install podman podman-compose && podman machine init && podman machine start" ;;
        macos:docker) echo "install Docker Desktop (https://docs.docker.com/desktop/setup/install/mac-install/)" ;;
        macos:coreutils) echo "brew install coreutils (timeout, sha256sum for the make targets)" ;;
        macos:*) echo "brew install $tool" ;;
        linux:docker) echo "https://docs.docker.com/engine/install/ (Engine plus the compose plugin)" ;;
        linux:*)
            case "$distro" in
                fedora | rhel | centos | rocky | almalinux) echo "sudo dnf install $tool" ;;
                debian | ubuntu | linuxmint | pop) echo "sudo apt install $tool" ;;
                arch | manjaro | endeavouros) echo "sudo pacman -S $tool" ;;
                opensuse* | sles) echo "sudo zypper install $tool" ;;
                *) echo "install $tool with your package manager" ;;
            esac
            ;;
        *) echo "install $tool" ;;
    esac
}

# --- 1. prerequisites ------------------------------------------------------------

step_prereqs() {
    step "1/6 Prerequisites"
    say "Checks the container runtime and the tools the make targets use. Nothing is installed."
    local missing=0 v

    SC_RUNTIME=$(sc_detect_runtime)
    if [ -z "$SC_RUNTIME" ]; then
        bad "no container runtime: podman (preferred) or docker"
        say "    install: $(hint podman)"
        say "    or:      $(hint docker)"
        missing=1
    else
        if [ "$SC_RUNTIME" = docker ] && ! sc_docker_supported; then
            bad "docker found, but this checkout supports podman only (Docker support: PR #33, issue #9)"
            say "    install: $(hint podman)   or update the checkout once Docker support is merged"
            missing=1
        fi
        v=$(sc_version_of "$SC_RUNTIME" --version)
        if [ -n "$v" ]; then
            ok "runtime: $v"
        else
            bad "$SC_RUNTIME is on PATH but '$SC_RUNTIME --version' failed"
            missing=1
        fi
        sc_set_compose "$SC_RUNTIME"
        v=$(sc_compose_version)
        if [ -n "$v" ]; then
            ok "compose: $v (${SC_COMPOSE[*]})"
        else
            bad "compose: '${SC_COMPOSE[*]} version' failed"
            if [ "$SC_RUNTIME" = podman ]; then
                say "    install: $(hint podman-compose)"
            else
                say "    install: $(hint docker)"
            fi
            missing=1
        fi
        if ! run_t 60 "$SC_RUNTIME" info </dev/null >/dev/null 2>&1; then
            bad "$SC_RUNTIME is installed but not reachable ('$SC_RUNTIME info' failed)"
            if [ "$(sc_os)" = macos ] && [ "$SC_RUNTIME" = podman ]; then
                say "    fix: podman machine init && podman machine start"
            else
                say "    fix: start the $SC_RUNTIME service or check its setup"
            fi
            missing=1
        fi
    fi

    for tool in make curl; do
        if command -v "$tool" >/dev/null 2>&1; then
            ok "$tool: $(sc_version_of "$tool" --version)"
        else
            bad "$tool: missing; install: $(hint "$tool")"
            missing=1
        fi
    done
    if command -v jq >/dev/null 2>&1; then
        ok "jq: $(sc_version_of jq --version) (repo listing, status-line recorder)"
    else
        warn "jq: missing (optional: repo listing and the status-line recorder need it); install: $(hint jq)"
    fi
    if ! command -v timeout >/dev/null 2>&1 || ! command -v sha256sum >/dev/null 2>&1; then
        warn "timeout or sha256sum missing (used by make fetch-claude and the secret targets); install: $(hint coreutils)"
    fi

    if [ "$missing" -ne 0 ]; then
        say ""
        say "Install what is missing, then run ./setup.sh again (it resumes where it stopped)."
        exit 1
    fi
    sa_runtime=$SC_RUNTIME
    note "prereqs: $SC_RUNTIME, ${SC_COMPOSE[*]}"
}

# --- 2 and 3. tokens ------------------------------------------------------------

# store_token NAME VALUE_VAR: store the value of VALUE_VAR as secret NAME and
# check the stored length. Prints the length only.
store_token() {
    local name=$1 val=${!2} got rc=0
    printf '%s' "$val" | sc_secret_put "$name" || rc=$?
    if [ "$rc" -eq 3 ]; then
        bad "no secret store for $SC_RUNTIME in this checkout (Docker support: PR #33)"
        return 1
    elif [ "$rc" -ne 0 ]; then
        bad "storing $name failed (exit $rc)"
        return 1
    fi
    got=$(sc_secret_length "$name")
    case "$got" in "" | *[!0-9]*) got=0 ;; esac
    if [ "${got:-0}" -ne "${#val}" ]; then
        bad "$name: stored ${got:-0} chars, expected ${#val}"
        return 1
    fi
    ok "stored as $(sc_secret_where "$name") (${#val} chars, verified)"
}

step_claude() {
    step "2/6 Claude token"
    say "Spare Change runs Claude Code on your Claude subscription (Pro or Max; tested"
    say "on Max only), never on an API key. On any machine with a browser and Claude"
    say "Code installed, run:"
    say ""
    say "    claude setup-token"
    say ""
    say "and paste the token it prints (it starts with sk-ant-oat). Input is hidden."
    local tok=""
    if sc_secret_exists "$SC_SECRET_CLAUDE"; then
        ok "$(sc_secret_where "$SC_SECRET_CLAUDE") already exists ($(sc_secret_length "$SC_SECRET_CLAUDE") chars)"
        if ! ask_yn SETUP_REPLACE_SECRETS "Replace it?" n; then
            note "claude token: kept the existing secret"
            return 0
        fi
    fi
    ask_secret tok "Claude token" "${SETUP_CLAUDE_TOKEN_FILE:-}" "$sc_claude_in" || return 1
    if [ -z "$tok" ]; then
        warn "no Claude token given; skipped. Later: make rotate-claude-token"
        note "claude token: MISSING (make rotate-claude-token)"
        SC_INCOMPLETE=1
        return 0
    fi
    case "$tok" in
        sk-ant-api*)
            tok=""
            bad "that is an API key; Spare Change needs the subscription token from claude setup-token"
            note "claude token: MISSING (an API key was refused)"
            SC_INCOMPLETE=1
            return 0
            ;;
        sk-ant-*) ;;
        *) warn "the value does not look like a Claude token (sk-ant-...); storing it anyway" ;;
    esac
    if store_token "$SC_SECRET_CLAUDE" tok; then
        note "claude token: stored"
    else
        note "claude token: FAILED to store"
        SC_INCOMPLETE=1
    fi
    tok=""
}

# The GitHub token, kept in memory (never exported) until the config step has
# used it for the optional repo listing.
SC_GH_TOKEN=""

# validate_gh_token: GET /user with the token. Prints the login and the
# token's expiry header; never the token.
validate_gh_token() {
    local code login exp
    code=$(sc_gh_api "$SC_GH_TOKEN" /user "$SC_TMP/h" "$SC_TMP/b") || code=000
    if [ "$code" != 200 ]; then
        bad "GitHub rejected the token (HTTP $code)"
        return 1
    fi
    if command -v jq >/dev/null 2>&1; then
        login=$(jq -r '.login // empty' "$SC_TMP/b" 2>/dev/null)
    else
        login=$(sed -n 's/.*"login": *"\([^"]*\)".*/\1/p' "$SC_TMP/b" | head -n 1)
    fi
    exp=$(grep -i '^github-authentication-token-expiration:' "$SC_TMP/h" | head -n 1 | cut -d ':' -f 2- | tr -d '\r' | sed 's/^ *//')
    ok "token works: GitHub login ${login:-unknown}"
    if [ -n "$exp" ]; then
        ok "token expires: $exp"
    else
        warn "no expiry header: the token has no expiry, or is not a fine-grained token"
    fi
    rm -f "$SC_TMP/h" "$SC_TMP/b"
}

step_github() {
    step "3/6 GitHub token"
    say "The broker container holds a GitHub fine-grained personal access token; the"
    say "agent never sees it. Create one at"
    say ""
    say "    https://github.com/settings/personal-access-tokens/new"
    say ""
    say "  - Resource owner: you (or the organization that owns the repos)"
    say "  - Expiration: 90 days (doctor warns two weeks ahead)"
    say "  - Repository access: Only select repositories, the ones you will list in config.toml"
    say "  - Repository permissions: Issues: Read and write; Contents: Read-only;"
    say "    Metadata: Read-only (added automatically)"
    say "    (draft-pr mode later also needs Contents and Pull requests: Read and write;"
    say "    see README, \"Modes\")"
    say "Paste it below; input is hidden."
    local tries=0 replace=1
    if sc_secret_exists "$SC_SECRET_GH"; then
        ok "$(sc_secret_where "$SC_SECRET_GH") already exists ($(sc_secret_length "$SC_SECRET_GH") chars)"
        if ! ask_yn SETUP_REPLACE_SECRETS "Replace it?" n; then
            replace=0
        fi
    fi
    if [ "$replace" -eq 0 ]; then
        note "github token: kept the existing secret"
        return 0
    fi
    while :; do
        tries=$((tries + 1))
        ask_secret SC_GH_TOKEN "GitHub token" "${SETUP_GH_TOKEN_FILE:-}" "$sc_gh_in" || return 1
        if [ -z "$SC_GH_TOKEN" ]; then
            warn "no GitHub token given; skipped. Later: make rotate-gh-token"
            note "github token: MISSING (make rotate-gh-token)"
            SC_INCOMPLETE=1
            return 0
        fi
        case "$SC_GH_TOKEN" in
            github_pat_*) ;;
            ghp_*) warn "a classic token; a fine-grained token (github_pat_...) limited to the repos is safer" ;;
            *) warn "the value does not look like a GitHub token" ;;
        esac
        if ! ask_yn SETUP_VALIDATE_GH "Check it against the GitHub API (shows the login and expiry only)?" y; then
            break
        fi
        if validate_gh_token; then
            break
        fi
        SC_GH_TOKEN=""
        if [ -n "$SC_YES" ] || [ "$tries" -ge 3 ]; then
            note "github token: REJECTED by GitHub, not stored"
            SC_INCOMPLETE=1
            return 1
        fi
        say "Try again (attempt $((tries + 1)) of 3)."
    done
    if store_token "$SC_SECRET_GH" SC_GH_TOKEN; then
        note "github token: stored"
    else
        note "github token: FAILED to store"
        SC_INCOMPLETE=1
    fi
}

# --- 4. config.toml ------------------------------------------------------------

re_hours='^([01][0-9]|2[0-3]):[0-5][0-9]-([01][0-9]|2[0-3]):[0-5][0-9]$'
re_repo='^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$'
re_tz='^[A-Za-z0-9_+-]+(/[A-Za-z0-9_+-]+)*$'

valid_mode() {
    case "$1" in triage | comment | draft-pr) return 0 ;; *) return 1 ;; esac
}

# Comma list of HH:MM-HH:MM (or "none"/empty) -> TOML array body; fails on bad input.
hours_toml() {
    local list=$1 item out="" IFS=,
    case "$list" in "" | none | -) return 0 ;; esac
    for item in $list; do
        item=$(printf '%s' "$item" | tr -d ' ')
        [ -n "$item" ] || continue
        [[ "$item" =~ $re_hours ]] || return 1
        out="$out${out:+, }\"$item\""
    done
    printf '%s' "$out"
}

detect_timezone() {
    local link tz=""
    if [ -n "${TZ:-}" ] && [[ "${TZ#:}" =~ $re_tz ]]; then
        tz=${TZ#:}
    elif [ -L /etc/localtime ]; then
        # Plain readlink (no -f) works with GNU and BSD.
        link=$(readlink /etc/localtime 2>/dev/null || true)
        case "$link" in */zoneinfo/*) tz=${link##*/zoneinfo/} ;; esac
    fi
    if [ -z "$tz" ] && [ -r /etc/timezone ]; then
        tz=$(head -n 1 /etc/timezone)
    fi
    [[ "$tz" =~ $re_tz ]] || tz=UTC
    printf '%s\n' "$tz"
}

# List the token's repos and let the user pick by number. Sets picked.
pick_repos() {
    local code n=0 line sel name
    picked=""
    code=$(sc_gh_api "$SC_GH_TOKEN" "/user/repos?per_page=100&sort=full_name" "$SC_TMP/h" "$SC_TMP/b") || code=000
    if [ "$code" != 200 ]; then
        warn "could not list repos (HTTP $code); type them instead"
        return 1
    fi
    jq -r '.[] | "\(.full_name) \(.open_issues_count)"' "$SC_TMP/b" >"$SC_TMP/repos" 2>/dev/null || return 1
    rm -f "$SC_TMP/h" "$SC_TMP/b"
    if [ ! -s "$SC_TMP/repos" ]; then
        warn "the token sees no repos; check its repository access"
        return 1
    fi
    say "Repos this token can see (open issues and PRs; first 100):"
    while read -r name line; do
        n=$((n + 1))
        printf '  %3d) %-50s %s open\n' "$n" "$name" "$line"
    done <"$SC_TMP/repos"
    read -r -p "Numbers to add (e.g. 1 3 5), empty for none: " sel || true
    for n in $(printf '%s' "$sel" | tr ',' ' '); do
        case "$n" in *[!0-9]*) continue ;; esac
        name=$(sed -n "${n}p" "$SC_TMP/repos" | cut -d ' ' -f 1)
        if [ -n "$name" ]; then
            picked="$picked${picked:+,}$name"
        fi
    done
}

render_config() {
    local out=$1 tz=$2 active=$3 window=$4 mode=$5 repos=$6 line entry name rmode prio IFS_save
    : >"$out"
    while IFS= read -r line || [ -n "$line" ]; do
        case "$line" in
            *@TIMEZONE@*) printf '%s%s%s\n' "${line%%@TIMEZONE@*}" "$tz" "${line#*@TIMEZONE@}" ;;
            *@ACTIVE_HOURS@*) printf '%s%s%s\n' "${line%%@ACTIVE_HOURS@*}" "$active" "${line#*@ACTIVE_HOURS@}" ;;
            *@OPEN_WINDOW_HOURS@*) printf '%s%s%s\n' "${line%%@OPEN_WINDOW_HOURS@*}" "$window" "${line#*@OPEN_WINDOW_HOURS@}" ;;
            *@MODE@*) printf '%s%s%s\n' "${line%%@MODE@*}" "$mode" "${line#*@MODE@}" ;;
            @REPOS@)
                IFS_save=$IFS
                IFS=,
                for entry in $repos; do
                    IFS=$IFS_save
                    name=${entry%%:*}
                    rmode=$(printf '%s' "$entry" | cut -d ':' -f 2)
                    prio=$(printf '%s' "$entry" | cut -d ':' -f 3)
                    printf '[[repos]]\nname = "%s"\nlabel = "agent-ok"\nmode = "%s"\nmax_mode = "%s"\npriority = %s\nnotes = ""\n\n' \
                        "$name" "$rmode" "$rmode" "$prio"
                    IFS=,
                done
                IFS=$IFS_save
                ;;
            *) printf '%s\n' "$line" ;;
        esac
    done <"$SC_REPO/templates/config.toml.in" >"$out"
}

SC_CONFIG_PENDING=0

step_config() {
    step "4/6 config.toml"
    say "Writes config.toml from templates/config.toml.in. An existing, different"
    say "config.toml is replaced only after a backup and a confirmation."
    local tz active window mode repos="" active_t window_t entry name rmode prio list="" cfg new backup
    cfg=$SC_REPO/config.toml

    while :; do
        ask tz SETUP_TIMEZONE "Time zone" "${sa_timezone:-$(detect_timezone)}"
        if [[ "$tz" =~ $re_tz ]] && { [ ! -d /usr/share/zoneinfo ] || [ -f "/usr/share/zoneinfo/$tz" ]; }; then
            break
        fi
        bad "unknown time zone '$tz' (for example Europe/Berlin or America/New_York)"
        [ -z "$SC_YES" ] || exit 2
    done
    while :; do
        ask active SETUP_ACTIVE_HOURS "Active hours, HH:MM-HH:MM comma-separated ('none' = any time)" "${sa_active_hours:-none}"
        if active_t=$(hours_toml "$active"); then break; fi
        bad "'$active' is not a list of HH:MM-HH:MM ranges"
        [ -z "$SC_YES" ] || exit 2
    done
    while :; do
        ask window SETUP_OPEN_WINDOW_HOURS "Open window hours (may open a new 5-hour window; 'none' = never)" "${sa_open_window_hours:-22:00-07:00}"
        if window_t=$(hours_toml "$window"); then break; fi
        bad "'$window' is not a list of HH:MM-HH:MM ranges"
        [ -z "$SC_YES" ] || exit 2
    done
    say "Modes: triage (read only, reports stay local), comment (one triage comment per"
    say "issue, existing labels), draft-pr (draft PRs; not available yet). README, \"Modes\"."
    while :; do
        ask mode SETUP_MODE "Global mode (ceiling for every repo)" "${sa_mode:-triage}"
        if valid_mode "$mode"; then break; fi
        bad "mode must be triage, comment or draft-pr"
        [ -z "$SC_YES" ] || exit 2
    done

    # Repos: name[:mode[:priority]], comma-separated.
    if [ -n "$SC_YES" ]; then
        list=${SETUP_REPOS:-$sa_repos}
    else
        list=$sa_repos
        if [ -n "$list" ]; then
            say "Repos from the last run: $list"
            ask_yn SETUP_KEEP_REPOS "Keep them?" y || list=""
        fi
        if [ -z "$list" ]; then
            if [ -n "$SC_GH_TOKEN" ] && command -v jq >/dev/null 2>&1 &&
                ask_yn SETUP_LIST_REPOS "List your repos from GitHub to pick from?" y &&
                pick_repos; then
                list=$picked
            fi
            if [ -z "$list" ]; then
                read -r -p "Repos as owner/name, comma-separated (empty for none yet): " list || true
            fi
            # Per repo: mode and priority.
            entry=""
            for name in $(printf '%s' "$list" | tr ',' ' '); do
                name=${name%%:*}
                ask rmode NONE "  $name: mode" "$mode"
                valid_mode "$rmode" || {
                    bad "unknown mode '$rmode'; using triage"
                    rmode=triage
                }
                ask prio NONE "  $name: priority (1 = first)" 1
                case "$prio" in "" | *[!0-9]* | 0) prio=1 ;; esac
                entry="$entry${entry:+,}$name:$rmode:$prio"
            done
            list=$entry
        fi
    fi
    for entry in $(printf '%s' "$list" | tr ',' ' '); do
        name=${entry%%:*}
        rmode=$(printf '%s' "$entry" | cut -s -d ':' -f 2)
        prio=$(printf '%s' "$entry" | cut -s -d ':' -f 3)
        rmode=${rmode:-$mode}
        prio=${prio:-1}
        if ! [[ "$name" =~ $re_repo ]] || ! valid_mode "$rmode"; then
            bad "bad repo entry '$entry' (want owner/name[:mode[:priority]])"
            exit 2
        fi
        case "$prio" in *[!0-9]* | 0) bad "bad priority in '$entry'"; exit 2 ;; esac
        repos="$repos${repos:+,}$name:$rmode:$prio"
    done
    SC_GH_TOKEN=""

    sa_timezone=$tz sa_active_hours=$active sa_open_window_hours=$window sa_mode=$mode sa_repos=$repos
    save_answers

    new=$SC_TMP/config.toml
    render_config "$new" "$tz" "$active_t" "$window_t" "$mode" "$repos"
    if [ ! -f "$cfg" ]; then
        (umask 022 && cat "$new" >"$cfg")
        chmod 644 "$cfg"
        ok "config.toml written"
        note "config: written"
    elif cmp -s "$new" "$cfg"; then
        ok "config.toml already matches these answers; unchanged"
        note "config: unchanged"
    else
        if command -v git >/dev/null 2>&1 && git -C "$SC_REPO" diff --quiet -- config.toml 2>/dev/null &&
            git -C "$SC_REPO" ls-files --error-unmatch config.toml >/dev/null 2>&1; then
            say "config.toml is the example from the repository (its repos are the maintainer's)."
        fi
        say "Changes to config.toml (first 60 lines of the diff):"
        diff -u "$cfg" "$new" | head -n 60 || true
        backup=$cfg.bak-$(date +%Y%m%d-%H%M%S)
        if ask_yn SETUP_REPLACE_CONFIG "Replace config.toml? The current one is kept as $(basename "$backup")" n; then
            cp -p "$cfg" "$backup"
            # Written in place (same inode), so a running container's bind mount
            # sees the new content at its next tick.
            cat "$new" >"$cfg"
            chmod 644 "$cfg"
            ok "config.toml replaced; backup: $(basename "$backup")"
            note "config: replaced (backup $(basename "$backup"))"
        else
            warn "kept the existing config.toml"
            note "config: kept the existing file"
        fi
    fi

    if sc_image_exists; then
        if mk 120 check-config CONFIG=config.toml >"$SC_TMP/check" 2>&1; then
            ok "make check-config: valid"
        else
            bad "make check-config failed:"
            tail -n 15 "$SC_TMP/check" | sed 's/^/    /'
            note "config: INVALID (make check-config)"
            SC_INCOMPLETE=1
        fi
    else
        say "The image is not built yet; make check-config runs after the build (step 6)."
        SC_CONFIG_PENDING=1
    fi
}

# --- 5. host bits ----------------------------------------------------------------

install_statusline() {
    local settings=$SC_CLAUDE_SETTINGS current next_file backup tmp
    next_file=$HOME/.config/spare-change/statusline-next.sh
    say ""
    say "Status-line recorder: Claude Code runs a statusLine command on every status"
    say "line render. host/statusline-recorder.sh copies only the 5-hour and weekly"
    say "quota (rate_limits) to $SC_HOST_USAGE_DIR/latest.json, which the"
    say "dispatcher reads; nothing else from the payload is written. README, \"Host quota recorder\"."
    if ! command -v jq >/dev/null 2>&1; then
        warn "jq is missing, so the recorder cannot record and settings.json is not edited."
        say "    Manual install (after installing jq): in $settings set"
        say "    \"statusLine\": {\"type\": \"command\", \"command\": \"$SC_RECORDER\"}"
        note "status line: not installed (jq missing)"
        return 0
    fi
    current=""
    if [ -f "$settings" ]; then
        if ! jq -e . "$settings" >/dev/null 2>&1; then
            bad "$settings is not valid JSON; left alone"
            note "status line: not installed (settings.json is not JSON)"
            return 0
        fi
        current=$(jq -r '.statusLine.command // empty' "$settings")
    fi
    if [ "$current" = "$SC_RECORDER" ]; then
        ok "status-line recorder already installed"
        note "status line: installed (unchanged)"
        return 0
    fi
    say "The change to $settings:"
    say ""
    say "  \"statusLine\": {"
    say "    \"type\": \"command\","
    say "    \"command\": \"$SC_RECORDER\""
    say "  }"
    say ""
    if [ -n "$current" ]; then
        if [ -e "$next_file" ]; then
            say "Your current statusLine command is replaced; $next_file already exists and"
            say "the recorder runs it to print the status line."
        else
            say "Your current statusLine command is kept: it is written to $next_file,"
            say "which the recorder runs to print the status line as before."
        fi
    fi
    say "A backup of settings.json is made first."
    if ! ask_yn SETUP_STATUSLINE "Install the status-line recorder? Type y to proceed." n; then
        say "Skipped. Install later with ./setup.sh --from host, or by hand (README)."
        note "status line: not installed (declined)"
        return 0
    fi
    mkdir -p "$(dirname "$settings")"
    if [ -f "$settings" ]; then
        backup=$settings.bak-spare-change-$(date +%Y%m%d-%H%M%S)
        cp -p "$settings" "$backup"
        ok "backup: $backup"
        tmp=$(mktemp "$settings.XXXXXX")
        # Keep the original file's mode: copy it with -p, then overwrite.
        cp -p "$settings" "$tmp"
        jq --arg cmd "$SC_RECORDER" '.statusLine = {type: "command", command: $cmd}' "$settings" >"$tmp" || {
            rm -f "$tmp"
            bad "jq failed; $settings left unchanged"
            return 0
        }
    else
        tmp=$(umask 077 && mktemp "$settings.XXXXXX")
        jq -n --arg cmd "$SC_RECORDER" '{statusLine: {type: "command", command: $cmd}}' >"$tmp"
    fi
    mv -f "$tmp" "$settings"
    if [ -n "$current" ] && [ ! -e "$next_file" ]; then
        mkdir -p "$(dirname "$next_file")"
        printf '#!/bin/sh\n# Previous Claude Code statusLine command, run by host/statusline-recorder.sh.\n%s\n' \
            "$current" >"$next_file"
        chmod 755 "$next_file"
        ok "previous status line kept in $next_file"
    fi
    ok "status-line recorder installed; data appears at the next status line render"
    note "status line: installed"
}

offer_autostart() {
    say ""
    if ! sc_make_has autostart-install; then
        say "Autostart on boot is not in this checkout yet (PR #32); skipped."
        note "autostart: not available"
        return 0
    fi
    if [ "$(sc_os)" != linux ] || ! command -v systemctl >/dev/null 2>&1; then
        say "Autostart uses a systemd user unit (Linux only); skipped."
        note "autostart: not available on this OS"
        return 0
    fi
    say "Autostart: make autostart-install writes a systemd user unit that starts the"
    say "containers at login/boot (README, \"Start on boot\")."
    if ask_yn SETUP_AUTOSTART "Install autostart?" n; then
        if mk 120 autostart-install; then
            ok "autostart installed"
            note "autostart: installed"
        else
            bad "make autostart-install failed"
            note "autostart: FAILED"
            SC_INCOMPLETE=1
        fi
    else
        note "autostart: not installed (declined)"
    fi
}

step_host() {
    step "5/6 Host directories, status line, autostart"
    if mk 60 host-dir; then
        ok "make host-dir: $SC_HOST_USAGE_DIR and $SC_DISPATCHER_DIR"
    else
        bad "make host-dir failed"
        exit 1
    fi
    install_statusline
    offer_autostart
}

# --- 6. build and start ----------------------------------------------------------

ensure_env_file() {
    local env=$SC_REPO/.env
    if [ ! -f "$env" ]; then
        (umask 077 && cp "$SC_REPO/.env.example" "$env")
        printf 'DRY_RUN=true\n' >>"$env"
        ok ".env created from .env.example with DRY_RUN=true (no tokens)"
    elif grep -q -E '^(CLAUDE_CODE_OAUTH_TOKEN|GH_TOKEN)=' "$env"; then
        warn ".env still has token lines from an older setup"
        if ask_yn SETUP_SECRETS_IMPORT "Move them into secrets now (make secrets-import)?" y; then
            mk 120 secrets-import || bad "make secrets-import failed"
        fi
    fi
    chmod 600 "$env"
    if ! grep -q -E '^DRY_RUN=' "$env"; then
        printf 'DRY_RUN=true\n' >>"$env"
        ok "DRY_RUN=true added to .env"
    fi
    SC_DRY_RUN=$(sed -n 's/^DRY_RUN=//p' "$env" | tail -n 1)
    ok ".env: DRY_RUN=$SC_DRY_RUN"
}

step_start() {
    step "6/6 Build and start"
    ensure_env_file
    say "make build downloads the pinned Claude Code binary once (about 420 MB,"
    say "sha256-checked) and builds the image. This takes a few minutes."
    if ask_yn SETUP_BUILD "Build the image now?" y; then
        if mk 3600 build; then
            ok "image built"
            note "build: done"
        else
            bad "make build failed; fix the error above and re-run ./setup.sh --from start"
            note "build: FAILED"
            exit 1
        fi
    else
        note "build: skipped"
    fi
    if [ "$SC_CONFIG_PENDING" -eq 1 ] && sc_image_exists; then
        if mk 120 check-config CONFIG=config.toml >"$SC_TMP/check" 2>&1; then
            ok "make check-config: valid"
            SC_CONFIG_PENDING=0
        else
            bad "make check-config failed:"
            tail -n 15 "$SC_TMP/check" | sed 's/^/    /'
            say "Fix config.toml (or run ./setup.sh --from config), then ./setup.sh --from start."
            note "config: INVALID (make check-config)"
            exit 1
        fi
    fi
    if ! sc_secret_exists "$SC_SECRET_CLAUDE" || ! sc_secret_exists "$SC_SECRET_GH"; then
        warn "both secrets are needed to start; store them with ./setup.sh --from claude"
        note "start: skipped (secrets missing)"
        SC_INCOMPLETE=1
        return 0
    fi
    if ! sc_image_exists; then
        warn "no image yet; run make build, then make up"
        note "start: skipped (no image)"
        SC_INCOMPLETE=1
        return 0
    fi
    say "make up starts the broker and the dispatcher. With DRY_RUN=true the dispatcher"
    say "logs what it would do and starts or stops nothing. To go live later: set"
    say "DRY_RUN=false in .env (and dry_run = false in config.toml), then make restart."
    if ask_yn SETUP_START "Start the containers now?" y; then
        if mk 600 up; then
            ok "containers started (DRY_RUN=$SC_DRY_RUN)"
            note "start: up, DRY_RUN=$SC_DRY_RUN"
        else
            bad "make up failed"
            note "start: FAILED"
            exit 1
        fi
    else
        note "start: skipped"
    fi
}

# --- main ------------------------------------------------------------------------

load_answers
# Runtime preference: SETUP_RUNTIME, then CONTAINER, then the last run's choice,
# then whatever is installed (podman first). Step 1 checks it.
SETUP_RUNTIME=${SETUP_RUNTIME:-${CONTAINER:-$sa_runtime}}
SC_RUNTIME=$(sc_detect_runtime)
SC_DRY_RUN=true
sc_set_compose "${SC_RUNTIME:-podman}"

say "Spare Change setup. Safe to re-run; Ctrl-C stops, ./setup.sh resumes."
if [ -n "$sa_last_step" ]; then
    say "Last run completed through step: $sa_last_step"
fi

started=0
for s in $SC_STEPS; do
    [ "$s" = "$SC_FROM" ] && started=1
    if [ "$started" -eq 0 ]; then
        continue
    fi
    "step_$s"
    sa_last_step=$s
    save_answers
done

step "Summary"
printf '%s' "$SC_SUMMARY" | sed 's/^/  /'
say ""
say "Next steps:"
say "  ./setup.sh doctor     health check (also make doctor)"
say "  make agent            register the agent with the broker and create it"
say "  make status           config, usage, last decision, agent state"
say "  make logs             follow the dispatcher's decisions"
if sc_make_has review; then
    say "  make review           held grooming drafts waiting for you"
else
    say "  make triage-report    the local triage reports"
fi
say "  docs/PROCESS.md       how an issue moves from triage to merge"
if [ "$SC_INCOMPLETE" -ne 0 ]; then
    say ""
    say "Some steps are incomplete (see above). Re-run ./setup.sh to finish them."
    exit 1
fi
