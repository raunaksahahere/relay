//! Prometheus metrics, with the names and buckets the dashboards already use.
//! Labels are bounded: never request, user or key identifiers.

use std::{
    collections::HashSet,
    sync::{LazyLock, Mutex, PoisonError},
};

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
    pub semantic: IntCounterVec,
    pub semantic_stored: IntCounterVec,
    pub semantic_lookup: Histogram,
    pub semantic_candidates: Histogram,
    pub active: IntGauge,
    pub budget_rejections: IntCounterVec,
    pub overloaded: IntCounter,
    pub api_requests: IntCounterVec,
    pub image_requests: IntCounterVec,
    pub images: IntCounterVec,
    pub reasoning_tokens: IntCounterVec,
    pub guardrails: IntCounterVec,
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
        semantic: register_int_counter_vec!(
            "relay_semantic_cache_total",
            "Requests that asked for the semantic cache, by what became of it",
            &["result", "reason"]
        )?,
        semantic_stored: register_int_counter_vec!(
            "relay_semantic_cache_stored_total",
            "Answers offered to the semantic cache, by whether there was room",
            &["result"]
        )?,
        semantic_lookup: register_histogram!(
            "relay_semantic_cache_embedding_seconds",
            "Time to embed a question for the semantic cache",
            vec![0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5]
        )?,
        semantic_candidates: register_histogram!(
            "relay_semantic_cache_candidates",
            "Stored answers that one lookup compared with",
            vec![0.0, 1.0, 4.0, 16.0, 64.0, 128.0]
        )?,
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
        api_requests: register_int_counter_vec!(
            "relay_api_requests_total",
            "Requests by the API called and the provider API that answered",
            &["endpoint", "upstream_api", "status"]
        )?,
        image_requests: register_int_counter_vec!(
            "relay_image_requests_total",
            "Requests that carried images",
            &["endpoint", "status"]
        )?,
        images: register_int_counter_vec!(
            "relay_images_sent_total",
            "Images sent to providers, once per attempt",
            &["provider"]
        )?,
        reasoning_tokens: register_int_counter_vec!(
            "relay_reasoning_tokens_total",
            "Reasoning tokens. Already part of the output tokens in relay_tokens_total",
            &["provider", "model"]
        )?,
        guardrails: register_int_counter_vec!(
            "relay_guardrail_findings_total",
            "Times a guardrail found something, once per rule and request",
            &["kind", "outcome"]
        )?,
    })
}

pub static METRICS: LazyLock<Metrics> =
    LazyLock::new(|| build().expect("metric names are valid and registered once"));

/// Teams name their own deployments and models, so a process keeps only this many apart.
const MAX_NAMES: usize = 500;

/// The label for a deployment, and for one of its models: "other" once there are too many.
#[derive(Default)]
struct Names(HashSet<String>);

impl Names {
    fn keep(&mut self, name: String) -> bool {
        self.0.contains(&name) || (self.0.len() < MAX_NAMES && self.0.insert(name))
    }
}

static PROVIDERS: LazyLock<Mutex<Names>> = LazyLock::new(Mutex::default);
static MODELS: LazyLock<Mutex<Names>> = LazyLock::new(Mutex::default);

pub fn provider_label(slug: &str) -> &str {
    let mut names = PROVIDERS.lock().unwrap_or_else(PoisonError::into_inner);
    if names.keep(slug.to_owned()) { slug } else { "other" }
}

pub fn model_label<'a>(slug: &str, model: &'a str) -> &'a str {
    let mut names = MODELS.lock().unwrap_or_else(PoisonError::into_inner);
    if names.keep(format!("{slug}/{model}")) { model } else { "other" }
}

pub fn render() -> Vec<u8> {
    LazyLock::force(&METRICS);
    let mut out = Vec::new();
    if let Err(e) = TextEncoder::new().encode(&prometheus::gather(), &mut out) {
        tracing::error!(error = %e, "metrics could not be encoded");
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn labels_stay_bounded() {
        let mut names = Names::default();
        assert!((0..MAX_NAMES).all(|i| names.keep(i.to_string())));
        assert!(!names.keep("one-more".to_owned()));
        assert!(names.keep("7".to_owned()), "a known name keeps its label");
    }
}
