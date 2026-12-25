#!/usr/bin/env bash
# Replaces the database of the running stack with a dump made by backup.sh.
set -euo pipefail
cd "$(dirname "$0")/.."
file=${1:-}
if [[ ! -f $file || ${2:-} != yes ]]; then
  echo "Usage: make restore FILE=backups/<name>.dump CONFIRM=yes" >&2
  echo "This deletes what the database holds now. Back it up first." >&2
  exit 1
fi
# Refuse a file that is not a dump before anything is stopped or dropped.
docker compose exec -T postgres pg_restore --list >/dev/null <"$file"
docker compose stop edge gateway api worker
docker compose exec -T postgres psql -U relay -d postgres -v ON_ERROR_STOP=1 -q \
  -c 'DROP DATABASE relay WITH (FORCE)' -c 'CREATE DATABASE relay OWNER relay'
docker compose exec -T postgres pg_restore -U relay -d relay --no-owner --exit-on-error <"$file"
# Counters in Redis (limits, circuits, budgets in flight) describe the old data.
docker compose exec -T redis redis-cli FLUSHDB >/dev/null
# Runs the migrations and recreates the gateway's restricted role, then starts everything.
docker compose up -d --wait
echo "Restored $file"
