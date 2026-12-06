#!/bin/bash
# CI helper (macos-latest): shellcheck and the stubbed tests of the setup
# wizard and doctor, with the code under test run by macOS's own /bin/bash
# (3.2). No container runtime, network or real token is used.
set -euo pipefail

cd "$(dirname "$0")/.."

/bin/bash --version | head -n 1
major=$(/bin/bash -c 'echo "${BASH_VERSINFO[0]}"')
if [ "$major" != 3 ]; then
    echo "ci-macos: expected bash 3.x at /bin/bash, got major version $major" >&2
    exit 1
fi

# The runner image may or may not ship shellcheck; Homebrew is the runner's
# package manager.
if ! command -v shellcheck >/dev/null 2>&1; then
    HOMEBREW_NO_AUTO_UPDATE=1 brew install shellcheck </dev/null
fi
shellcheck --version | head -n 2
for f in setup.sh scripts/setup-lib.sh scripts/doctor.sh scripts/test-setup.sh scripts/ci-macos.sh; do
    echo "shellcheck $f"
    shellcheck -s bash "$f" </dev/null
done

SC_TEST_BASH=/bin/bash /bin/bash scripts/test-setup.sh </dev/null
