
SHELL := /bin/sh

PYTHON ?= python3
NPM ?= npm
DOCKER ?= docker
COMPOSE ?= $(DOCKER) compose

BACKEND_DIR := backend
MCP_DIR := mcp-server
FRONTEND_DIR := frontend

BACKEND_HOST ?= 0.0.0.0
BACKEND_PORT ?= 8000

MCP_HOST ?= 0.0.0.0
MCP_PORT ?= 8001

FRONTEND_HOST ?= 0.0.0.0
FRONTEND_PORT ?= 5173

# Each Python service runs from its own virtualenv. PYTHON is only the
# system interpreter used to create/repair the venv (system pip installs
# are blocked on Debian/Ubuntu by PEP 668 "externally-managed-environment").
BACKEND_VENV_PYTHON := $(BACKEND_DIR)/.venv/bin/python
MCP_VENV_PYTHON := $(MCP_DIR)/.venv/bin/python

.DEFAULT_GOAL := help

.PHONY: \
	help env check-env check-docker \
	install install-backend install-mcp install-frontend \
	test test-backend test-mcp test-frontend \
	lint lint-backend lint-mcp lint-frontend \
	build build-frontend check \
	clean clean-python clean-frontend \
	compose-config up up-build down down-v down-volumes \
	restart logs logs-backend logs-mcp logs-frontend ps \
	dev dev-backend dev-mcp dev-frontend \
	format format-backend format-mcp \
	shell-backend shell-mcp \
	docker-build docker-pull docker-prune

help:
	@awk 'BEGIN {FS = ":.*##"; printf "\nUsage: make <command>\n\nCommands:\n"} /^[a-zA-Z][a-zA-Z0-9_-]*:.*##/ {printf "  %-22s %s\n", $$1, $$2} END {print ""}' $(MAKEFILE_LIST)

env:
	@if [ -f .env ]; then \
		echo ".env already exists."; \
	else \
		test -f .env.example || { echo ".env.example not found."; exit 1; }; \
		cp .env.example .env; \
		echo ".env created."; \
	fi

check-env:
	@test -f .env || { echo ".env missing. Run make env."; exit 1; }

install: install-backend install-mcp install-frontend

install-backend:
	@if [ ! -x "$(BACKEND_VENV_PYTHON)" ]; then \
		echo "Creating $(BACKEND_DIR)/.venv with $(PYTHON) ..."; \
		$(PYTHON) -m venv $(BACKEND_DIR)/.venv || { echo "error: venv creation failed. Install it with: sudo apt install python3-full python3.14-venv (match your PYTHON version)"; exit 1; }; \
	fi
	cd $(BACKEND_DIR) && .venv/bin/python -m pip install -e '.[dev]'

install-mcp:
	@if [ ! -x "$(MCP_VENV_PYTHON)" ]; then \
		echo "Creating $(MCP_DIR)/.venv with $(PYTHON) ..."; \
		$(PYTHON) -m venv $(MCP_DIR)/.venv || { echo "error: venv creation failed. Install it with: sudo apt install python3-full python3.14-venv (match your PYTHON version)"; exit 1; }; \
	fi
	cd $(MCP_DIR) && .venv/bin/python -m pip install -e '.[dev]'

# Guards for targets that run inside a venv: fail with guidance if missing.
$(BACKEND_VENV_PYTHON):
	@echo "error: backend virtual environment not found. Run 'make install-backend' first." >&2; exit 1

$(MCP_VENV_PYTHON):
	@echo "error: mcp-server virtual environment not found. Run 'make install-mcp' first." >&2; exit 1

install-frontend:
	cd $(FRONTEND_DIR) && $(NPM) install

test: test-backend test-mcp test-frontend

test-backend: $(BACKEND_VENV_PYTHON)
	cd $(BACKEND_DIR) && .venv/bin/python -m pytest

test-mcp: $(MCP_VENV_PYTHON)
	cd $(MCP_DIR) && .venv/bin/python -m pytest

