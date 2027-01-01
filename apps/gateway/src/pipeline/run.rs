//! State carried by one gateway request from arrival to settlement.

use std::{collections::BTreeMap, sync::Arc, time::Instant};

use chrono::{DateTime, Utc};
use opentelemetry::Context;
use serde_json::{Value, json};
use uuid::Uuid;

use crate::{
    events::Events,
    images::Facts,
    labels::Labels,
    metrics::METRICS,
    providers::{ProviderError, StreamEvent, ToolCall, ToolDelta, Usage, Wire},
    routing::{Decision, round},
    schema::{ChatRequest, EmbeddingRequest},
    snapshot::{Model, TeamConfig},
    state::{Bucket, LimitResult, Permit},
    telemetry::{self, SpanGuard},
};

use super::similar::Semantic;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Source {
    Api,
    Playground,
    Lab,
}

impl Source {
    pub fn name(self) -> &'static str {
        match self {
            Self::Api => "api",
            Self::Playground => "playground",
            Self::Lab => "lab",
        }
    }
}

/// Who is calling: an API key, or a person the dashboard API vouches for.
#[derive(Clone, Debug)]
pub struct Principal {
    pub source: Source,
    pub api_key_id: Option<Uuid>,
    /// The keys whose budgets and limits apply: this one, and the one it stands in for.
    pub quota_keys: Vec<Uuid>,
    /// The project the key was made for, which is more than one that a request names.
    pub project: Option<String>,
    pub user_id: Option<Uuid>,
    pub allowed_models: Vec<String>,
    pub labels: Labels,
}

pub struct Attempt {
    pub no: i32,
    /// Index in the decision's ranking; retries share it.
    pub candidate: usize,
    pub model: Arc<Model>,
    pub wire: Wire,
    /// Input to charge when the provider does not report it: text and images.
    pub input_estimate: i64,
    pub permit: Permit,
    /// None when Redis was unavailable and quotas fail open.
    pub slot: Option<String>,
    /// The deployment's own quota, and the tokens taken from it.
    pub quota: Vec<Bucket>,
    pub quota_tokens: i64,
    pub span: Option<SpanGuard>,
    pub started_at: DateTime<Utc>,
    pub started_ms: f64,
    pub reserved_micro: i64,
    pub is_fallback: bool,
    pub backoff_ms: f64,
    pub latency_ms: f64,
    pub ttft_ms: Option<f64>,
    pub status: &'static str,
    pub error: Option<ProviderError>,
    pub usage: Option<Usage>,
    pub text: String,
    /// Bytes that were generated but are in neither of the other fields: thinking.
    pub hidden: usize,
    /// Streamed tool calls by index.
    pub calls: BTreeMap<usize, ToolCall>,
    /// Who ran the model, when the provider is itself a router.
    pub upstream: Option<String>,
    pub cost_micro: i64,
    pub cost_status: &'static str,
    pub closed: bool,
}

impl Attempt {
    pub fn add(&mut self, delta: &ToolDelta) {
        let call = self.calls.entry(delta.index).or_insert_with(|| ToolCall {
            id: String::new(),
            name: String::new(),
            arguments: String::new(),
            signature: None,
            reasoning: vec![],
        });
        if let Some(id) = &delta.id {
            call.id.clone_from(id);
        }
        if let Some(name) = &delta.name {
            call.name.clone_from(name);
        }
        if let Some(signature) = &delta.signature {
            call.signature = Some(signature.clone());
        }
        call.reasoning.extend(delta.reasoning.iter().cloned());
        call.arguments.push_str(&delta.arguments);
    }

    pub fn tool_calls(&self) -> Vec<ToolCall> {
        self.calls.values().cloned().collect()
    }

    /// Everything generated that reached us: what an estimate has to count.
    pub fn received(&self) -> String {
        generated(&self.text, &self.tool_calls())
    }
}

pub fn generated(text: &str, calls: &[ToolCall]) -> String {
    let mut out = text.to_owned();
    for call in calls {
        out.push_str(&call.name);
        out.push_str(&call.arguments);
    }
    out
}

/// What a request asks for.
#[allow(clippy::large_enum_variant)] // built once per request and split at once
pub enum Input {
    Chat(ChatRequest),
    Embeddings(EmbeddingRequest),
}

/// Counts an in-flight request for as long as it exists, even if its task panics.
struct Active;

impl Active {
    fn start() -> Self {
        METRICS.active.inc();
        Self
    }
}

impl Drop for Active {
    fn drop(&mut self) {
        METRICS.active.dec();
    }
}

