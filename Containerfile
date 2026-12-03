# Spare Change dispatcher image. Builds with podman or docker.
ARG UV_VERSION=0.13.12
FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv

FROM docker.io/library/python:3.12-slim-bookworm

ARG MNGR_VERSION=0.3.1
ARG MNGR_USAGE_VERSION=0.2.1
ARG MNGR_CLAUDE_VERSION=0.3.1
ARG MNGR_CLAUDE_USAGE_VERSION=0.2.1
ARG CLAUDE_CODE_VERSION=2.1.335
ARG AGENT_UID=1000

COPY --from=uv /uv /uvx /usr/local/bin/

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        bash ca-certificates curl gh git jq tini tmux \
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

# Claude Code: run the installer under a private HOME, then link the binary.
RUN mkdir -p /opt/claude-home && chown agent:agent /opt/claude-home
USER agent
RUN curl -fsSL https://claude.ai/install.sh | HOME=/opt/claude-home bash -s "${CLAUDE_CODE_VERSION}"
USER root
RUN ln -s "$(readlink -f /opt/claude-home/.local/bin/claude)" /usr/local/bin/claude \
    && chmod -R a+rX /opt/claude-home

COPY scripts/ /opt/spare-change/scripts/
RUN chmod -R a+rX /opt/spare-change \
    && chmod +x /opt/spare-change/scripts/*.sh \
    && mkdir -p /home/agent/.claude/skills/groom-agent-ok /home/agent/workspace \
    && chown -R agent:agent /home/agent

USER agent
WORKDIR /home/agent
ENV HOME=/home/agent

ENTRYPOINT ["tini","--","/opt/spare-change/scripts/entrypoint.sh"]
