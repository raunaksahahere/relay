//! Prometheus metrics, with the names and buckets the dashboards already use.
//! Labels are bounded: never request, user or key identifiers.

use std::sync::LazyLock;

use prometheus::{
    CounterVec, Encoder, GaugeVec, Histogram, HistogramVec, IntCounter, IntCounterVec, IntGauge,
    TextEncoder, register_counter_vec, register_gauge_vec, register_histogram,
    register_histogram_vec, register_int_counter, register_int_counter_vec, register_int_gauge,
};

const LATENCY: [f64; 13] =
    [0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0];
const FAST: [f64; 10] = [0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.25, 0.5, 1.0];

pub struct Metrics {
    pub requests: IntCounterVec,
    pub duration: HistogramVec,
    pub overhead: Histogram,
    pub provider_requests: IntCounterVec,
    pub provider_errors: IntCounterVec,
    pub provider_latency: HistogramVec,
    pub ttft: HistogramVec,
    pub fallbacks: IntCounterVec,
    pub retries: IntCounterVec,
    pub breaker_state: GaugeVec,
    pub breaker_transitions: IntCounterVec,
    pub tokens: IntCounterVec,
    pub cost: CounterVec,
    pub rate_limited: IntCounterVec,
    pub cache_hits: IntCounter,
    pub cache_misses: IntCounter,
    pub active: IntGauge,
    pub budget_rejections: IntCounterVec,
    pub overloaded: IntCounter,
}

fn build() -> prometheus::Result<Metrics> {
    let (latency, fast) = (LATENCY.to_vec(), FAST.to_vec());
    Ok(Metrics {
        requests: register_int_counter_vec!(
            "relay_requests_total",
            "Gateway requests",
            &["status", "source", "stream"]
        )?,
        duration: register_histogram_vec!(
            "relay_request_duration_seconds",
            "End-to-end request time",
            &["status"],
            latency.clone()
        )?,
        overhead: register_histogram!(
            "relay_gateway_overhead_seconds",
            "Request time not spent waiting on providers",
            fast
        )?,
        provider_requests: register_int_counter_vec!(
            "relay_provider_requests_total",
            "Provider attempts",
            &["provider", "model", "status"]
        )?,
        provider_errors: register_int_counter_vec!(
            "relay_provider_errors_total",
            "Failed provider attempts",
            &["provider", "error_class"]
        )?,
        provider_latency: register_histogram_vec!(
            "relay_provider_latency_seconds",
            "Provider attempt time",
            &["provider"],
            latency.clone()
        )?,
        ttft: register_histogram_vec!(
            "relay_time_to_first_token_seconds",
            "Streaming time to first token",
            &["provider"],
            latency
        )?,
        fallbacks: register_int_counter_vec!(
            "relay_fallbacks_total",
            "Fallbacks between providers",
            &["from_provider", "to_provider"]
        )?,
        retries: register_int_counter_vec!(
            "relay_retries_total",
            "Same-provider retries",
            &["provider", "error_class"]
        )?,
        breaker_state: register_gauge_vec!(
            "relay_circuit_breaker_state",
            "0 closed, 1 half-open, 2 open",
            &["team", "provider"]
        )?,
        breaker_transitions: register_int_counter_vec!(
            "relay_circuit_breaker_transitions_total",
            "Breaker transitions",
            &["provider", "to_state"]
        )?,
        tokens: register_int_counter_vec!(
            "relay_tokens_total",
            "Tokens",
            &["provider", "model", "direction"]
        )?,
        cost: register_counter_vec!(
            "relay_cost_usd_total",
            "Cost in USD (monitoring only; the ledger is authoritative)",
            &["provider", "model", "cost_status"]
        )?,
        rate_limited: register_int_counter_vec!(
            "relay_rate_limited_requests_total",
            "Rate-limited requests",
            &["scope"]
        )?,
        cache_hits: register_int_counter!("relay_cache_hits_total", "Cache hits")?,
        cache_misses: register_int_counter!("relay_cache_misses_total", "Cache misses")?,
        active: register_int_gauge!("relay_active_requests", "In-flight requests")?,
        budget_rejections: register_int_counter_vec!(
            "relay_budget_rejections_total",
            "Budget rejections",
            &["period"]
        )?,
        overloaded: register_int_counter!(
            "relay_overload_rejections_total",
            "Requests refused because too many were in flight"
        )?,
    })
}

pub static METRICS: LazyLock<Metrics> =
    LazyLock::new(|| build().expect("metric names are valid and registered once"));

pub fn render() -> Vec<u8> {
    LazyLock::force(&METRICS);
    let mut out = Vec::new();
    if let Err(e) = TextEncoder::new().encode(&prometheus::gather(), &mut out) {
        tracing::error!(error = %e, "metrics could not be encoded");
    }
    out
}
