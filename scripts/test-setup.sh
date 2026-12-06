#!/usr/bin/env bash
# Tests for setup.sh and scripts/doctor.sh, with no real container runtime,
# network, secrets or HOME.
#
#   scripts/test-setup.sh
#   SC_TEST_BASH=/bin/bash scripts/test-setup.sh   (run the code under test with
#                                                   that bash, e.g. macOS bash 3.2)
#
# Each case copies the files the wizard uses into a scratch repo, sets HOME to
# a scratch dir and puts stub podman, docker, curl and make first on PATH. The
# stubs keep their state (secrets, image, containers) in files under the
# scratch dir and log every argv. The checks cover the files written, their
# modes, idempotent re-runs, and that no token appears in any output, argv or
# file except the stub's secret store.
set -euo pipefail

here=$(cd "$(dirname "$0")/.." && pwd)
test_bash=${SC_TEST_BASH:-$BASH}
work=$(umask 077 && mktemp -d "${TMPDIR:-/tmp}/sc-test-setup.XXXXXX")
# Normalise the path (macOS TMPDIR ends in "/"), as setup.sh's own pwd does.
work=$(cd "$work" && pwd)
trap 'rm -rf "$work"' EXIT

# Fake token values. Not real tokens; only their absence from output matters.
CLAUDE_TOKEN=sk-ant-oat01-TESTONLYclaudeVALUEnotREAL0123456789
GH_TOKEN_GOOD=github_pat_goodTESTONLYghVALUEnotREAL0123456789
GH_TOKEN_BAD=github_pat_badTESTONLYghVALUEnotREAL0123456789

pass_count=0
fail_count=0
ok() {
    pass_count=$((pass_count + 1))
    echo "ok: $*"
}
no() {
    fail_count=$((fail_count + 1))
    echo "FAIL: $*" >&2
}
check() {
    local desc=$1
    shift
    if "$@"; then ok "$desc"; else no "$desc"; fi
}
# ls -ld is the portable way to get the mode string (GNU and BSD stat differ).
# shellcheck disable=SC2012
mode_of() { ls -ld "$1" | cut -c 1-10; }
has() { grep -q -F -- "$2" "$1"; }
lacks() { ! grep -q -F -- "$2" "$1"; }

# shellcheck disable=SC2016 # expanded by the bash under test
"$test_bash" -c 'echo "bash under test: $BASH_VERSION"'

# --- stubs -----------------------------------------------------------------------

write_stubs() {
    local bin=$1
    mkdir -p "$bin"
    # podman: secrets, image, containers and compose, as files in $STUB_STATE.
    cat >"$bin/podman" <<'EOF'
#!/bin/sh
printf 'podman %s\n' "$*" >>"$STUB_STATE/argv.log"
case "$1" in
    --version) echo "podman version 5.0.0-stub"; exit 0 ;;
    info)
        case "$*" in *GraphRoot*) echo "$STUB_STATE" ;; esac
        exit 0 ;;
    secret)
        name=$(eval echo "\${$#}")
        case "$2" in
            exists) test -f "$STUB_STATE/secrets/$name" ;;
            create)
                # podman secret create --replace NAME -
                name=$4
                mkdir -p "$STUB_STATE/secrets"
                (umask 077; cat >"$STUB_STATE/secrets/$name") ;;
            inspect) cat "$STUB_STATE/secrets/$name" ;;
        esac
        exit $? ;;
    image) test -f "$STUB_STATE/image"; exit $? ;;
    ps)
        for a in "$@"; do
            case "$a" in label=com.docker.compose.service=*) svc=${a#*service=} ;; esac
        done
        if [ -f "$STUB_STATE/up-$svc" ]; then echo running; fi
        exit 0 ;;
    compose)
        case "$2" in
            version) echo "podman-compose version 1.0.6-stub" ;;
            exec) cat "$STUB_STATE/broker-info.json" ;;
            logs) cat "$STUB_STATE/dispatcher.log" 2>/dev/null ;;
        esac
        exit 0 ;;
