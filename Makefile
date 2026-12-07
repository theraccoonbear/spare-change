CONTAINER ?= podman
COMPOSE ?= $(CONTAINER) compose
SVC := spare-change
# The image both compose services run. Override to build a test tag.
IMAGE ?= localhost/spare-change:latest
# CLAUDE_CODE_VERSION and CLAUDE_CODE_SHA256: the pinned Claude Code release.
include claude.version
# The dev image tag test, lint and fmt run in. Override from the environment or as a make argument.
DEV_IMAGE ?= localhost/spare-change-dev:latest
DEV_RUN := $(CONTAINER) run --rm --network=none $(DEV_IMAGE)
BROKER := broker
EXEC := $(COMPOSE) exec -T $(SVC)
BROKER_EXEC := $(COMPOSE) exec -T $(BROKER)
SHELL_SCRIPTS := guard/gh guard/git guard/profile.sh host/statusline-recorder.sh \
	scripts/agent-create.sh scripts/secrets-import.sh scripts/rotate-secret.sh \
	scripts/gitleaks.sh scripts/pre-commit.sh scripts/fetch-claude.sh \
	scripts/test-makefile-env.sh
# Written by host/statusline-recorder.sh, mounted read-only into the container.
HOST_USAGE_DIR ?= $(HOME)/.local/state/spare-change/host-usage
# Written by the dispatcher (dispatcher-status.json), read by the recorder.
DISPATCHER_DIR ?= $(HOME)/.local/state/spare-change/dispatcher
CONFIG ?= config.toml
# podman compose prints a banner naming the external compose provider on every
# call; podman-compose(1) documents this variable to turn it off.
export PODMAN_COMPOSE_WARNING_LOGS ?= false
# The host terminal for `make review`: exec -T gives the container no TTY, so
# its width and colour choice are passed in. The recipe sets `color` first,
# because a test inside $$(...) would see a pipe, not the terminal.
HOST_TERM_ENV = -e COLUMNS=$$(tput cols 2>/dev/null || echo 100) -e SPARE_CHANGE_COLOR=$$color
HOST_COLOR = color=never; [ -t 1 ] && [ -z "$${NO_COLOR-}" ] && color=always;

.DEFAULT_GOAL := help
.PHONY: help setup host-dir fetch-claude build up down restart logs status tick config check-config shell \
	dev-image test lint fmt shellcheck agent agent-held agent-revoke broker-list post retriage \
	broker-logs seed attach triage-report secrets-import rotate-gh-token rotate-claude-token \
	hooks leaks review review-show review-approve review-reject review-export review-import

help: ## Show this help
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-14s %s\n", $$1, $$2}'

secrets-import: ## Move the tokens from .env into podman secrets (prints lengths only)
	CONTAINER="$(CONTAINER)" scripts/secrets-import.sh .env

rotate-gh-token: ## Replace the GitHub token secret (hidden prompt or stdin), recreate broker
	CONTAINER="$(CONTAINER)" COMPOSE="$(COMPOSE)" scripts/rotate-secret.sh gh

rotate-claude-token: ## Replace the Claude token secret, recreate the spare-change service
	CONTAINER="$(CONTAINER)" COMPOSE="$(COMPOSE)" scripts/rotate-secret.sh claude

hooks: ## Install the pre-commit hook (gitleaks on staged changes; refuses to overwrite one)
	ln -s ../../scripts/pre-commit.sh .git/hooks/pre-commit

leaks: ## Scan the full git history for secrets with gitleaks (no network)
	CONTAINER="$(CONTAINER)" scripts/gitleaks.sh history

setup: host-dir ## Create .env from .env.example if absent, then build the image
	@test -f .env || cp .env.example .env
	$(MAKE) build

# DISPATCHER_DIR is created mode 0755. compose mounts it with :U, so podman
# chowns it to the container user's (subordinate) uid at each start; 0755
# keeps it traversable for the host user, who reads the 0644 status file.
# 0700 would lock the host user out. Once chowned it is left as it is.
host-dir: ## Create the host dirs compose mounts (host usage read-only, dispatcher status rw)
	@mkdir -p $(HOST_USAGE_DIR)
	@test -d $(DISPATCHER_DIR) || mkdir -p -m 0755 $(DISPATCHER_DIR)

