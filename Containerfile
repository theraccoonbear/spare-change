# Spare Change dispatcher image. Builds with podman or docker.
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

FROM ${BASE_IMAGE}

ARG MNGR_VERSION=0.3.1
ARG MNGR_USAGE_VERSION=0.2.1
ARG MNGR_CLAUDE_VERSION=0.3.1
ARG MNGR_CLAUDE_USAGE_VERSION=0.2.1
ARG CLAUDE_CODE_VERSION=2.1.335
ARG AGENT_UID=1000

COPY --from=uv /uv /uvx /usr/local/bin/

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bash ca-certificates curl gh git jq procps rsync tini tmux xxd \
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

COPY scripts/ /opt/spare-change/scripts/
RUN chmod -R a+rX /opt/spare-change \
    && chmod +x /opt/spare-change/scripts/*.sh \
    && mkdir -p /home/agent/.claude/skills/groom-agent-ok /home/agent/workspace \
    && chown -R agent:agent /home/agent

USER agent
WORKDIR /home/agent
ENV HOME=/home/agent

ENTRYPOINT ["tini","--","/opt/spare-change/scripts/entrypoint.sh"]
