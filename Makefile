.DEFAULT_GOAL := help
SHELL := /bin/bash
API := apps/api
WEB := apps/web
GATEWAY := apps/gateway
CLI := apps/cli
TEST_COMPOSE := docker compose -f docker-compose.test.yml
.PHONY: help setup dev up down build restart demo demo-reset migrate seed test test-unit test-gateway test-cli \
        test-rust test-python test-integration test-web test-sdk test-live test-e2e lint format typecheck check-presets quality \
        benchmark bench-routing logs health doctor backup restore test-services screenshots

help: ## Show this list
	@grep -E '^[a-z0-9-]+:.*##' $(MAKEFILE_LIST) | awk -F ':.*## ' '{printf "  %-18s %s\n", $$1, $$2}'

setup: ## Create .env with generated secrets and install dependencies
	python3 scripts/setup_env.py
	cd $(API) && uv sync
	cd packages/python-sdk && uv sync
	cd $(WEB) && npm ci

dev: ## Run API, gateway, worker and web on the host with reload
	python3 scripts/setup_env.py
	./scripts/dev.sh

up: ## Build and start the whole stack in Docker
	python3 scripts/setup_env.py
	docker compose up -d --build --wait
	@docker compose kill -s HUP prometheus 2>/dev/null || true # reload a changed configuration
	@$(MAKE) --no-print-directory health

build: ## Build the images
	python3 scripts/setup_env.py
	docker compose build

restart: ## Restart the application services, leaving the databases running
	docker compose restart api gateway worker web edge

doctor: ## Check Docker, configuration, ports, services and migrations (prints no secrets)
	@python3 scripts/doctor.py

backup: ## Dump the database to backups/
	@./scripts/backup.sh

restore: ## Replace the database with a dump: make restore FILE=backups/x.dump CONFIRM=yes
	@./scripts/restore.sh "$(FILE)" "$(CONFIRM)"

down: ## Stop the stack (data volumes are kept)
	docker compose down

demo: ## Start everything with demo data and one-click sign-in
	python3 scripts/setup_env.py --demo
	docker compose up -d --build --wait
	@docker compose kill -s HUP prometheus 2>/dev/null || true # reload a changed configuration
	docker compose exec api python -m app.services.demo
	@./scripts/urls.sh

demo-reset: ## Recreate the demo account and its history
	docker compose exec api python -m app.services.demo --reset

migrate: ## Apply database migrations
	docker compose run --rm migrate

seed: ## Create demo data if it is missing
	docker compose exec api python -m app.services.demo

test-services: ## Start throwaway PostgreSQL and Redis for tests
	$(TEST_COMPOSE) up -d --wait

test: quality test-unit test-gateway test-cli test-integration test-sdk test-web ## Everything except E2E

test-unit: ## Backend unit tests
	cd $(API) && uv run pytest tests/unit -q

test-gateway: test-services ## Gateway lints and unit tests, then the backend suite on the Rust engine
	cd $(GATEWAY) && cargo fmt --check && cargo clippy --all-targets --locked -- -D warnings
	cd $(GATEWAY) && cargo test --locked && cargo build --locked
	cd $(CLI) && cargo build --locked # some backend tests drive the relay command
	cd $(API) && RELAY_TEST_ENGINE=rust uv run pytest -q -n 4

test-rust: test-gateway ## Same as test-gateway

test-cli: test-services ## The relay command: lints, unit tests, a simulated Docker, and a real server
	cd $(CLI) && cargo fmt --check && cargo clippy --all-targets --locked -- -D warnings
	cd $(CLI) && cargo test --locked && cargo build --locked
	cd $(API) && uv run pytest -q tests/contract/test_cli.py

test-python: test-unit test-integration test-sdk ## All Python tests

test-integration: test-services ## Backend suite on the Python engine, with coverage
	cd $(API) && uv run pytest -q -n 4 --cov --cov-report=term

test-web: ## Frontend unit tests
	cd $(WEB) && npm test