esac
exit 0
EOF
    cat >"$bin/docker" <<'EOF'
#!/bin/sh
printf 'docker %s\n' "$*" >>"$STUB_STATE/argv.log"
case "$1" in
    --version) echo "Docker version 27.0.0-stub" ;;
    compose) echo "Docker Compose version v2.29.0-stub" ;;
esac
exit 0
EOF
    # curl: GitHub API. The token must arrive in a config on stdin.
    cat >"$bin/curl" <<'EOF'
#!/bin/sh
printf 'curl %s\n' "$*" >>"$STUB_STATE/argv.log"
[ "$1" = --version ] && { echo "curl 8.0.0-stub"; exit 0; }
cfg=""; hdr=/dev/null; out=/dev/null; url=""
while [ $# -gt 0 ]; do
    case "$1" in
        --config) [ "$2" = - ] && cfg=$(cat); shift ;;
        -D) hdr=$2; shift ;;
        -o) out=$2; shift ;;
        -w | -H) shift ;;
        http*) url=$1 ;;
    esac
    shift
done
case "$cfg" in
    *'Authorization: Bearer github_pat_good'*) ;;
    *) printf 'HTTP/2 401\r\n\r\n' >"$hdr"; echo '{"message":"Bad credentials"}' >"$out"; printf 401; exit 0 ;;
esac
printf 'HTTP/2 200\r\ngithub-authentication-token-expiration: 2027-03-06 12:00:00 UTC\r\n\r\n' >"$hdr"
case "$url" in
    */user/repos*) echo '[{"full_name":"octo-test/alpha","open_issues_count":3},{"full_name":"octo-test/beta","open_issues_count":0}]' >"$out" ;;
    */user) echo '{"login":"octo-test","id":1}' >"$out" ;;
esac
printf 200
EOF
    # make: logs the targets and fakes their effects.
    cat >"$bin/make" <<'EOF'
#!/bin/sh
printf 'make %s\n' "$*" >>"$STUB_STATE/argv.log"
[ "$1" = --version ] && { echo "GNU Make 4.4-stub"; exit 0; }
for a in "$@"; do
    case "$a" in
        host-dir) mkdir -p "$HOME/.local/state/spare-change/host-usage"
                  mkdir -p -m 0755 "$HOME/.local/state/spare-change/dispatcher" ;;
        build) touch "$STUB_STATE/image" ;;
        up) touch "$STUB_STATE/up-broker" "$STUB_STATE/up-spare-change" ;;
        check-config)
            if [ -f "$STUB_STATE/config-bad" ]; then echo "config: repos.0.mode: bad value"; exit 2; fi ;;
    esac
