#!/usr/bin/env bash
# Runs API, worker and web on the host. Only PostgreSQL and Redis run in Docker.
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; source .env; set +a
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --wait postgres redis
export RELAY_DATABASE_URL="postgresql+asyncpg://relay:${POSTGRES_PASSWORD}@127.0.0.1:5433/relay"
export RELAY_REDIS_URL="redis://127.0.0.1:6380/0"
export RELAY_OLLAMA_BASE_URL="http://localhost:11434"
export API_INTERNAL_URL="http://127.0.0.1:${API_PORT:-8000}"
trap 'kill 0' EXIT
cd apps/api
uv run alembic upgrade head
[[ "${RELAY_DEMO_MODE}" == "true" ]] && uv run python -m app.services.demo
uv run uvicorn app.main:create_app --factory --reload --port "${API_PORT:-8000}" --timeout-graceful-shutdown 2 &
uv run python -m app.workers.main &
cd ../web && npm run dev -- --port "${WEB_PORT:-3000}" &
wait