# One model at a time, and unloaded after it: two of them can exhaust the memory of a small machine.
PAIRS = $(CURDIR)/apps/gateway/target/pairs
LIVE = cd $(API) && RELAY_TEST_ENGINE=rust uv run pytest -q
test-live: ## Against a local Ollama: make test-live MODEL=qwen3:4b VISION=qwen3-vl:2b or EMBED=nomic-embed-text (any of them, already pulled)
	@test -n "$(MODEL)$(VISION)$(EMBED)" || { echo "Name a model: make test-live MODEL=qwen3:4b"; exit 2; }
ifneq ($(MODEL),)
	export RELAY_LIVE_OLLAMA_MODEL=$(MODEL); ($(LIVE) tests/live/test_ollama.py); code=$$?; ollama stop $(MODEL); exit $$code
endif
ifneq ($(VISION),)
	export RELAY_LIVE_VISION_MODEL=$(VISION); ($(LIVE) tests/live/test_ollama_vision.py); code=$$?; ollama stop $(VISION); exit $$code
endif
ifneq ($(EMBED),)
	export RELAY_LIVE_EMBED_MODEL=$(EMBED) RELAY_PAIR_VECTORS=$(PAIRS)-vectors.json RELAY_PAIR_REPORT=$(PAIRS)-report.json; \
	($(LIVE) -s tests/live/test_ollama_embeddings.py) && cd $(GATEWAY) && cargo test -q --locked semantic_quality -- --ignored; \
	code=$$?; ollama stop $(EMBED); exit $$code
endif

test-sdk: ## Python SDK tests
	cd packages/python-sdk && uv run pytest -q

test-e2e: ## Playwright against the running demo stack (make demo), plus a simulated model server
	docker compose -f docker-compose.yml -f docker-compose.models.yml up -d --wait
	cd $(WEB) && npx playwright test

quality: lint typecheck check-presets ## Everything that is checked without running tests

lint: ## Lint and check formatting: Rust, backend, SDK and frontend
	cd $(GATEWAY) && cargo fmt --check && cargo clippy --all-targets --locked -- -D warnings
	cd $(CLI) && cargo fmt --check && cargo clippy --all-targets --locked -- -D warnings
	cd $(API) && uv run ruff check . && uv run ruff format --check .
	cd packages/python-sdk && uv run ruff check . && uv run ruff format --check .
	cd $(WEB) && npm run lint

format: ## Format Rust, backend and SDK
	cd $(GATEWAY) && cargo fmt
	cd $(CLI) && cargo fmt
	cd $(API) && uv run ruff check --fix . && uv run ruff format .
	cd packages/python-sdk && uv run ruff check --fix . && uv run ruff format .

check-presets: ## Check the provider presets, and that tests and pages exist for each
	cd $(API) && uv run python -m app.providers.validate

typecheck: ## mypy (strict) and tsc
	cd $(API) && uv run mypy app
	cd packages/python-sdk && uv run mypy relay_sdk
	cd $(WEB) && npm run typecheck

bench-routing: test-services ## Time the steps of a routing decision by policy size
	cd $(GATEWAY) && RELAY_REDIS_URL=redis://localhost:56379/14 RELAY_DATABASE_URL=postgresql://unused \
		RELAY_SECRET_KEY=only-for-this-measurement-aaaaaaaaaaaa RELAY_INTERNAL_KEY=only-for-this-measurement-bbbbbbbbbbbb \
		RELAY_ENCRYPTION_KEYS=unused cargo test --release --locked --lib cost_by_step -- --ignored --nocapture

benchmark: ## Load-test the simulated providers and write benchmarks/results
	python3 benchmarks/run.py --engine python
	python3 benchmarks/run.py --engine rust
	uv run benchmarks/chart.py

logs: ## Follow edge, gateway, API and worker logs
	docker compose logs -f edge gateway api worker

screenshots: ## Retake the documentation screenshots from the running demo stack
	cd $(WEB) && node scripts/screenshots.mjs

health: ## Show service health and URLs
	@docker compose ps --format 'table {{.Service}}\t{{.Status}}'
	@./scripts/urls.sh
