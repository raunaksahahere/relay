#!/usr/bin/env bash
# Runs API, gateway, worker and web on the host. Only PostgreSQL and Redis run in Docker.
# There is no edge proxy here: with the Rust engine, /v1 is on GATEWAY_PORT, not API_PORT.
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; source .env; set +a
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --wait postgres redis
export RELAY_DATABASE_URL="postgresql+asyncpg://relay:${POSTGRES_PASSWORD}@127.0.0.1:5433/relay"
export RELAY_REDIS_URL="redis://127.0.0.1:6380/0"
export RELAY_OLLAMA_BASE_URL="http://localhost:11434"
gateway_port="${GATEWAY_PORT:-8080}"
if [[ "${RELAY_GATEWAY_ENGINE:-rust}" == "rust" ]] && ! command -v cargo > /dev/null; then
  echo "No Rust toolchain found: using the Python engine. 'make up' needs no toolchain." >&2
  export RELAY_GATEWAY_ENGINE=python
fi
if [[ "${RELAY_GATEWAY_ENGINE:-rust}" == "rust" ]]; then
  export RELAY_GATEWAY_INTERNAL_URL="http://127.0.0.1:8081"
  export RELAY_PUBLIC_API_URL="http://localhost:${gateway_port}"
fi
export API_INTERNAL_URL="http://127.0.0.1:${API_PORT:-8000}"
trap 'kill 0' EXIT
cd apps/api
uv run alembic upgrade head
uv run python -m app.gateway_role
if [[ "${RELAY_GATEWAY_ENGINE:-rust}" == "rust" ]]; then
  (cd ../gateway && cargo build --locked)
  RELAY_DATABASE_URL="postgresql://relay_gateway:${RELAY_GATEWAY_DB_PASSWORD}@127.0.0.1:5433/relay" \
    RELAY_GATEWAY_LISTEN="127.0.0.1:${gateway_port}" RELAY_GATEWAY_INTERNAL_LISTEN="127.0.0.1:8081" \
    ../gateway/target/debug/relay-gateway &
fi
[[ "${RELAY_DEMO_MODE:-}" == "true" ]] && uv run python -m app.services.demo
uv run uvicorn app.main:create_app --factory --reload --port "${API_PORT:-8000}" --timeout-graceful-shutdown 2 &
uv run python -m app.workers.main &
cd ../web && npm run dev -- --port "${WEB_PORT:-3000}" &
wait
