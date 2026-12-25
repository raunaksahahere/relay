"""Prometheus metrics. Labels are bounded: never request, user or key identifiers."""

import os

from prometheus_client import (
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
    multiprocess,
)
from prometheus_client.registry import REGISTRY

_LATENCY = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60)
_FAST = (0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.25, 0.5, 1)

REQUESTS = Counter("relay_requests_total", "Gateway requests", ["status", "source", "stream"])
DURATION = Histogram(
    "relay_request_duration_seconds", "End-to-end request time", ["status"], buckets=_LATENCY
)
OVERHEAD = Histogram(
    "relay_gateway_overhead_seconds", "Request time not spent waiting on providers", buckets=_FAST
)
PROVIDER_REQUESTS = Counter(
    "relay_provider_requests_total", "Provider attempts", ["provider", "model", "status"]
)
PROVIDER_ERRORS = Counter(
    "relay_provider_errors_total", "Failed provider attempts", ["provider", "error_class"]
)
PROVIDER_LATENCY = Histogram(
    "relay_provider_latency_seconds", "Provider attempt time", ["provider"], buckets=_LATENCY
)
TTFT = Histogram(
    "relay_time_to_first_token_seconds", "Streaming time to first token", ["provider"],
    buckets=_LATENCY,
)  # fmt: skip
FALLBACKS = Counter(
    "relay_fallbacks_total", "Fallbacks between providers", ["from_provider", "to_provider"]
)
RETRIES = Counter("relay_retries_total", "Same-provider retries", ["provider", "error_class"])
BREAKER_STATE = Gauge(
    "relay_circuit_breaker_state", "0 closed, 1 half-open, 2 open", ["team", "provider"],
    multiprocess_mode="mostrecent",
)  # fmt: skip
BREAKER_TRANSITIONS = Counter(
    "relay_circuit_breaker_transitions_total", "Breaker transitions", ["provider", "to_state"]
)
TOKENS = Counter("relay_tokens_total", "Tokens", ["provider", "model", "direction"])
COST = Counter(
    "relay_cost_usd_total", "Cost in USD (monitoring only; the ledger is authoritative)",
    ["provider", "model", "cost_status"],
)  # fmt: skip
RATE_LIMITED = Counter("relay_rate_limited_requests_total", "Rate-limited requests", ["scope"])
CACHE_HITS = Counter("relay_cache_hits_total", "Cache hits")
CACHE_MISSES = Counter("relay_cache_misses_total", "Cache misses")
ACTIVE = Gauge("relay_active_requests", "In-flight requests", multiprocess_mode="livesum")
BUDGET_REJECTIONS = Counter("relay_budget_rejections_total", "Budget rejections", ["period"])
PROVIDER_UP = Gauge(
    "relay_provider_up", "Last health check: 1 healthy, 0.5 degraded, 0 down",
    ["team", "provider"], multiprocess_mode="mostrecent",
)  # fmt: skip


def render() -> bytes:
    if os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)  # type: ignore[no-untyped-call]
        return generate_latest(registry)
    return generate_latest(REGISTRY)
