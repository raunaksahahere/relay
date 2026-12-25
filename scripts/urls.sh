#!/usr/bin/env bash
# Prints where things are, using the ports in .env.
set -euo pipefail
cd "$(dirname "$0")/.."
port() { local v; v=$(grep -E "^$1=" .env | cut -d= -f2); echo "${v:-$2}"; }
cat <<EOF

  Dashboard   http://localhost:$(port WEB_PORT 3000)
  API docs    http://localhost:$(port API_PORT 8000)/docs
  Grafana     http://localhost:$(port GRAFANA_PORT 3001)
  Prometheus  http://localhost:$(port PROMETHEUS_PORT 9090)
  Jaeger      http://localhost:$(port JAEGER_PORT 16686)

EOF
