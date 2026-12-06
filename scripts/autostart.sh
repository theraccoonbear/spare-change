#!/usr/bin/env bash
# Start Spare Change on boot via a systemd user unit that runs `podman compose
# up -d` (compose.yaml stays the single source of truth).
#
#   scripts/autostart.sh install     render the unit, daemon-reload, enable it
#   scripts/autostart.sh uninstall   disable it, remove the unit, daemon-reload
#   scripts/autostart.sh status      show enablement, state and linger
#   scripts/autostart.sh render      print the rendered unit to stdout
#
# Writes only ~/.config/systemd/user (or $UNIT_DIR). Never uses sudo, never
# changes linger and never starts the unit.
set -euo pipefail

repo=$(cd "$(dirname "$0")/.." && pwd)
unit=spare-change.service
template=$repo/host/systemd/$unit.in
unit_dir=${UNIT_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user}
podman=${PODMAN:-$(command -v podman || true)}

render() {
    [[ -n $podman ]] || { echo "podman not found; set PODMAN=/path/to/podman" >&2; exit 1; }
    case $repo$podman in
        *[[:space:]]*) echo "paths with whitespace are not supported: $repo $podman" >&2; exit 1 ;;
    esac
    sed -e "s|@REPO@|$repo|g" -e "s|@PODMAN@|$podman|g" "$template"
}

linger() { loginctl show-user "$USER" -p Linger 2>/dev/null || echo "Linger=unknown"; }

case ${1:-} in
    render) render ;;
    install)
        mkdir -p "$unit_dir"
        render >"$unit_dir/$unit"
        systemctl --user daemon-reload
        systemctl --user enable "$unit"
        echo "Installed $unit_dir/$unit (enabled, not started)."
        if [[ $(linger) != Linger=yes ]]; then
            echo "Linger is off: the unit starts only after you log in. Run: loginctl enable-linger" >&2
        fi
        ;;
    uninstall)
        systemctl --user disable "$unit" || true
        rm -f "$unit_dir/$unit"
        systemctl --user daemon-reload
        echo "Removed $unit. Running containers are untouched (make down stops them)."
        ;;
    status)
        linger
        systemctl --user is-enabled "$unit" || true
        systemctl --user --no-pager status "$unit" || true
        ;;
    *)
        echo "usage: $0 install|uninstall|status|render" >&2
        exit 2
        ;;
esac