test-frontend:
	cd $(FRONTEND_DIR) && $(NPM) run test

lint: lint-backend lint-mcp lint-frontend

lint-backend: $(BACKEND_VENV_PYTHON)
	cd $(BACKEND_DIR) && .venv/bin/python -m ruff check .

lint-mcp: $(MCP_VENV_PYTHON)
	cd $(MCP_DIR) && .venv/bin/python -m ruff check .

lint-frontend:
	cd $(FRONTEND_DIR) && $(NPM) run lint

format: format-backend format-mcp

format-backend: $(BACKEND_VENV_PYTHON)
	cd $(BACKEND_DIR) && .venv/bin/python -m ruff format .

format-mcp: $(MCP_VENV_PYTHON)
	cd $(MCP_DIR) && .venv/bin/python -m ruff format .

build: build-frontend

build-frontend:
	cd $(FRONTEND_DIR) && $(NPM) run build

check: lint test build

clean: clean-python clean-frontend

clean-python:
	@find $(BACKEND_DIR) $(MCP_DIR) \
		-type d \( -name "__pycache__" -o -name ".pytest_cache" -o -name ".ruff_cache" -o -name ".mypy_cache" \) \
		-prune -exec rm -rf {} +
	@find $(BACKEND_DIR) $(MCP_DIR) \
		-type f \( -name "*.pyc" -o -name "*.pyo" \) \
		-delete

clean-frontend:
	@rm -rf $(FRONTEND_DIR)/node_modules
	@rm -rf $(FRONTEND_DIR)/dist
	@rm -rf $(FRONTEND_DIR)/.vite
	@echo "Cleanup completed."

check-docker:
	@command -v $(DOCKER) >/dev/null 2>&1 || { echo "Docker is not installed."; exit 1; }
	@$(DOCKER) compose version >/dev/null 2>&1 || { echo "Docker Compose V2 unavailable."; exit 1; }
	@$(DOCKER) info >/dev/null 2>&1 || { echo "Docker daemon is not running."; exit 1; }

compose-config: env check-docker
	$(COMPOSE) config

up: env check-docker
	$(COMPOSE) up -d --remove-orphans

up-build: env check-docker
	$(COMPOSE) up -d --build --remove-orphans

down: env check-docker
	$(COMPOSE) down --remove-orphans

down-v: env check-docker
	$(COMPOSE) down -v --remove-orphans

down-volumes: down-v

restart: env check-docker
	$(COMPOSE) restart

ps: env check-docker
	$(COMPOSE) ps

logs: env check-docker
	$(COMPOSE) logs --follow

logs-backend: env check-docker
	$(COMPOSE) logs --follow backend

logs-mcp: env check-docker
	$(COMPOSE) logs --follow mcp-server

logs-frontend: env check-docker
	$(COMPOSE) logs --follow frontend

docker-build: env check-docker
	$(COMPOSE) build

docker-pull: env check-docker
	$(COMPOSE) pull

docker-prune: check-docker
	$(DOCKER) system prune -f

dev:
	@echo "Terminal 1: make dev-backend"
	@echo "Terminal 2: make dev-mcp"
	@echo "Terminal 3: make dev-frontend"

dev-backend: $(BACKEND_VENV_PYTHON)
	cd $(BACKEND_DIR) && .venv/bin/python -m uvicorn app.main:app --reload --host $(BACKEND_HOST) --port $(BACKEND_PORT)

dev-mcp: $(MCP_VENV_PYTHON)
	cd $(MCP_DIR) && .venv/bin/python -m app.main

dev-frontend:
	cd $(FRONTEND_DIR) && $(NPM) run dev -- --host $(FRONTEND_HOST) --port $(FRONTEND_PORT)

shell-backend: $(BACKEND_VENV_PYTHON)
	cd $(BACKEND_DIR) && . .venv/bin/activate && /bin/sh

shell-mcp: $(MCP_VENV_PYTHON)
	cd $(MCP_DIR) && . .venv/bin/activate && /bin/sh
