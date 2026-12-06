#!/usr/bin/env bash
# Download the pinned Claude Code binary into a host cache, once per version.
#
#   scripts/fetch-claude.sh              fetch (if needed) and verify
#   scripts/fetch-claude.sh --print-dir  print the cache dir for the pinned version
#
# Version and sha256 come from claude.version at the repo root. The file goes to
#   ${CLAUDE_CACHE_ROOT:-${XDG_CACHE_HOME:-$HOME/.cache}/spare-change/claude}/<version>/claude
# The image build copies it from that dir (an additional build context named
# "claude"), so a rebuild never downloads it again.
#
# A verified file means no network access. An interrupted download is resumed
# (curl -C -) on the next run. A finished file with the wrong sha256 is moved
# aside and the script fails.
set -euo pipefail

repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
pin_file="$repo/claude.version"

# Read KEY=VALUE from claude.version without sourcing it.
pin() {
    local value
    value=$(sed -n "s/^$1=\([^[:space:]]*\)[[:space:]]*\$/\1/p" "$pin_file")
    if [[ -z "$value" ]]; then
        echo "fetch-claude: $1 missing from $pin_file" >&2
        exit 1
    fi
    printf '%s\n' "$value"
}

version=$(pin CLAUDE_CODE_VERSION)
sha256=$(pin CLAUDE_CODE_SHA256)
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || {
    echo "fetch-claude: bad CLAUDE_CODE_VERSION '$version'" >&2
    exit 1
}
[[ "$sha256" =~ ^[0-9a-f]{64}$ ]] || {
    echo "fetch-claude: bad CLAUDE_CODE_SHA256 '$sha256'" >&2
    exit 1
}

cache_root=${CLAUDE_CACHE_ROOT:-${XDG_CACHE_HOME:-$HOME/.cache}/spare-change/claude}
dir="$cache_root/$version"
dest="$dir/claude"
part="$dest.part"
url="https://downloads.claude.ai/claude-code-releases/$version/linux-x64/claude"

if [[ "${1:-}" == "--print-dir" ]]; then
    printf '%s\n' "$dir"
    exit 0
elif [[ $# -gt 0 ]]; then
    echo "usage: $0 [--print-dir]" >&2
    exit 2
fi

verify() { echo "$sha256  $1" | sha256sum -c --status -; }

if [[ -f "$dest" ]]; then
    if verify "$dest"; then
        echo "fetch-claude: $version cached and verified: $dest"
        exit 0
    fi
    echo "fetch-claude: cached $dest fails sha256; moving it aside and fetching again" >&2
    mv -f "$dest" "$dest.bad"
fi

mkdir -p "$dir"
echo "fetch-claude: downloading $version to $part (resumable)"

# No total time cap: each attempt resumes from the partial file and is only
# abandoned when it stalls (under 10 KB/s for 60 s). The loop bounds attempts.
attempts=${CLAUDE_FETCH_ATTEMPTS:-20}
for ((i = 1; i <= attempts; i++)); do
    if curl -fL --no-progress-meter -C - \
        --connect-timeout 20 \
        --speed-limit 10240 --speed-time 60 \
        --retry 5 --retry-all-errors --retry-delay 5 \
        -o "$part" "$url" </dev/null; then
        break
    else
        status=$?
    fi
    # 33: the server refused the range; the partial file is unusable.
    if [[ $status -eq 33 ]]; then
        rm -f "$part"
    fi
    if [[ $i -eq $attempts ]]; then
        echo "fetch-claude: download failed after $attempts attempts (curl exit $status); rerun to resume" >&2
        exit 1
    fi
    echo "fetch-claude: attempt $i/$attempts failed (curl exit $status); resuming" >&2
done

if ! verify "$part"; then
    mv -f "$part" "$dest.bad"
    echo "fetch-claude: sha256 mismatch for $version; refusing it (kept as $dest.bad)" >&2
    exit 1
fi
chmod 755 "$part"
mv -f "$part" "$dest"
echo "fetch-claude: $version downloaded and verified: $dest"