pub struct Run {
    pub id: Uuid,
    pub principal: Principal,
    /// For an embeddings request this carries only the model and strategy.
    pub body: ChatRequest,
    pub embeddings: Option<EmbeddingRequest>,
    pub config: Arc<TeamConfig>,
    pub span: Context,
    pub trace_id: Option<String>,
    pub t0: Instant,
    pub created_at: DateTime<Utc>,
    /// Text only. What images add depends on the model.
    pub input_estimate: i64,
    /// The most that the images may cost on any model this request may reach.
    pub image_estimate: i64,
    pub images: Vec<Facts>,
    pub max_tokens: i64,
    pub timeline: Vec<Value>,
    pub attempts: Vec<Attempt>,
    /// The call that embedded the question for the semantic cache.
    pub lookup: Option<Attempt>,
    pub semantic: Option<Semantic>,
    pub decision: Option<Decision>,
    pub buckets: Vec<Bucket>,
    pub limit: Option<LimitResult>,
    pub cache_digest: Option<String>,
    pub cache_status: &'static str,
    pub saved_micro: i64,
    pub status: &'static str,
    pub http_status: Option<u16>,
    pub error_code: Option<&'static str>,
    pub error_message: Option<String>,
    pub finish_reason: Option<String>,
    pub text: String,
    pub tool_calls: Vec<ToolCall>,
    /// The answer step by step, for endpoints whose answers are made of items.
    pub steps: Vec<StreamEvent>,
    /// What the team's guardrails found, without what it was.
    pub guardrails: Vec<Value>,
    /// Text of this request must not be stored, even where the team keeps content.
    pub withheld: bool,
    /// The provider's own Messages answer, which is passed on as it is.
    pub raw: Option<Value>,
    pub vectors: Vec<Vec<f64>>,
    pub provider: Option<String>,
    pub model: Option<String>,
    pub simulated: bool,
    pub ttft_ms: Option<f64>,
    pub latency_ms: Option<f64>,
    pub provider_wait_ms: f64,
    pub persisted: bool,
    /// The decision differs from the one in the request's record.
    pub decision_changed: bool,
    pub finished: bool,
    feed: Option<Events>,
    _active: Active,
}

impl Run {
    pub fn new(
        principal: Principal,
        config: Arc<TeamConfig>,
        input: Input,
        span: Context,
        t0: Instant,
        events: &Events,
    ) -> Self {
        let (body, embeddings) = match input {
            Input::Chat(body) => (body, None),
            Input::Embeddings(found) => {
                let body = ChatRequest {
                    model: found.model.clone(),
                    strategy: found.strategy,
                    ..ChatRequest::default()
                };
                (body, Some(found))
            }
        };
        let images = body.images().map(|i| i.facts).collect();
        Self {
            id: Uuid::new_v4(),
            trace_id: telemetry::trace_id(&span),
            feed: config.is_lab.then(|| events.clone()),
            principal,
            body,
            embeddings,
            config,
            span,
            t0,
            created_at: Utc::now(),
            input_estimate: 0,
            image_estimate: 0,
            images,
            max_tokens: 0,
            timeline: Vec::with_capacity(12),
            attempts: vec![],
            lookup: None,
            semantic: None,
            decision: None,
            buckets: vec![],
            limit: None,
            cache_digest: None,
            cache_status: "off",
            saved_micro: 0,
            status: "in_progress",
            http_status: None,
            error_code: None,
            error_message: None,
            finish_reason: None,
            text: String::new(),
            tool_calls: vec![],
            steps: vec![],
            guardrails: vec![],
            withheld: false,
            raw: None,
            vectors: vec![],
            provider: None,
            model: None,
            simulated: false,
            ttft_ms: None,
            latency_ms: None,
            provider_wait_ms: 0.0,
            persisted: false,
            decision_changed: false,
            finished: false,
            _active: Active::start(),
        }
    }

    pub fn now_ms(&self) -> f64 {
        self.t0.elapsed().as_secs_f64() * 1000.0
    }

    /// Adds a measured step to the request timeline and, for the lab, publishes it. Null
    /// values in `data` are left out.
    pub fn event(&mut self, stage: &str, message: impl Into<String>, status: &str, data: Value) {
        let mut entry = json!({
            "t": round(self.now_ms(), 2), "stage": stage, "status": status,
            "message": message.into(),
        });
        if let Value::Object(data) = data {
            for (key, value) in data {
                if !value.is_null() {
                    entry[key] = value;
                }
            }
        }
        if let Some(feed) = &self.feed {
            let mut step = json!({"type": "step", "request_id": self.id});
            for (key, value) in entry.as_object().into_iter().flatten() {
                step[key] = value.clone();
            }
            feed.publish(self.config.team_id, &step);
        }
        self.timeline.push(entry);
    }

    /// Everything that was sent to a provider.
    pub fn calls(&self) -> impl Iterator<Item = &Attempt> {
        self.lookup.iter().chain(&self.attempts)
    }

    pub fn cost_micro(&self) -> i64 {
        self.calls().map(|a| a.cost_micro).sum()
    }

    /// The least certain status among the attempts that were charged.
    pub fn cost_status(&self) -> &'static str {
        let seen = |status| self.calls().any(|a| a.cost_status == status);
        ["unknown", "estimated", "metered"].into_iter().find(|s| seen(*s)).unwrap_or("none")
    }

    pub fn tokens(&self) -> Usage {
        let charged = self.attempts.iter().filter(|a| a.cost_status != "none");
        charged.filter_map(|a| a.usage).fold(Usage::default(), |sum, u| Usage {
            input_tokens: sum.input_tokens + u.input_tokens,
            output_tokens: sum.output_tokens + u.output_tokens,
            cached_tokens: sum.cached_tokens + u.cached_tokens,
            cache_write_tokens: sum.cache_write_tokens + u.cache_write_tokens,
            cache_write_long_tokens: sum.cache_write_long_tokens + u.cache_write_long_tokens,
            reasoning_tokens: sum.reasoning_tokens + u.reasoning_tokens,
            reported_micro: None,
        })
    }

    /// Provider switches made after a failed attempt.
    pub fn fallback_count(&self) -> usize {
        self.attempts.windows(2).filter(|w| w[0].candidate != w[1].candidate).count()
    }

    pub fn is_simulated(&self) -> bool {
        self.simulated || self.config.is_lab
    }
}
