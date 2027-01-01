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
# Refuse a file that is not a dump before anything is stopped.
docker compose exec -T postgres pg_restore --list >/dev/null <"$file"
# Nothing may write from here on: what arrived during the load would be lost with the old database.
docker compose stop edge gateway api worker
# The dump is loaded beside the live database, which is only replaced once all of it is in.
# Needs room for both.
sql() { docker compose exec -T postgres psql -U relay -d postgres -v ON_ERROR_STOP=1 -q "$@"; }
sql -c 'DROP DATABASE IF EXISTS relay_restore WITH (FORCE)' -c 'CREATE DATABASE relay_restore OWNER relay'
if ! docker compose exec -T postgres pg_restore -U relay -d relay_restore --no-owner --exit-on-error <"$file"; then
  sql -c 'DROP DATABASE relay_restore WITH (FORCE)'
  docker compose start edge gateway api worker
  echo "The database is unchanged: $file could not be restored." >&2
  exit 1
fi
sql -c 'DROP DATABASE relay WITH (FORCE)' -c 'ALTER DATABASE relay_restore RENAME TO relay'
# Counters in Redis (limits, circuits, budgets in flight) describe the old data.
docker compose exec -T redis redis-cli FLUSHDB >/dev/null
# Runs the migrations and recreates the gateway's restricted role, then starts everything.
docker compose up -d --wait
echo "Restored $file"
