//! Candidate filtering and ranking. Pure: the same inputs give the same explained decision.
//!
//! This is a transparent heuristic, not a learned model. For the balanced strategy every
//! component is scaled to 0..1 (higher is better) and combined as a weighted mean:
//!
//! ```text
//! cost         = cheapest_estimate / estimate
//! latency      = fastest / latency
//! errors       = 1 - error_rate
//! availability = share of recent health checks that passed
//! score        = sum(weight_i * component_i) / sum(weight_i)
//! ```
//!
//! With fewer than `MIN_SAMPLES` observations, latency is blended with the median of the other
//! candidates and the error rate with zero. A new provider therefore gets traffic, but one
//! lucky sample does not make it a favourite.

use std::{cmp::Ordering, collections::HashMap, sync::Arc};

use serde_json::{Value, json};

use crate::snapshot::{Model, Policy, Rule};

const MIN_SAMPLES: i64 = 5;
const FALLBACK_LATENCY_MS: f64 = 1000.0;

/// What routing needs to know about a request; never its content.
#[derive(Clone, Copy, Debug, Default)]
pub struct Traits {
    pub input_tokens: i64,
    pub max_tokens: i64,
    pub stream: bool,
    pub custom_temperature: bool,
    pub has_stop: bool,
    pub embedding: bool,
    pub tools: bool,
    pub forced_tool: bool,
    pub single_tool_call: bool,
    /// json_object or json_schema
    pub json_format: Option<&'static str>,
    /// Embeddings are limited per input, not by their total.
    pub largest_input: Option<i64>,
}

/// Live health of one candidate, read from Redis just before the decision.
#[derive(Clone, Debug)]
pub struct Signal {
    pub breaker: String,
    pub breaker_retry_in_ms: i64,
    /// healthy, down, or unknown (never checked, or stale)
    pub health: String,
    pub availability: Option<f64>,
    pub latency_ms: Option<f64>,
    pub error_rate: Option<f64>,
    pub samples: i64,
}

impl Default for Signal {
    fn default() -> Self {
        Self {
            breaker: "closed".into(),
            breaker_retry_in_ms: 0,
            health: "unknown".into(),
            availability: None,
            latency_ms: None,
            error_rate: None,
            samples: 0,
        }
    }
}

#[derive(Clone, Debug)]
pub struct Candidate {
    pub model: Arc<Model>,
    pub position: i32,
    pub weight: i32,
    pub signal: Signal,
    pub estimated_micro: i64,
    pub excluded: Option<&'static str>,
    pub detail: String,
    score: Option<f64>,
    parts: Vec<(&'static str, f64)>,
    rank: Option<usize>,
}

pub fn round(value: f64, digits: i32) -> f64 {
    let scale = 10f64.powi(digits);
    (value * scale).round() / scale
}

impl Candidate {
    pub fn provider(&self) -> &str {
        &self.model.provider.slug
    }

