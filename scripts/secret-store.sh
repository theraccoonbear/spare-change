# shellcheck shell=bash
# Where the two tokens are stored, for scripts/secrets-import.sh and
# scripts/rotate-secret.sh (sourced, not run).
#
# Backend, from CONTAINER (default podman):
#   podman   podman secrets (`podman secret create --replace`)
#   docker   files: SPARE_CHANGE_SECRETS_DIR/<name>, default
#            ${XDG_CONFIG_HOME:-$HOME/.config}/spare-change/secrets/<name>,
#            dir mode 0700, files mode 0600. compose.docker.yaml mounts them
#            with compose `secrets: file:`. Plain docker compose has no
#            `docker secret create` without Swarm.
#
# Values arrive on stdin and are never printed; only names and lengths are.

secret_backend() {
    case "$(basename "${CONTAINER:-podman}")" in
        docker) echo file ;;
        *) echo podman ;;
    esac
}

secrets_dir() {
    printf '%s\n' "${SPARE_CHANGE_SECRETS_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/spare-change/secrets}"
}

# Human-readable place of secret NAME, for messages.
secret_where() {
    if [ "$(secret_backend)" = file ]; then
        echo "secret file $(secrets_dir)/$1"
    else
        echo "podman secret $1"
    fi
}

# Store stdin as secret NAME, replacing any earlier value.
secret_put() {
    local name=$1 dir tmp
    if [ "$(secret_backend)" = podman ]; then
        timeout 30 "${CONTAINER:-podman}" secret create --replace "$name" - >/dev/null
        return
    fi
    dir=$(secrets_dir)
    (umask 077 && mkdir -p "$dir")
    chmod 700 "$dir"
    tmp=$(umask 077 && mktemp "$dir/.$name.XXXXXX")
    if ! cat >"$tmp"; then
        rm -f "$tmp"
        return 1
    fi
    chmod 600 "$tmp"
    mv -f "$tmp" "$dir/$name"
}

# Whether secret NAME exists.
secret_exists() {
    if [ "$(secret_backend)" = file ]; then
        [ -f "$(secrets_dir)/$1" ]
    else
        timeout 30 "${CONTAINER:-podman}" secret exists "$1" </dev/null
    fi
}

# Length in characters of secret NAME (newlines not counted), 0 if absent.
secret_length() {
    if [ "$(secret_backend)" = file ]; then
        tr -d '\n' <"$(secrets_dir)/$1" 2>/dev/null | wc -c
    else
        timeout 30 "${CONTAINER:-podman}" secret inspect --showsecret --format '{{.SecretData}}' "$1" \
            </dev/null 2>/dev/null | tr -d '\n' | wc -c
    fi
}