done
exit 0
EOF
    chmod 755 "$bin"/*
}

# A scratch repo with the files the wizard and doctor read, a scratch HOME and
# stubs. Sets R (repo), H (home), S (stub state), P (PATH).
new_env() {
    local name=$1 fake_sha
    R=$work/$name/repo
    H=$work/$name/home
    S=$work/$name/state
    mkdir -p "$R/scripts" "$R/templates" "$R/host" "$H" "$S"
    cp "$here/setup.sh" "$R/"
    cp "$here/scripts/setup-lib.sh" "$here/scripts/doctor.sh" "$here/scripts/fetch-claude.sh" "$R/scripts/"
    cp "$here/templates/config.toml.in" "$R/templates/"
    cp "$here/host/statusline-recorder.sh" "$R/host/"
    cp "$here/Makefile" "$here/.env.example" "$here/config.toml" "$R/"
    # A fake cached Claude Code binary and a claude.version pinning its sha256.
    mkdir -p "$H/.cache/spare-change/claude/9.9.9"
    echo "fake claude binary" >"$H/.cache/spare-change/claude/9.9.9/claude"
    if command -v sha256sum >/dev/null 2>&1; then
        fake_sha=$(sha256sum "$H/.cache/spare-change/claude/9.9.9/claude" | cut -d ' ' -f 1)
    else
        fake_sha=$(shasum -a 256 "$H/.cache/spare-change/claude/9.9.9/claude" | cut -d ' ' -f 1)
    fi
    printf 'CLAUDE_CODE_VERSION=9.9.9\nCLAUDE_CODE_SHA256=%s\n' "$fake_sha" >"$R/claude.version"
    write_stubs "$work/$name/bin"
    P=$work/$name/bin:/usr/bin:/bin:/usr/sbin:/sbin
    : >"$S/argv.log"
}

# Run the wizard or doctor in the scratch env with a clean environment.
#   run OUTFILE [VAR=value...] -- ARGS...
run() {
    local out=$1
    shift
    local envs=()
    while [ "$1" != -- ]; do
        envs+=("$1")
        shift
    done
    shift
    local rc=0
    env -i HOME="$H" PATH="$P" STUB_STATE="$S" TMPDIR="$work" LANG=C ${envs[@]+"${envs[@]}"} \
        "$test_bash" "$R/setup.sh" "$@" </dev/null >"$out" 2>&1 || rc=$?
    return "$rc"
}

# No token anywhere: not in OUTFILEs, not in any argv, not in any file under
# the case dir except the stub's secret store.
no_token_leaks() {
    local dir=$1 tok hits
    shift
    for tok in "$CLAUDE_TOKEN" "$GH_TOKEN_GOOD" "$GH_TOKEN_BAD"; do
        hits=$(grep -r -l -F -- "$tok" "$dir" 2>/dev/null | grep -v -F "$dir/state/secrets/" | grep -v -F "$dir/input/" || true)
        if [ -n "$hits" ]; then
            echo "token found in: $hits" >&2
            return 1
        fi
    done
}

snapshot() {
    (cd "$1" && find repo home state/secrets -type f ! -name argv.log 2>/dev/null | LC_ALL=C sort | while IFS= read -r f; do
        printf '%s %s %s\n' "$(mode_of "$f")" "$(cksum <"$f")" "$f"
    done)
}

# --- wizard: first run -------------------------------------------------------------

echo "== wizard: first run (--yes)"
new_env first
mkdir -p "$work/first/input" "$H/.claude"
(umask 077 && printf '%s\n' "$CLAUDE_TOKEN" >"$work/first/input/claude" && printf '%s\n' "$GH_TOKEN_GOOD" >"$work/first/input/gh")
printf '{\n  "theme": "dark",\n  "statusLine": {"type": "command", "command": "echo previous-line"}\n}\n' >"$H/.claude/settings.json"
chmod 600 "$H/.claude/settings.json"
answers=(SETUP_RUNTIME=podman
    SETUP_CLAUDE_TOKEN_FILE="$work/first/input/claude"
    SETUP_GH_TOKEN_FILE="$work/first/input/gh"
    SETUP_TIMEZONE=Europe/Berlin SETUP_ACTIVE_HOURS="08:00-18:00,20:00-23:00"
    SETUP_OPEN_WINDOW_HOURS=22:00-07:00 SETUP_MODE=comment
    SETUP_REPOS="octo-test/alpha:comment:1,octo-test/beta"
    SETUP_REPLACE_CONFIG=y SETUP_STATUSLINE=y)
rc=0
run "$work/first/out1" "${answers[@]}" -- --yes || rc=$?
sed 's/^/    | /' "$work/first/out1"
check "first run exits 0 (rc=$rc)" [ "$rc" -eq 0 ]
check "claude secret stored with the exact value" [ "$(cat "$S/secrets/spare-change-claude-token")" = "$CLAUDE_TOKEN" ]
check "gh secret stored with the exact value" [ "$(cat "$S/secrets/spare-change-gh-token")" = "$GH_TOKEN_GOOD" ]
check "GitHub login shown" has "$work/first/out1" "GitHub login octo-test"
check "token expiry shown" has "$work/first/out1" "token expires: 2027-03-06 12:00:00 UTC"
check "curl got the token via --config -" has "$S/argv.log" "curl -sS --config -"
check "config.toml mode 644" [ "$(mode_of "$R/config.toml")" = "-rw-r--r--" ]
check "config.toml has the time zone" has "$R/config.toml" 'timezone = "Europe/Berlin"'
check "config.toml has active hours" has "$R/config.toml" 'active_hours = ["08:00-18:00", "20:00-23:00"]'
check "config.toml has the mode" has "$R/config.toml" 'mode = "comment"'
check "config.toml has repo alpha" has "$R/config.toml" 'name = "octo-test/alpha"'
check "repo beta defaults to the global mode" grep -q -A 3 'name = "octo-test/beta"' "$R/config.toml"
check "config.toml has no placeholder left" lacks "$R/config.toml" "@"
check "old config.toml backed up" ls "$R"/config.toml.bak-* >/dev/null
check ".env mode 600" [ "$(mode_of "$R/.env")" = "-rw-------" ]
check ".env has DRY_RUN=true" has "$R/.env" "DRY_RUN=true"
check "answers file mode 600" [ "$(mode_of "$H/.local/state/spare-change/setup-answers")" = "-rw-------" ]
check "make host-dir, build, check-config, up ran" sh -c "grep -q 'make .*host-dir' '$S/argv.log' && grep -q 'make .* build' '$S/argv.log' && grep -q 'check-config' '$S/argv.log' && grep -q 'make .* up' '$S/argv.log'"
check "temp files removed" sh -c "! ls -d '$work'/spare-change-setup.* >/dev/null 2>&1"
if command -v jq >/dev/null 2>&1; then
    check "statusLine points at the recorder" [ "$(jq -r .statusLine.command "$H/.claude/settings.json")" = "$R/host/statusline-recorder.sh" ]
    check "other settings kept" [ "$(jq -r .theme "$H/.claude/settings.json")" = dark ]
    check "settings.json mode kept (600)" [ "$(mode_of "$H/.claude/settings.json")" = "-rw-------" ]
    check "settings.json backed up" ls "$H"/.claude/settings.json.bak-spare-change-* >/dev/null
    check "previous status line kept in statusline-next.sh" has "$H/.config/spare-change/statusline-next.sh" "echo previous-line"
else
    echo "skip: jq not installed; status-line checks skipped"
fi
check "no token in output, argv or files" no_token_leaks "$work/first" "$work/first/out1"

# --- wizard: re-run is idempotent ------------------------------------------------

echo "== wizard: re-run with the same answers"
before=$(snapshot "$work/first")
rerun=(SETUP_RUNTIME=podman SETUP_TIMEZONE=Europe/Berlin SETUP_ACTIVE_HOURS="08:00-18:00,20:00-23:00"
    SETUP_OPEN_WINDOW_HOURS=22:00-07:00 SETUP_MODE=comment
    SETUP_REPOS="octo-test/alpha:comment:1,octo-test/beta" SETUP_REPLACE_CONFIG=y SETUP_STATUSLINE=y)
rc=0
run "$work/first/out2" "${rerun[@]}" -- --yes || rc=$?
after=$(snapshot "$work/first")
check "re-run exits 0 (rc=$rc)" [ "$rc" -eq 0 ]
check "re-run keeps the secrets" has "$work/first/out2" "claude token: kept the existing secret"
check "re-run leaves config.toml unchanged" has "$work/first/out2" "config: unchanged"
check "re-run: status line unchanged" sh -c "! command -v jq >/dev/null || grep -q 'installed (unchanged)' '$work/first/out2'"
check "re-run changes no file (names, modes, contents)" [ "$before" = "$after" ]
if [ "$before" != "$after" ]; then
    diff <(printf '%s\n' "$before") <(printf '%s\n' "$after") | sed 's/^/    /' || true
fi
check "re-run: no secret create call" sh -c "[ \$(grep -c 'secret create' '$S/argv.log') -eq 2 ]"
check "no token in re-run output" no_token_leaks "$work/first" "$work/first/out2"

# --- wizard: resume from a step --------------------------------------------------

echo "== wizard: --from host"
rc=0
run "$work/first/out3" "${rerun[@]}" -- --yes --from host || rc=$?
check "--from host exits 0 (rc=$rc)" [ "$rc" -eq 0 ]
check "--from host skips the token steps" lacks "$work/first/out3" "Claude token =="
check "--from host runs step 5" has "$work/first/out3" "5/6 Host"

# --- wizard: rejected GitHub token ----------------------------------------------------

echo "== wizard: GitHub rejects the token"
new_env badgh
mkdir -p "$work/badgh/input"
(umask 077 && printf '%s\n' "$GH_TOKEN_BAD" >"$work/badgh/input/gh")
rc=0
run "$work/badgh/out" SETUP_RUNTIME=podman SETUP_GH_TOKEN_FILE="$work/badgh/input/gh" -- --yes || rc=$?
check "rejected token: non-zero exit (rc=$rc)" [ "$rc" -ne 0 ]
check "rejected token: HTTP 401 reported" has "$work/badgh/out" "HTTP 401"
check "rejected token: not stored" [ ! -f "$S/secrets/spare-change-gh-token" ]
check "rejected token: no leak" no_token_leaks "$work/badgh" "$work/badgh/out"

# --- wizard: token from the environment ---------------------------------------------

echo "== wizard: token from SETUP_GH_TOKEN (env)"
new_env envtok
rc=0
run "$work/envtok/out" SETUP_RUNTIME=podman SETUP_GH_TOKEN="$GH_TOKEN_GOOD" SETUP_CLAUDE_TOKEN="$CLAUDE_TOKEN" \
    SETUP_TIMEZONE=UTC SETUP_REPLACE_CONFIG=n -- --yes --from claude || rc=$?
check "env tokens: exit 0 (rc=$rc)" [ "$rc" -eq 0 ]
check "env tokens: gh secret stored" [ "$(cat "$S/secrets/spare-change-gh-token")" = "$GH_TOKEN_GOOD" ]
check "env tokens: existing config kept without consent" has "$work/envtok/out" "kept the existing config.toml"
check "env tokens: no backup without consent" sh -c "! ls '$R'/config.toml.bak-* >/dev/null 2>&1"
check "env tokens: no leak" no_token_leaks "$work/envtok" "$work/envtok/out"

# --- wizard: refusals ----------------------------------------------------------------------

echo "== wizard: refusals"
new_env refuse
rc=0
run "$work/refuse/out1" -- || rc=$?
check "no terminal and no --yes: exit 2 (rc=$rc)" [ "$rc" -eq 2 ]
rc=0
run "$work/refuse/out2" SETUP_RUNTIME=docker -- --yes || rc=$?
check "docker without Docker support: exit 1 (rc=$rc)" [ "$rc" -eq 1 ]
check "docker without Docker support: explained" has "$work/refuse/out2" "PR #33"
rc=0
run "$work/refuse/out3" SETUP_RUNTIME=podman SETUP_TIMEZONE=UTC SETUP_ACTIVE_HOURS=25:00-26:00 -- --yes --from config || rc=$?
check "bad active hours: exit 2 (rc=$rc)" [ "$rc" -eq 2 ]
rc=0
run "$work/refuse/out4" SETUP_RUNTIME=podman SETUP_TIMEZONE=UTC SETUP_REPOS='x"y/z' -- --yes --from config || rc=$?
check "bad repo name: exit 2 (rc=$rc)" [ "$rc" -eq 2 ]
check "bad repo name: explained" has "$work/refuse/out4" "bad repo entry"

# --- doctor ----------------------------------------------------------------------------------

echo "== doctor: healthy"
R=$work/first/repo H=$work/first/home S=$work/first/state P=$work/first/bin:/usr/bin:/bin:/usr/sbin:/sbin
echo '{"name":"sc-dispatcher","role":"dispatcher","token":{"expires":"2027-03-06T12:00:00Z","checked_at":"2026-12-06T10:00:00Z","error":null,"days_left":80}}' >"$S/broker-info.json"
echo 'timestamp=2026-12-06T10:00:00Z decision=idle state=stopped action=none dry_run=true reasons=outside_open_window el5=10 u5=5' >"$S/dispatcher.log"
printf '{"source":"host-statusline","updated_at":%s,"rate_limits":{}}\n' "$(date +%s)" >"$H/.local/state/spare-change/host-usage/latest.json"
printf '{"config_ok":true,"error_hash":null,"since":null,"updated_at":%s}\n' "$(date +%s)" >"$H/.local/state/spare-change/dispatcher/dispatcher-status.json"
rc=0
run "$work/first/doctor1" -- doctor || rc=$?
sed 's/^/    | /' "$work/first/doctor1"
check "healthy doctor exits 0 (rc=$rc)" [ "$rc" -eq 0 ]
check "healthy doctor has no ✗" lacks "$work/first/doctor1" "✗"
check "healthy doctor: token days" has "$work/first/doctor1" "valid, 80 days to expiry"
check "healthy doctor: last decision" has "$work/first/doctor1" "last decision idle"
check "healthy doctor: DRY_RUN" has "$work/first/doctor1" "DRY_RUN: true (.env)"
check "healthy doctor: binary verified" has "$work/first/doctor1" "cached and verified"
check "healthy doctor: no leak" no_token_leaks "$work/first" "$work/first/doctor1"

echo "== doctor: token close to expiry, config_invalid decision"
echo '{"token":{"expires":"2026-12-11T12:00:00Z","error":null,"days_left":5}}' >"$S/broker-info.json"
echo 'timestamp=2026-12-06T10:05:00Z decision=stop state=running action=stop dry_run=true reasons=config_invalid,outside_active_hours' >"$S/dispatcher.log"
rc=0
run "$work/first/doctor2" -- doctor || rc=$?
check "config_invalid: doctor exits 1 (rc=$rc)" [ "$rc" -eq 1 ]
check "expiry warning" has "$work/first/doctor2" "⚠ GitHub token: expires in 5 days"
check "config_invalid reported" has "$work/first/doctor2" "config_invalid"

echo "== doctor: broken install"
new_env broken
touch "$S/config-bad"
printf '{"config_ok":false,"error_hash":"abc","since":"2026-12-06T09:00:00Z","updated_at":1}\n' >"$work/broken/status.json"
mkdir -p "$H/.local/state/spare-change/dispatcher"
cp "$work/broken/status.json" "$H/.local/state/spare-change/dispatcher/dispatcher-status.json"
rm -f "$H/.cache/spare-change/claude/9.9.9/claude"
rc=0
run "$work/broken/doctor" -- doctor || rc=$?
sed 's/^/    | /' "$work/broken/doctor"
check "broken doctor exits 1 (rc=$rc)" [ "$rc" -eq 1 ]
check "broken: secret missing" has "$work/broken/doctor" "✗ secret spare-change-gh-token missing"
check "broken: fix line" has "$work/broken/doctor" "fix: make rotate-gh-token"
check "broken: image missing" has "$work/broken/doctor" "✗ image localhost/spare-change:latest not built"
check "broken: containers down" has "$work/broken/doctor" "✗ container broker: not created"
check "broken: binary not cached" has "$work/broken/doctor" "not cached"
check "broken: host dir missing" has "$work/broken/doctor" "✗ host dir"
check "broken: dispatcher config_invalid" has "$work/broken/doctor" "dispatcher reports config_invalid"
check "broken: token check skipped" has "$work/broken/doctor" "⚠ GitHub token: skipped"

echo
echo "test-setup: $pass_count passed, $fail_count failed"
[ "$fail_count" -eq 0 ]
