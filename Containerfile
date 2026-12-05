# Spare Change image. Builds with podman or docker.
#
# Stages:
#   uv         the uv binary
#   claude-dl  downloads and verifies the pinned Claude Code binary
#   gh-dl      downloads and verifies the pinned GitHub CLI (gh)
#   app-build  installs the spare-change package into a venv from uv.lock
#   dev        dev tools (pytest, ruff) plus the sources; used by make test/lint
#   (final)    the runtime image
ARG UV_VERSION=0.13.12
ARG BASE_IMAGE=docker.io/library/python:3.12-slim-bookworm
FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv

# Download stage: fetches the pinned Claude Code binary and verifies its
# sha256. The checksum comes from the release manifest for linux-x64 (glibc):
# https://downloads.claude.ai/claude-code-releases/${CLAUDE_CODE_VERSION}/manifest.json
# When bumping CLAUDE_CODE_VERSION, update CLAUDE_CODE_SHA256 as well.
FROM ${BASE_IMAGE} AS claude-dl
ARG CLAUDE_CODE_VERSION=2.1.335
ARG CLAUDE_CODE_SHA256=bddfd8542422b9ffa26d9d21e5cad439fa825a211ec471cbe36b79ba51fbd848
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL --retry 5 --retry-all-errors --connect-timeout 20 --max-time 600 \
        -o /claude \
        "https://downloads.claude.ai/claude-code-releases/${CLAUDE_CODE_VERSION}/linux-x64/claude" \
    && echo "${CLAUDE_CODE_SHA256}  /claude" | sha256sum -c - \
    && chmod 755 /claude

# Download stage: fetches the pinned GitHub CLI release tarball and verifies its
# sha256. The checksum is the linux_amd64.tar.gz line of the release's
# gh_${GH_VERSION}_checksums.txt:
# https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_checksums.txt
# When bumping GH_VERSION, update GH_SHA256 as well. The binary is installed at
# /usr/bin/gh, the path the guard (guard.REAL) execs.
FROM ${BASE_IMAGE} AS gh-dl
ARG GH_VERSION=2.105.0
ARG GH_SHA256=79e7ab5db738c48777b696e374f8b428f0647debfb424f44d2f426370407fe2f
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL --retry 5 --retry-all-errors --connect-timeout 20 --max-time 300 \
        -o /gh.tar.gz \
        "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_linux_amd64.tar.gz" \
    && echo "${GH_SHA256}  /gh.tar.gz" | sha256sum -c - \
    && tar -xzf /gh.tar.gz -C / \
    && install -m 755 "/gh_${GH_VERSION}_linux_amd64/bin/gh" /gh

# App build stage: dependencies first (cached while uv.lock is unchanged), then
# the package itself, non-editable, into /opt/spare-change/venv.
FROM ${BASE_IMAGE} AS app-build
COPY --from=uv /uv /usr/local/bin/
ENV UV_PROJECT_ENVIRONMENT=/opt/spare-change/venv \
    UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never
WORKDIR /src
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY README.md ./
COPY src/ src/
RUN uv sync --frozen --no-dev --no-editable

# Dev stage: runs tests and lint with no network and no bind mounts.
FROM ${BASE_IMAGE} AS dev
COPY --from=uv /uv /usr/local/bin/
# jq: the host status-line recorder (host/) is tested here too.
RUN apt-get update \
    && apt-get install -y --no-install-recommends jq \
    && rm -rf /var/lib/apt/lists/*
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONDONTWRITEBYTECODE=1 \
    RUFF_NO_CACHE=true
WORKDIR /src
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project
COPY README.md config.toml ./
COPY src/ src/
COPY templates/ templates/
COPY skills/ skills/
COPY tests/ tests/
COPY guard/ guard/
COPY host/ host/
CMD ["uv", "run", "--no-sync", "pytest"]

FROM ${BASE_IMAGE}

ARG MNGR_VERSION=0.3.1
ARG MNGR_USAGE_VERSION=0.2.1
ARG MNGR_CLAUDE_VERSION=0.3.1
ARG MNGR_CLAUDE_USAGE_VERSION=0.2.1
ARG CLAUDE_CODE_VERSION=2.1.335
ARG GH_VERSION=2.105.0
ARG AGENT_UID=1000

COPY --from=uv /uv /uvx /usr/local/bin/

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bash ca-certificates curl git jq procps rsync tini tmux xxd \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid "${AGENT_UID}" --shell /bin/bash agent

# Tools live outside /home/agent because that path is a volume at run time and
# a volume would shadow (and never refresh) anything installed there.
ENV UV_TOOL_DIR=/opt/uv/tools \
    UV_TOOL_BIN_DIR=/usr/local/bin \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    DISABLE_AUTOUPDATER=1

RUN uv tool install "imbue-mngr==${MNGR_VERSION}" \
        --with "imbue-mngr-usage==${MNGR_USAGE_VERSION}" \
        --with "imbue-mngr-claude==${MNGR_CLAUDE_VERSION}" \
        --with "imbue-mngr-claude-usage==${MNGR_CLAUDE_USAGE_VERSION}" \
    && chmod -R a+rX /opt/uv

# Claude Code: pinned standalone binary from the claude-dl stage. The build
# fails if the installed version differs from CLAUDE_CODE_VERSION.
COPY --from=claude-dl /claude /opt/claude/claude
RUN ln -s /opt/claude/claude /usr/local/bin/claude \
    && claude --version | grep -q "^${CLAUDE_CODE_VERSION} "

# GitHub CLI: pinned release binary from the gh-dl stage, at /usr/bin/gh where
# the guard wrappers exec it. The build fails on a version mismatch.
COPY --from=gh-dl /gh /usr/bin/gh
RUN gh --version | grep -q "^gh version ${GH_VERSION} "

# spare-change: the venv from app-build, the CLI on PATH, and the gh/git
# wrappers in /opt/spare-change/bin (gh: broker client; git: local guard). The
# wrappers are put first on PATH for login and interactive shells (the
# agent's), not for the dispatcher process, because mngr itself needs plain
# git. /run/spare-change (broker socket) and /var/lib/spare-change/broker
# (broker state) are volume mount points; their ownership seeds the volumes.
COPY --from=app-build /opt/spare-change/venv /opt/spare-change/venv
COPY guard/gh guard/git /opt/spare-change/bin/
COPY guard/profile.sh /etc/profile.d/spare-change-guard.sh
# Prompt and report templates (spare_change.templates reads them from here).
COPY templates/ /opt/spare-change/templates/
RUN ln -s /opt/spare-change/venv/bin/spare-change /usr/local/bin/spare-change \
    && chmod 755 /opt/spare-change/bin/gh /opt/spare-change/bin/git \
    && printf '\n. /etc/profile.d/spare-change-guard.sh\n' >> /etc/bash.bashrc \
    && chmod -R a+rX /opt/spare-change \
    && spare-change --version \
    && mkdir -p /etc/spare-change /home/agent/.claude/skills/spare-change-triage \
        /home/agent/workspace /home/agent/.spare-change \
        /run/spare-change /var/lib/spare-change/broker \
    && chown -R agent:agent /home/agent /run/spare-change /var/lib/spare-change/broker \
    && chmod 700 /run/spare-change /var/lib/spare-change/broker

USER agent
WORKDIR /home/agent
ENV HOME=/home/agent \
    SPARE_CHANGE_CONFIG=/etc/spare-change/config.toml

ENTRYPOINT ["tini", "--", "spare-change", "dispatch"]
