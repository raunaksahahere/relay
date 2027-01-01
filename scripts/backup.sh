#!/usr/bin/env bash
# Dumps the database of the running stack. The dump holds encrypted provider credentials and
# request history: keep it private, and keep RELAY_ENCRYPTION_KEYS (in .env) separately, because
# the credentials cannot be read without it.
set -euo pipefail
cd "$(dirname "$0")/.."
umask 077
mkdir -p backups
file="backups/relay-$(date -u +%Y%m%dT%H%M%SZ).dump"
trap 'rm -f "$file.partial"' EXIT # a failed dump leaves nothing behind
docker compose exec -T postgres pg_dump -U relay -d relay -Fc >"$file.partial"
mv "$file.partial" "$file"
echo "Wrote $file ($(du -h "$file" | cut -f1))"