    fn as_json(&self) -> Value {
        let s = &self.signal;
        let parts: serde_json::Map<_, _> =
            self.parts.iter().map(|(k, v)| ((*k).to_owned(), json!(round(*v, 4)))).collect();
        json!({
            "provider": self.provider(),
            "model": self.model.upstream_id,
            "rank": self.rank,
            "excluded": self.excluded,
            "detail": self.detail,
            "estimated_micro": self.estimated_micro,
            "score": self.score.map(|v| round(v, 4)),
            "parts": parts,
            "breaker": s.breaker,
            "health": s.health,
            "latency_ms": s.latency_ms.map(|v| round(v, 1)),
            "error_rate": s.error_rate.map(|v| round(v, 4)),
            "availability": s.availability.map(|v| round(v, 4)),
            "samples": s.samples,
        })
    }
}

#[derive(Clone, Debug)]
pub struct Decision {
    pub policy: Policy,
    pub ranked: Vec<Candidate>,
    pub excluded: Vec<Candidate>,
    pub notes: Vec<&'static str>,
}

impl Decision {
    pub fn as_json(&self) -> Value {
        let all = self.ranked.iter().chain(&self.excluded);
        json!({
            "alias": self.policy.alias,
            "strategy": self.policy.strategy,
            "weights": (self.policy.strategy == "balanced").then_some(self.policy.weights),
            "candidates": all.map(Candidate::as_json).collect::<Vec<_>>(),
            "selected": self.ranked.first().map(|c| &c.model.reference),
            "notes": self.notes,
        })
    }
}

/// The first reason a candidate cannot serve this request, or None.
fn exclusion(
    model: &Model,
    policy: &Policy,
    traits: &Traits,
    signal: &Signal,
    team_local_only: bool,
) -> Option<(&'static str, String)> {
    let provider = &model.provider;
    let because = |code, detail: &str| Some((code, detail.to_owned()));
    if !provider.enabled {
        return because("provider_disabled", "Provider is disabled");
    }
    if !model.enabled {
        return because("model_disabled", "Model is disabled");
    }
    if !provider.configured() {
        return because("not_configured", "No credential is stored for this provider");
    }
    if (policy.local_only || team_local_only) && !provider.is_local {
        return because("local_only", "Policy allows local providers only");
    }
    if traits.embedding != (model.kind == "embedding") {
        let wanted = if traits.embedding { "embeddings" } else { "chat completions" };
        return Some(("wrong_kind", format!("Model does not serve {wanted}")));
    }
    if traits.embedding {
        // Vectors from different models cannot be compared, so falling back must not change
        // model. The first embedding model of the policy decides which one.
        let rules = policy.rules.iter().filter(|r| r.model.kind == "embedding");
        let anchor = rules.min_by_key(|r| r.position).map(|r| &r.model.upstream_id);
        if let Some(anchor) = anchor.filter(|a| **a != model.upstream_id) {
            let detail = format!("Vectors would not be comparable with {anchor}'s");
            return Some(("other_vector_space", detail));
        }
    }
    if model.price.is_none() {
        return because("no_pricing", "No price is configured, so its cost cannot be limited");
    }
    if traits.stream && !model.supports_streaming {
        return because("no_streaming", "Model does not support streaming");
    }
    if traits.custom_temperature && !model.supports_temperature {
        return because("unsupported_parameter", "Model does not accept a custom temperature");
    }
    if traits.has_stop && !model.supports_stop {
        return because("unsupported_parameter", "Model does not accept stop sequences");
    }
    if traits.tools && !model.supports_tools {
        return because("no_tools", "Model does not support tool calling");
    }
    if traits.forced_tool && !model.supports_tool_choice {
        return because("no_tool_choice", "Model cannot be made to call a tool");
    }
    if traits.single_tool_call && provider.kind == "ollama" {
        return because("unsupported_parameter", "Model does not accept parallel_tool_calls=false");
    }
    if traits.json_format == Some("json_object") && !model.supports_json_mode {
        return because("no_json_mode", "Model does not support JSON mode");
    }
    if traits.json_format == Some("json_schema") && !model.supports_json_schema {
        return because("no_json_schema", "Model does not support structured outputs");
    }
    if traits.max_tokens > i64::from(model.max_output_tokens) {
        let limit = model.max_output_tokens;
        return Some(("output_limit", format!("max_tokens exceeds the model limit of {limit}")));
    }
    let largest = traits.largest_input.unwrap_or(traits.input_tokens);
    if largest + traits.max_tokens > i64::from(model.context_window) {
        let window = model.context_window;
        return Some(("context_window", format!("Request may not fit in {window} tokens")));
    }
    if signal.breaker == "open" {
        let wait = signal.breaker_retry_in_ms as f64 / 1000.0;
        return Some(("circuit_open", format!("Circuit open; next probe in {wait:.1}s")));
    }
    if signal.health == "down" {
        return because("unhealthy", "Last health check failed");
    }
    None
}

/// Filters candidates. Call `rank` afterwards, once any round-robin pick is known.
pub fn evaluate(
    policy: Policy,
    traits: &Traits,
    signals: &HashMap<Arc<str>, Signal>,
    team_local_only: bool,
) -> Decision {
    let (mut ranked, mut excluded) = (vec![], vec![]);
    for Rule { model, position, weight } in &policy.rules {
        let signal = signals.get(model.reference.as_str()).cloned().unwrap_or_default();
        let reason = exclusion(model, &policy, traits, &signal, team_local_only);
        let mut candidate = Candidate {
            model: model.clone(),
            position: *position,
            weight: *weight,
            signal,
            estimated_micro: model
                .price
                .map_or(0, |p| p.cost(traits.input_tokens, traits.max_tokens)),
            excluded: None,
            detail: String::new(),
            score: None,
            parts: vec![],
            rank: None,
        };
        if let Some((code, detail)) = reason {
            candidate.excluded = Some(code);
            candidate.detail = detail;
            excluded.push(candidate);
        } else {
            ranked.push(candidate);
        }
    }
    let mut notes = vec![];
    if !ranked.is_empty() && ranked.iter().all(|c| c.signal.samples == 0) {
        notes.push("No recent measurements: latency and error scores use priors");
    }
    Decision { policy, ranked, excluded, notes }
}

/// (latency in ms, error rate) after cold-start smoothing.
fn smoothed(candidates: &[Candidate]) -> Vec<(f64, f64)> {
    let measured = |c: &Candidate| c.signal.latency_ms.filter(|l| *l != 0.0);
    let mut known: Vec<f64> =
        candidates.iter().filter(|c| c.signal.samples != 0).filter_map(measured).collect();
    known.sort_by(f64::total_cmp);
    let prior = match known.len() {
        0 => FALLBACK_LATENCY_MS,
        n if n % 2 == 1 => known[n / 2],
        n => (known[n / 2 - 1] + known[n / 2]) / 2.0,
    };
    let full = MIN_SAMPLES as f64;
    candidates
        .iter()
        .map(|c| {
            let n = c.signal.samples.min(MIN_SAMPLES) as f64;
            let latency = measured(c).unwrap_or(prior);
            let errors = c.signal.error_rate.unwrap_or(0.0);
            (((n * latency + (full - n) * prior) / full).max(1.0), n * errors / full)
        })
        .collect()
}

fn tiebreak(a: &Candidate, b: &Candidate) -> Ordering {
    (a.position, a.model.provider.priority, &a.model.reference).cmp(&(
        b.position,
        b.model.provider.priority,
        &b.model.reference,
    ))
}

/// Sorts candidates and records their scores. `first` is the round-robin pick.
pub fn rank(decision: &mut Decision, first: Option<&str>) {
    let policy = &decision.policy;
    let list = &mut decision.ranked;
    let smooth = smoothed(list);
    match policy.strategy.as_str() {
        "lowest_cost" => {
            list.iter_mut().for_each(|c| c.score = Some(c.estimated_micro as f64));
            list.sort_by(|a, b| a.estimated_micro.cmp(&b.estimated_micro).then(tiebreak(a, b)));
        }
        "lowest_latency" => {
            for (c, (latency, _)) in list.iter_mut().zip(&smooth) {
                c.score = Some(*latency);
            }
            list.sort_by(|a, b| {
                let (a_ms, b_ms) = (a.score.unwrap_or(0.0), b.score.unwrap_or(0.0));
                a_ms.total_cmp(&b_ms).then(tiebreak(a, b))
            });
        }
        "balanced" if !list.is_empty() => {
            let cheapest = list.iter().map(|c| c.estimated_micro).min().unwrap_or(0) as f64;
            let fastest = smooth.iter().map(|s| s.0).fold(f64::INFINITY, f64::min);
            let w = policy.weights;
            let sum = w.cost + w.latency + w.errors + w.availability;
            let total = if sum == 0.0 { 1.0 } else { sum };
            for (c, (latency, errors)) in list.iter_mut().zip(&smooth) {
                // +1 keeps the ratio defined for free local models.
                let cost = (cheapest + 1.0) / (c.estimated_micro as f64 + 1.0);
                let halved = if c.signal.breaker == "half_open" { 0.5 } else { 1.0 };
                let availability = c.signal.availability.unwrap_or(1.0) * halved;
                let (speed, reliability) = (fastest / latency, 1.0 - errors);
                c.score = Some(
                    (w.cost * cost
                        + w.latency * speed
                        + w.errors * reliability
                        + w.availability * availability)
                        / total,
                );
                c.parts = vec![
                    ("cost", cost),
                    ("latency", speed),
                    ("errors", reliability),
                    ("availability", availability),
                ];
            }
            list.sort_by(|a, b| {
                let (a_score, b_score) = (a.score.unwrap_or(0.0), b.score.unwrap_or(0.0));
                b_score.total_cmp(&a_score).then(tiebreak(a, b))
            });
        }
        "weighted_round_robin" => {
            list.iter_mut().for_each(|c| c.score = Some(f64::from(c.weight)));
            let picked = |c: &Candidate| Some(c.model.reference.as_str()) != first;
            list.sort_by(|a, b| {
                picked(a).cmp(&picked(b)).then(b.weight.cmp(&a.weight)).then(tiebreak(a, b))
            });
        }
        _ => list.sort_by(tiebreak), // priority and direct
    }
    for (i, c) in list.iter_mut().enumerate() {
        c.rank = Some(i + 1);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{money::Price, snapshot::Provider};
    use uuid::Uuid;

    fn rule(
        slug: &str,
        position: i32,
        price: i64,
        change: impl Fn(&mut Model, &mut Provider),
    ) -> Rule {
        let mut provider = Provider {
            id: Uuid::new_v4(),
            slug: slug.into(),
            kind: "mock".into(),
            base_url: None,
            credential_ciphertext: None,
            enabled: true,
            is_local: false,
            priority: 100,
            timeout_ms: 1000,
            max_concurrency: 10,
            breaker_threshold: 5,
            breaker_open_ms: 1000,
            breaker_probes: 1,
        };
        let mut model = Model {
            id: Uuid::new_v4(),
            provider: Arc::new(provider.clone()),
            upstream_id: "m".into(),
            reference: format!("{slug}/m"),
            context_window: 10_000,
            max_output_tokens: 1_000,
            supports_streaming: true,
            supports_temperature: true,
            supports_stop: true,
            kind: "chat".into(),
            supports_tools: true,
            supports_tool_choice: true,
            supports_json_mode: true,
            supports_json_schema: true,
            enabled: true,
            price: Some(Price {
                version: 1,
                input_micro: price,
                output_micro: price,
                long_context_threshold: None,
                long_input_micro: None,
                long_output_micro: None,
            }),
        };
        change(&mut model, &mut provider);
        model.provider = Arc::new(provider);
        Rule { model: Arc::new(model), position, weight: 1 + position }
    }

    const PLAIN: Traits = Traits {
        input_tokens: 100,
        max_tokens: 100,
        stream: false,
        custom_temperature: false,
        has_stop: false,
        embedding: false,
        tools: false,
        forced_tool: false,
        single_tool_call: false,
        json_format: None,
        largest_input: None,
    };

    fn decide(
        strategy: &str,
        rules: Vec<Rule>,
        traits: Traits,
        signals: &[(&str, Signal)],
        first: Option<&str>,
    ) -> Decision {
        let signals =
            signals.iter().map(|(k, v)| (Arc::from(format!("{k}/m")), v.clone())).collect();
        let policy =
            Policy { alias: "a".into(), strategy: strategy.into(), rules, ..Policy::default() };
        let mut d = evaluate(policy, &traits, &signals, false);
        rank(&mut d, first);
        d
    }

    fn order(d: &Decision) -> Vec<&str> {
        d.ranked.iter().map(Candidate::provider).collect()
    }

    #[test]
    fn strategies_order_candidates() {
        let rules = || {
            vec![
                rule("a", 0, 9_000_000, |_, _| ()),
                rule("b", 1, 1_000_000, |_, _| ()),
                rule("c", 2, 5_000_000, |_, _| ()),
            ]
        };
        let signal = |ms| Signal { latency_ms: Some(ms), samples: 50, ..Signal::default() };
        let live = [("a", signal(300.0)), ("b", signal(200.0)), ("c", signal(100.0))];
        assert_eq!(order(&decide("priority", rules(), PLAIN, &live, None)), ["a", "b", "c"]);
        assert_eq!(order(&decide("lowest_cost", rules(), PLAIN, &live, None)), ["b", "c", "a"]);
        assert_eq!(order(&decide("lowest_latency", rules(), PLAIN, &live, None)), ["c", "b", "a"]);
        assert_eq!(order(&decide("balanced", rules(), PLAIN, &live, None)), ["b", "c", "a"]);
        let picked = decide("weighted_round_robin", rules(), PLAIN, &live, Some("a/m"));
        assert_eq!(order(&picked), ["a", "c", "b"]);
    }

    #[test]
    fn every_filter_names_its_reason() {
        let open =
            Signal { breaker: "open".into(), breaker_retry_in_ms: 1500, ..Signal::default() };
        let down = Signal { health: "down".into(), ..Signal::default() };
        let strict = Traits { stream: true, custom_temperature: true, has_stop: true, ..PLAIN };
        type Change = fn(&mut Model, &mut Provider);
        let cases: Vec<(Change, Traits, Signal, &str)> = vec![
            (|_, p| p.enabled = false, PLAIN, Signal::default(), "provider_disabled"),
            (|m, _| m.enabled = false, PLAIN, Signal::default(), "model_disabled"),
            (|_, p| p.kind = "openai".into(), PLAIN, Signal::default(), "not_configured"),
            (|m, _| m.price = None, PLAIN, Signal::default(), "no_pricing"),
            (|m, _| m.supports_streaming = false, strict, Signal::default(), "no_streaming"),
            (
                |m, _| m.supports_temperature = false,
                strict,
                Signal::default(),
                "unsupported_parameter",
            ),
            (|m, _| m.supports_stop = false, strict, Signal::default(), "unsupported_parameter"),
            (|m, _| m.max_output_tokens = 99, PLAIN, Signal::default(), "output_limit"),
            (|m, _| m.context_window = 199, PLAIN, Signal::default(), "context_window"),
            (|_, _| (), PLAIN, open, "circuit_open"),
            (|_, _| (), PLAIN, down, "unhealthy"),
        ];
        for (change, traits, signal, reason) in cases {
            let d =
                decide("priority", vec![rule("a", 0, 1, change)], traits, &[("a", signal)], None);
            assert_eq!(d.excluded.first().and_then(|c| c.excluded), Some(reason));
        }
    }

    #[test]
    fn one_lucky_sample_does_not_win() {
        let rules = vec![rule("known", 0, 1, |_, _| ()), rule("new", 1, 1, |_, _| ())];
        let known = Signal { latency_ms: Some(100.0), samples: 100, ..Signal::default() };
        let lucky = Signal { latency_ms: Some(1.0), samples: 1, ..Signal::default() };
        let d = decide("lowest_latency", rules, PLAIN, &[("known", known), ("new", lucky)], None);
        // (1 * 1 + 4 * 50.5) / 5 = 40.6, not 1.
        assert_eq!(round(d.ranked[0].score.unwrap(), 1), 40.6);
    }
}