fetch-claude: ## Download the pinned Claude Code binary to the host cache (once per version)
	scripts/fetch-claude.sh

build: fetch-claude ## Build the image from the cached Claude Code binary (no download in the build)
	$(CONTAINER) build -f Containerfile -t $(IMAGE) \
		--build-context claude="$$(scripts/fetch-claude.sh --print-dir)" \
		--build-arg CLAUDE_CODE_VERSION=$(CLAUDE_CODE_VERSION) \
		--build-arg CLAUDE_CODE_SHA256=$(CLAUDE_CODE_SHA256) .

up: host-dir ## Start the broker and dispatcher containers in the background
	$(COMPOSE) up -d

down: ## Stop the container and take it down (the volume is kept)
	$(COMPOSE) down

restart: down up ## Recreate the container (after editing .env or config.toml)

logs: ## Follow the dispatcher logs
	$(COMPOSE) logs -f --tail=100 $(SVC)

broker-logs: ## Follow the broker logs (one line per gh decision)
	$(COMPOSE) logs -f --tail=100 $(BROKER)

status: ## Show config, usage, decision with reasons, agent state, triage progress
	$(EXEC) spare-change status

tick: ## Run one dispatcher tick now (honours dry_run)
	$(EXEC) spare-change dispatch --once

config: ## Validate config.toml inside the container and print it
	$(EXEC) spare-change config

check-config: ## Validate a config file in the image, no service needed: make check-config [CONFIG=path]
	$(CONTAINER) run --rm -i --network=none --entrypoint spare-change $(IMAGE) \
		config --check - < $(CONFIG)

shell: ## Open a login shell in the running container (guard wrappers on PATH)
	$(COMPOSE) exec $(SVC) bash -l

dev-image: ## Build the dev image (pytest, ruff) from the Containerfile
	$(CONTAINER) build --target dev -t $(DEV_IMAGE) -f Containerfile .

test: dev-image ## Run pytest in the dev container (no network)
	$(DEV_RUN) uv run --no-sync pytest

lint: dev-image ## Run ruff check and ruff format --check in the dev container
	$(DEV_RUN) uv run --no-sync ruff check src tests
	$(DEV_RUN) uv run --no-sync ruff format --check src tests

fmt: dev-image ## Format and autofix src/ and tests/ in place (bind mounts with :z)
	$(CONTAINER) run --rm --network=none -v $(CURDIR)/src:/src/src:z \
		-v $(CURDIR)/tests:/src/tests:z $(DEV_IMAGE) \
		sh -c 'uv run --no-sync ruff format src tests && uv run --no-sync ruff check --fix src tests'

shellcheck: ## Run shellcheck on the shell scripts (piped on stdin, no mounts)
	@for f in $(SHELL_SCRIPTS); do echo "shellcheck $$f"; \
		$(CONTAINER) run --rm -i --network=none docker.io/koalaman/shellcheck:stable -s bash - < $$f || exit 1; done

agent: ## Register the dispatcher's agent with the broker and create it
	COMPOSE="$(COMPOSE)" scripts/agent-create.sh

agent-held: ## Held one-issue agent: make agent-held NAME=sc-x ISSUE=owner/repo#N
	@test -n "$(NAME)" && test -n "$(ISSUE)" || { echo "usage: make agent-held NAME=... ISSUE=owner/repo#N"; exit 2; }
	COMPOSE="$(COMPOSE)" scripts/agent-create.sh --name "$(NAME)" --one-issue "$(ISSUE)" --hold

agent-revoke: ## Revoke an agent's broker capability: make agent-revoke NAME=sc-x
	@test -n "$(NAME)" || { echo "usage: make agent-revoke NAME=..."; exit 2; }
	$(BROKER_EXEC) spare-change broker revoke "$(NAME)"

