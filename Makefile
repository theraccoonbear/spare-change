CONTAINER ?= podman
COMPOSE ?= $(CONTAINER) compose
SVC := spare-change
SCRIPTS := /opt/spare-change/scripts

.DEFAULT_GOAL := help
.PHONY: help setup build up down logs status shell test agent seed attach

help: ## Show this help
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-8s %s\n", $$1, $$2}'

setup: ## Create .env from .env.example if absent, then build the image
	@test -f .env || cp .env.example .env
	$(COMPOSE) build

build: ## Build the image
	$(COMPOSE) build

up: ## Start the dispatcher container in the background
	$(COMPOSE) up -d

down: ## Stop the container and take it down (the volume is kept)
	$(COMPOSE) down

logs: ## Follow the dispatcher logs
	$(COMPOSE) logs -f --tail=100 $(SVC)

status: ## Run one dispatcher tick inside the running container
	$(COMPOSE) exec -T $(SVC) bash $(SCRIPTS)/dispatch.sh

shell: ## Open a shell in the running container
	$(COMPOSE) exec $(SVC) bash

test: ## Run the host tests (needs bash and jq)
	bash tests/test-dispatch.sh

agent: ## Create the mngr agent in the container (needs credentials in .env)
	$(COMPOSE) exec -T $(SVC) bash $(SCRIPTS)/create-agent.sh

seed: ## Send one short prompt so mngr usage has data
	$(COMPOSE) exec -T $(SVC) bash $(SCRIPTS)/seed-usage.sh

attach: ## Attach to the agent's tmux session (detach with Ctrl-b d)
	$(COMPOSE) exec $(SVC) bash $(SCRIPTS)/attach.sh