broker-list: ## List the identities registered with the broker (no capabilities)
	$(BROKER_EXEC) spare-change broker list

post: ## Owner: post a held draft: make post REPO=owner/repo ISSUE=N (runs in the broker)
	@test -n "$(REPO)" && test -n "$(ISSUE)" || { echo "usage: make post REPO=owner/repo ISSUE=N"; exit 2; }
	$(BROKER_EXEC) spare-change task post --repo "$(REPO)" --issue "$(ISSUE)"

retriage: ## Owner: queue triaged issues again: make retriage REPO=owner/repo [ISSUES="8 9"] (broker)
	@test -n "$(REPO)" || { echo "usage: make retriage REPO=owner/repo [ISSUES=\"N M\"]"; exit 2; }
	$(BROKER_EXEC) spare-change task retriage --repo "$(REPO)" $(foreach n,$(ISSUES),--issue $(n))

# Review inbox (owner path, broker container). Export and import move the drafts
# as a tar stream through `exec -T` (stdin and stdout), so no host directory is
# mounted. Export refuses to overwrite files already in DIR (tar -k).
review: ## Owner: list held drafts: make review [REPO=owner/repo] [ALL=1] [COLOR=always|never]
	@$(HOST_COLOR) $(COMPOSE) exec -T $(HOST_TERM_ENV) $(BROKER) spare-change review list \
		$(if $(REPO),--repo "$(REPO)") $(if $(ALL),--all) $(if $(COLOR),--color=$(COLOR))

review-show: ## Owner: print a held draft: make review-show REPO=owner/repo ISSUE=N [REPORT=1]
	@test -n "$(REPO)" && test -n "$(ISSUE)" || { echo "usage: make review-show REPO=owner/repo ISSUE=N [REPORT=1]"; exit 2; }
	$(BROKER_EXEC) spare-change review show "$(REPO)" "$(ISSUE)" $(if $(REPORT),--report)

review-approve: ## Owner: post held drafts: make review-approve REPO=owner/repo ISSUES="N M" [FORCE=1]
	@test -n "$(REPO)" && test -n "$(ISSUES)$(ISSUE)" || { echo "usage: make review-approve REPO=owner/repo ISSUES=\"N M\" [FORCE=1]"; exit 2; }
	$(BROKER_EXEC) spare-change review approve "$(REPO)" $(ISSUES) $(ISSUE) $(if $(FORCE),--force)

# REASON reaches the shell as an environment variable, so quotes in it are safe.
review-reject: export REASON := $(value REASON)
review-reject: ## Owner: reject a held draft: make review-reject REPO=owner/repo ISSUE=N REASON="..."
	@test -n "$(REPO)" && test -n "$(ISSUE)" && test -n "$$REASON" || { echo "usage: make review-reject REPO=owner/repo ISSUE=N REASON=\"...\""; exit 2; }
	$(BROKER_EXEC) spare-change review reject "$(REPO)" "$(ISSUE)" --reason "$$REASON"

review-export: ## Owner: copy held drafts to a host dir: make review-export DIR=path [REPO=owner/repo]
	@test -n "$(DIR)" || { echo "usage: make review-export DIR=path [REPO=owner/repo]"; exit 2; }
	mkdir -p "$(DIR)"
	$(BROKER_EXEC) spare-change review export $(if $(REPO),--repo "$(REPO)") - | tar -x -k -C "$(DIR)"

review-import: ## Owner: replace held drafts with the edited *.comment.md in DIR: make review-import DIR=path
	@test -n "$(DIR)" || { echo "usage: make review-import DIR=path"; exit 2; }
	tar -c -C "$(DIR)" --exclude='*/history' . | $(BROKER_EXEC) spare-change review import -

seed: ## Send one short prompt so mngr usage has data
	$(EXEC) spare-change agent seed

attach: ## Attach to the agent's tmux session (detach with Ctrl-b d)
	$(COMPOSE) exec $(SVC) spare-change agent attach

triage-report: ## List the local triage reports
	$(EXEC) spare-change task reports
