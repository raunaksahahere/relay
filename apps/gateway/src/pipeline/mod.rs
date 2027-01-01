//! The gateway pipeline.
//!
//! ```text
//! validate -> rate limit -> cache -> [similar] -> route -> [circuit -> slot -> reserve -> attempt]* -> settle
//! ```
//!
//! Order matters. The rate limit comes first because it is the cheapest check and protects
//! everything behind it. The cache comes before routing and budgets because a hit costs
//! nothing. Budget is reserved per attempt, immediately before the billable call.
//!
//! Each request runs in a task of its own. A client that goes away cancels the wait for a
//! provider, never the accounting that follows.

mod attempts;
mod finish;
mod messages;
mod responses;
mod run;
mod shapes;
mod similar;
mod stream;

use std::{
    pin::Pin,
    sync::Arc,
    task::{Poll, ready},
    time::Instant,
};

use bytes::Bytes;
use futures_util::Stream;
use opentelemetry::KeyValue;
use opentelemetry::trace::TraceContextExt;
use serde_json::{Value, json};
use tokio::sync::{OwnedSemaphorePermit, mpsc, oneshot};
use tokio_util::sync::{CancellationToken, DropGuard};

pub use run::{Input, Principal, Run, Source};

use crate::{
    app::App,
    error::RelayError,
    guardrails::{self, Verdict},
    metrics::METRICS,
    money,
    providers::{StreamEvent, Wire},
    routing::{self, Decision, Traits},
    schema::{ChatRequest, Endpoint, Message, Sealed},
    snapshot::{Conditions, Policy, Rule, TeamConfig},
    state::{self, CachedResponse},
    telemetry,
};

pub type Headers = Vec<(&'static str, String)>;

pub enum Reply {
    Json(Headers, Value),
    Stream(Headers, ClientStream),
}

/// The response body. Dropping it, which the server does when the client disconnects, stops
/// the provider call.
pub struct ClientStream {
    chunks: mpsc::Receiver<Bytes>,
    _gone: DropGuard,
}

impl Stream for ClientStream {
    type Item = Result<Bytes, std::convert::Infallible>;

    fn poll_next(
        mut self: Pin<&mut Self>,
        cx: &mut std::task::Context<'_>,
    ) -> Poll<Option<Self::Item>> {
        Poll::Ready(ready!(self.chunks.poll_recv(cx)).map(Ok))
    }
}

/// Why a request stopped before it had an answer.
enum Stop {
    Refused(RelayError),
    ClientGone,
}

impl From<RelayError> for Stop {
    fn from(e: RelayError) -> Self {
        Self::Refused(e)
    }
}

enum Outcome {
    Cached(CachedResponse),
    Complete,
    Streaming(Box<stream::Opened>),
}

/// Answers sent to the waiting handler. The receiver is gone if the client is.
type ReplySender = oneshot::Sender<Result<(Headers, Body), RelayError>>;

enum Body {
    Json(Value),
    Chunks(mpsc::Receiver<Bytes>),
}

/// Keeps every kind of caller in its own tenancy, whatever another service claims.
pub fn admit(app: &App, source: Source, config: &TeamConfig) -> Result<(), RelayError> {
    let refused =
        |message| Err(RelayError::new(403, "sandbox_violation", message).kind("permission_error"));
    match (source, config.is_lab) {
        (Source::Lab, true) => {
            if !app.settings.lab_enabled {
                return Err(RelayError::new(404, "not_found", "Failover Lab not found"));
            }
            if config.models.iter().any(|m| m.provider.kind != "mock") {
                return refused("A lab sandbox may only contain simulated providers");
            }
            Ok(())
        }
        (Source::Lab, false) => refused("Lab requests run only in a lab sandbox"),
        (_, true) => refused("A lab sandbox serves only the Failover Lab"),
        (_, false) => Ok(()),
    }
}

/// Where a request's trace and clock began, and how long authenticating it took.
pub struct Timing {
    pub span: opentelemetry::Context,
    pub started: Instant,
    pub auth_ms: f64,
}

/// What a request occupies for as long as it runs, settlement included.
pub struct Slot {
    _place: OwnedSemaphorePermit,
    pub(crate) memory: Option<OwnedSemaphorePermit>,
}

/// Runs one request. If the returned future is dropped, the client is taken to be gone.
pub async fn submit(
    app: Arc<App>,
    slot: Slot,
    principal: Principal,
    config: Arc<TeamConfig>,
    body: Input,
    timing: Timing,
) -> Result<Reply, RelayError> {
    let Timing { span, started, auth_ms } = timing;
    let gone = app.abort.child_token();
    let guard = gone.clone().drop_guard();
    let run = Run::new(principal, config, body, span, started, &app.events);
    let (tx, rx) = oneshot::channel();
    let work = app.clone().execute(run, auth_ms, gone, tx);
    app.tasks.spawn(async move {
        work.await;
        drop(slot); // after the stream and the settlement, not just the response headers
    });
    match rx.await {
        Ok(Ok((headers, Body::Json(json)))) => Ok(Reply::Json(headers, json)),
        Ok(Ok((headers, Body::Chunks(chunks)))) => {
            Ok(Reply::Stream(headers, ClientStream { chunks, _gone: guard }))
        }
        Ok(Err(error)) => Err(error),
        Err(_) => Err(RelayError::internal()), // the task ended without an answer
    }
}

impl App {
    /// A place among the requests in flight, or the refusal to send.
    pub(crate) fn admit_slot(&self) -> Result<Slot, RelayError> {
        let place = self.slots.clone().try_acquire_owned().map_err(|_| {
            METRICS.overloaded.inc();
            RelayError::unavailable("overloaded", "The gateway is handling too many requests")
        })?;
        Ok(Slot { _place: place, memory: None })
    }

    /// Room for one large body, or the refusal to send.
    pub(crate) fn admit_body(&self, bytes: usize) -> Result<OwnedSemaphorePermit, RelayError> {
        let kilobytes = u32::try_from(bytes.div_ceil(1000)).unwrap_or(u32::MAX);
        self.image_memory.clone().try_acquire_many_owned(kilobytes).map_err(|_| {
            METRICS.overloaded.inc();
            RelayError::unavailable("overloaded", "The gateway is handling too many images")
        })
    }

    async fn execute(
        self: Arc<Self>,
        mut run: Run,
        auth_ms: f64,
        gone: CancellationToken,
        reply: ReplySender,
    ) {
        let run = &mut run;
        run.span.span().set_attribute(KeyValue::new("relay.request_id", run.id.to_string()));
        run.event(
            "received",
            "Request received",
            "ok",
            json!({"model": run.body.model, "stream": run.body.stream}),
        );
        let who = if run.principal.api_key_id.is_some() {
            "API key validated"
        } else {
            "Session validated"
        };
        run.event("auth", who, "ok", json!({"took_ms": routing::round(auth_ms, 2)}));
        if let Some(prompt) = run.body.prompt.clone() {
            let message = format!("Prompt {} version {}", prompt.name, prompt.version);
            run.event("prompt", message, "ok", prompt.as_json());
        }
        match self.answer(run, &gone).await {
            Ok(Outcome::Complete) => {
                let mut output = responses::Output::default();
                if run.body.endpoint == Endpoint::Responses {
                    for step in std::mem::take(&mut run.steps) {
                        output.step(&step);
                    }
                    if output.breaks_format(run) {
                        // Charged, because the provider answered, but not passed off as valid.
                        let mut error = responses::broken_format();
                        self.reject(run, &error).await;
                        error.headers = shapes::headers(run);
                        let _ = reply.send(Err(error));
                        return;
                    }
                }
                let mut answer = messages::Output::default();
                if run.body.endpoint == Endpoint::Messages && run.raw.is_none() {
                    for step in std::mem::take(&mut run.steps) {
                        answer.step(&step);
                    }
                    if let Some(mut error) = answer.problem(run) {
                        self.reject(run, &error).await;
                        error.headers = shapes::headers(run);
                        error = error.header("x-should-retry", "false"); // it was paid for
                        let _ = reply.send(Err(error));
                        return;
                    }
                }
                self.finish(run).await;
                let body = if let Some(raw) = run.raw.take() {
                    raw
                } else if run.body.endpoint == Endpoint::Messages {
                    answer.end(run, run.tokens()).0
                } else if run.embeddings.is_some() {
                    shapes::embeddings(run, run.tokens())
                } else if run.body.endpoint == Endpoint::Responses {
                    output.end(run, run.tokens(), None).0
                } else {
                    shapes::completion(run, run.tokens())
                };
                let _ = reply.send(Ok((shapes::headers(run), Body::Json(body))));
            }
            Ok(Outcome::Cached(mut hit)) => {
                // It was checked before it was kept. This records what the rules say of it now.
                run.text = std::mem::take(&mut hit.text);
                run.tool_calls = std::mem::take(&mut hit.tool_calls);
                if let Err(mut error) = guard_answer(run, &mut vec![]) {
                    self.reject(run, &error).await;
                    error.headers = shapes::headers(run);
                    let _ = reply.send(Err(error));
                    return;
                }
                self.serve_cached(run, hit, reply).await;
            }
            Ok(Outcome::Streaming(opened)) => {
                let (tx, rx) = mpsc::channel(16);
                // If the client is already gone, dropping rx makes the first send fail.
                let _ = reply.send(Ok((shapes::headers(run), Body::Chunks(rx))));
                self.stream_body(run, *opened, &tx, &gone).await;
            }
            Err(Stop::Refused(mut error)) => {
                self.reject(run, &error).await;
                let mut headers = shapes::headers(run);
                let ran = run.attempts.iter().any(|a| a.cost_status != "none");
                if ran && run.body.endpoint == Endpoint::Messages {
                    // Anthropic's clients repeat a request on most errors, but not on this word.
                    headers.push(("x-should-retry", "false".into()));
                }
                headers.append(&mut error.headers);
                error.headers = headers;
                let _ = reply.send(Err(error));
            }
            Err(Stop::ClientGone) => {
                run.status = "cancelled";
                run.error_code = Some("client_disconnected");
                run.event("cancelled", "Client disconnected", "error", Value::Null);
                self.finish(run).await;
            }
        }
    }

    async fn answer(&self, run: &mut Run, gone: &CancellationToken) -> Result<Outcome, Stop> {
        let policy = resolve(run)?;
        guard_request(run)?;
        self.size(run, &policy)?;
        self.rate_limit(run, run.input_estimate + run.image_estimate + run.max_tokens).await?;
        if let Some(hit) = self.cache_lookup(run).await {
            return Ok(Outcome::Cached(hit));
        }
        if let Some(hit) = self.similar(run, &policy, gone).await? {
            return Ok(Outcome::Cached(hit));
        }
        self.route(run, policy).await?;
        let outcome = self.attempts(run, gone).await?;
        if matches!(outcome, Outcome::Complete) {
            guard_answer(run, &mut vec![])?;
        }
        Ok(outcome)
    }

    /// The input tokens of a Messages request, and whether the provider counted them. It counts
    /// as a request against the limits but generates nothing, so it costs nothing.
    pub async fn count_tokens(&self, mut run: Run) -> Result<(i64, bool), RelayError> {
        let run = &mut run;
        admit(self, run.principal.source, &run.config)?;
        let policy = resolve(run)?;
        guard_request(run)?; // the provider that counts gets to see it
        self.size(run, &policy)?;
        self.rate_limit(run, 0).await?;
        let decision = self.decide(&run.config, policy, &traits(run, &[]), false).await;
        let Some(chosen) = decision.ranked.first() else { return Err(no_candidates(&decision)) };
        let estimate = run.input_estimate + chosen.image_tokens;
        if chosen.wire != Wire::Messages {
            return Ok((estimate, false));
        }
        Ok(match self.provider_count(run, &chosen.model).await {
            Some(tokens) => (tokens, true),
            None => (estimate, false),
        })
    }

    fn size(&self, run: &mut Run, policy: &Policy) -> Result<(), RelayError> {
        if let Some(found) = &run.embeddings {
            run.input_estimate = found.inputs.iter().map(|t| money::estimate_text(t)).sum();
            return Ok(());
        }
        let counted: Vec<_> = run.body.messages.iter().map(counted).collect();
        run.input_estimate = money::estimate_messages(counted.iter().map(String::as_str));
        if let Some(native) = &run.body.native {
            // Thinking and other parts that have no place in the translated form count too.
            run.input_estimate = money::estimate_text(&native.text());
            run.input_estimate += tool_prompt(&run.body);
        } else if !run.body.tools.is_empty() {
            run.input_estimate += money::estimate_text(&json!(run.body.tools).to_string());
        }
        if let Some(format) =
            run.body.response_format.as_ref().filter(|_| run.body.native.is_none())
        {
            run.input_estimate += money::estimate_text(&format.to_string());
        }
        // The quota is taken before a model is chosen, so it covers the dearest one.
        let bounds = policy.rules.iter().filter(|r| r.model.supports_vision);
        run.image_estimate =
            bounds.map(|r| routing::image_tokens(&r.model, &run.images)).max().unwrap_or(0);
        let limit = self.settings.max_output_tokens;
        run.max_tokens =
            run.body.output_limit.unwrap_or(self.settings.default_max_output_tokens.min(limit));
        if run.max_tokens > limit {
            let param = match run.body.endpoint {
                Endpoint::Chat | Endpoint::Messages => "max_tokens",
                Endpoint::Responses => "max_output_tokens",
            };
            let message = format!("{param} may not exceed {limit} on this gateway");
            return Err(RelayError::bad_request(message).param(param));
        }
        Ok(())
    }

    async fn rate_limit(&self, run: &mut Run, needed: i64) -> Result<(), RelayError> {
        let config = &run.config;
        run.buckets = state::buckets(
            &self.settings,
            config.team_id,
            &config.limits,
            &run.principal.quota_keys,
        );
        let span = telemetry::child(
            &run.span,
            "rate_limit",
            vec![KeyValue::new("buckets", run.buckets.len() as i64)],
        );
        let result = match self.store.limit_acquire(&run.buckets, needed).await {
            Ok(result) => result,
            Err(e) if self.settings.rate_limit_fail_open => {
                tracing::warn!(error = %e, "rate limiter unavailable: failing open");
                run.event(
                    "rate_limit",
                    "Rate limiter unavailable; allowed by policy",
                    "warn",
                    Value::Null,
                );
                return Ok(());
            }
            Err(e) => {
                tracing::error!(error = %e, "rate limiter unavailable");
                span.fail("rate_limiter_unavailable");
                return Err(RelayError::unavailable(
                    "rate_limiter_unavailable",
                    "Quota state is unavailable, so the request was refused",
                ));
            }
        };
        drop(span);
        let denied = result.denied;
        run.limit = Some(result);
        let Some((index, wait_ms)) = denied else {
            run.event(
                "rate_limit",
                "Rate limit accepted",
                "ok",
                json!({"estimated_tokens": needed}),
            );
            return Ok(());
        };
        let bucket = &run.buckets[index];
        METRICS.rate_limited.with_label_values(&[bucket.scope]).inc();
        let mut details = json!({
            "scope": bucket.scope,
            "metric": bucket.metric,
            "limit_per_minute": bucket.per_minute,
            "burst": bucket.burst,
            "requested": if bucket.metric == "tokens" { needed } else { 1 },
        });
        if wait_ms < 0 {
            let message = format!(
                "This request may use {needed} tokens but the {} limit allows at most {} at once. \
                 Lower max_tokens or shorten the prompt.",
                bucket.scope, bucket.burst
            );
            return Err(RelayError::new(429, "request_exceeds_token_limit", message)
                .kind("rate_limit_error")
                .details(details));
        }
        details["retry_after_ms"] = json!(wait_ms);
        let wait_s = ((wait_ms + 999) / 1000).max(1);
        let message = format!(
            "Rate limit reached: {} {} per minute ({}). Retry in {wait_s}s.",
            bucket.per_minute, bucket.metric, bucket.scope
        );
        Err(RelayError::new(429, "rate_limit_exceeded", message)
            .kind("rate_limit_error")
            .header("retry-after", wait_s.to_string())
            .details(details))
    }

    // --- cache ---

    async fn cache_lookup(&self, run: &mut Run) -> Option<CachedResponse> {
        if !run.config.cache_enabled || run.embeddings.is_some() {
            return None;
        }
        if run.body.endpoint != Endpoint::Chat || !run.images.is_empty() {
            if run.body.cache == "use" {
                run.cache_status = "bypass";
                run.event("cache", "Requests with images are not cached", "ok", Value::Null);
            }
            return None;
        }
        if run.body.cache == "bypass" {
            run.cache_status = "bypass";
            run.event("cache", "Cache bypassed by request", "ok", Value::Null);
            return None;
        }
        if run.body.cache != "use" && run.body.temperature != Some(0.0) {
            return None; // sampled output is not cached unless asked for
        }
        let body = &run.body;
        let messages: Vec<_> = body.messages.iter().map(Message::cache_entry).collect();
        let mut request = json!({
            "max_tokens": run.max_tokens,
            "messages": messages,
            "model": body.model,
            "stop": body.stop,
            "strategy": body.strategy,
            "temperature": body.temperature,
        });
        for (key, value) in body.extras() {
            request[key] = value;
        }
        if let Some(prompt) = &body.prompt {
            request["prompt"] = json!([prompt.id, prompt.version]);
        }
        request.sort_all_objects(); // see state::cache_digest
        let digest = state::cache_digest(run.config.version, &request);
        let hit = {
            let span = telemetry::child(&run.span, "cache.lookup", vec![]);
            let hit = self.store.cache_get(run.config.team_id, &digest).await.unwrap_or(None);
            span.set("relay.cache.hit", hit.is_some());
            hit
        };
        run.cache_digest = Some(digest);
        let (status, counter, message) = if hit.is_some() {
            ("hit", &METRICS.cache_hits, "Cache hit")
        } else {
            ("miss", &METRICS.cache_misses, "Cache miss")
        };
        run.cache_status = status;
        counter.inc();
        run.event("cache", message, "ok", Value::Null);
        hit
    }

    async fn serve_cached(&self, run: &mut Run, hit: CachedResponse, reply: ReplySender) {
        run.simulated = hit.provider.ends_with("-sim");
        run.provider = Some(hit.provider);
        run.model = Some(hit.model);
        // What the semantic cache saved is counted there, with what looking cost.
        run.saved_micro = if run.cache_status == "hit" { hit.cost_micro } else { 0 };
        run.status = "success";
        run.http_status = Some(200);
        run.finish_reason = Some(hit.finish_reason);
        run.event(
            "completed",
            if run.lookup.is_some() {
                "Served from the semantic cache; nothing was generated"
            } else {
                "Served from cache; no provider was called"
            },
            "ok",
            Value::Null,
        );
        run.latency_ms = Some(run.now_ms());
        self.finish(run).await;
        let usage = crate::providers::Usage {
            input_tokens: hit.input_tokens,
            output_tokens: hit.output_tokens,
            ..Default::default()
        };
        let headers = shapes::headers(run);
        if !run.body.stream {
            let _ = reply.send(Ok((headers, Body::Json(shapes::completion(run, usage)))));
            return;
        }
        let mut delta = json!({"role": "assistant", "content": run.text});
        if !run.tool_calls.is_empty() {
            let calls = run.tool_calls.iter().enumerate().map(|(index, call)| {
                let mut piece = call.to_openai();
                piece["index"] = json!(index);
                piece
            });
            delta["tool_calls"] = calls.collect();
        }
        let mut chunks = vec![shapes::chunk(run, delta, None)];
        chunks.extend(shapes::closing(run, usage));
        let (tx, rx) = mpsc::channel(chunks.len());
        for chunk in chunks {
            let _ = tx.try_send(chunk); // the channel has room for all of them
        }
        let _ = reply.send(Ok((headers, Body::Chunks(rx))));
    }

    // --- routing ---

    async fn route(&self, run: &mut Run, policy: Policy) -> Result<(), RelayError> {
        let origins = origins(&run.body);
        let traits = traits(run, &origins);
        let decision = {
            let strategy = KeyValue::new("strategy", policy.strategy.clone());
            let span = telemetry::child(&run.span, "routing.decide", vec![strategy]);
            let decision = self.decide(&run.config, policy, &traits, true).await;
            if let Some(top) = decision.ranked.first() {
                span.set("relay.routing.selected", top.model.reference.clone());
            }
            span.set("relay.routing.excluded", decision.excluded.len() as i64);
            decision
        };
        for c in &decision.excluded {
            run.event(
                "excluded",
                format!("{} excluded: {}", c.model.reference, c.detail),
                "warn",
                json!({"provider": c.provider(), "reason": c.excluded}),
            );
        }
        let top = decision.ranked.first().map(|c| c.model.clone());
        let strategy = decision.policy.strategy.clone();
        let refusal = top.is_none().then(|| no_candidates(&decision));
        run.decision = Some(decision);
        if let Some(refusal) = refusal {
            return Err(refusal);
        }
        if let Some(model) = top {
            run.event(
                "routing",
                format!("{} selected ({strategy})", model.reference),
                "ok",
                json!({"provider": model.provider.slug, "model": model.upstream_id, "strategy": strategy}),
            );
        }
        Ok(())
    }

    /// The one implementation of routing decisions. The dashboard preview calls it with
    /// `live` false, which leaves round-robin and retry-budget state alone.
    pub async fn decide(
        &self,
        config: &TeamConfig,
        policy: Policy,
        traits: &Traits<'_>,
        live: bool,
    ) -> Decision {
        let models: Vec<_> = policy.rules.iter().map(|r| r.model.clone()).collect();
        let count_for = live.then_some(config.team_id);
        let measured = match self.store.signals(&models, count_for).await {
            Ok(signals) => {
                let decision =
                    routing::evaluate(policy.clone(), traits, &signals, config.local_only);
                let rotate = policy.strategy == "weighted_round_robin" && live;
                if rotate && !decision.ranked.is_empty() {
                    let scope = format!("{}:{}", config.team_id, policy.alias);
                    let weights =
                        decision.ranked.iter().map(|c| (c.model.reference.as_str(), c.weight));
                    self.store.round_robin(&scope, weights).await.map(|pick| (decision, pick))
                } else {
                    Ok((decision, None))
                }
            }
            Err(e) => Err(e),
        };
        let (mut decision, pick) = measured.unwrap_or_else(|_| {
            let mut decision = routing::evaluate(
                policy,
                traits,
                &std::collections::HashMap::new(),
                config.local_only,
            );
            decision.notes.push("Live signals unavailable; decided from configuration only");
            (decision, None)
        });
        routing::rank(&mut decision, pick.as_deref());
        decision
    }
}

/// Maps the requested model to an alias policy or to a direct selection.
/// What a request with an API key must say about itself where a budget depends on it. Otherwise
/// a client could leave a budget by leaving a header out, or spend another one's.
fn accountable(run: &Run) -> Result<(), RelayError> {
    let who = &run.principal;
    if who.source != Source::Api {
        return Ok(());
    }
    let named = who.labels.project.as_deref();
    if let Some(project) = named.filter(|_| who.project.is_none())
        && run.config.budgets.iter().any(|b| b.project.as_deref() == Some(project))
    {
        let message =
            format!("The project '{project}' has a budget, so only keys made for it may use it");
        return Err(RelayError::new(403, "project_not_allowed", message)
            .kind("permission_error")
            .param("x-relay-project"));
    }
    if who.labels.end_user.is_none()
        && run.config.budgets.iter().any(|b| b.per_end_user && b.covers(&who.quota_keys, named))
    {
        let message = "A budget per end user applies, so the X-Relay-End-User header must name one";
        return Err(RelayError::new(400, "end_user_required", message).param("x-relay-end-user"));
    }
    Ok(())
}

/// Keeps what the rules came to, and turns a refusal into an error.
fn ruled(run: &mut Run, verdict: Verdict) -> Result<(), RelayError> {
    for f in verdict.findings {
        METRICS.guardrails.with_label_values(&[&*f.kind, f.outcome]).inc();
        let rule = f.record["rule"].as_str().unwrap_or_default();
        let stage = f.record["stage"].as_str().unwrap_or_default();
        run.event(
            "guardrail",
            format!("Rule '{rule}' on the {stage}: {}", f.outcome.replace('_', " ")),
            if f.outcome == "blocked" { "error" } else { "warn" },
            json!({"found": f.record["found"]}),
        );
        run.guardrails.push(f.record);
    }
    match verdict.refusal {
        None => Ok(()),
        Some(refusal) => {
            run.withheld = true;
            Err(refusal)
        }
    }
}

fn guard_request(run: &mut Run) -> Result<(), RelayError> {
    let config = run.config.clone();
    let inputs = run.embeddings.as_mut().map_or(&mut [][..], |e| &mut e.inputs);
    let verdict = guardrails::check_request(&config.guardrails, &mut run.body, inputs);
    ruled(run, verdict)
}

/// Checks a complete answer. `held` are the events of a stream that was kept back for it.
fn guard_answer(run: &mut Run, held: &mut Vec<StreamEvent>) -> Result<(), RelayError> {
    let config = run.config.clone();
    if run.embeddings.is_some() || !guardrails::check_answers(&config.guardrails) {
        return Ok(());
    }
    let answer = guardrails::Answer {
        text: &mut run.text,
        calls: &mut run.tool_calls,
        steps: if held.is_empty() { &mut run.steps } else { held },
        raw: &mut run.raw,
    };
    let verdict = guardrails::check_answer(&config.guardrails, answer);
    ruled(run, verdict).inspect_err(|_| {
        run.text.clear();
        run.tool_calls.clear();
    })
}

fn resolve(run: &Run) -> Result<Policy, RelayError> {
    accountable(run)?;
    let (wanted, config) = (&run.body.model, &run.config);
    let allowed = &run.principal.allowed_models;
    let named = |name: &String| allowed.is_empty() || allowed.contains(name);
    let (policy, permitted) = if let Some(policy) = config.policies.get(wanted) {
        let mut policy = policy.clone();
        if let Some(strategy) = run.body.strategy {
            policy.strategy = strategy.to_owned();
        }
        (policy, named(wanted))
    } else {
        let by = |test: &dyn Fn(&crate::snapshot::Model) -> bool| -> Vec<_> {
            config.models.iter().filter(|m| test(m)).cloned().collect()
        };
        let mut matches = by(&|m| m.reference == *wanted);
        if matches.is_empty() {
            matches = by(&|m| m.upstream_id == *wanted);
        }
        if matches.is_empty() {
            let message =
                format!("Model '{wanted}' does not exist or is not available to this team");
            return Err(RelayError::new(404, "model_not_found", message).param("model"));
        }
        if run.body.strategy.is_some() {
            return Err(RelayError::bad_request(
                "relay.strategy applies only to model aliases such as relay/auto",
            )
            .param("relay.strategy"));
        }
        matches.sort_by(|a, b| {
            (a.provider.priority, &a.reference).cmp(&(b.provider.priority, &b.reference))
        });
        if !named(wanted) {
            // A bare model name reaches every deployment of it, but the key may not.
            matches.retain(|m| allowed.contains(&m.reference));
        }
        let permitted = !matches.is_empty();
        let policy = Policy {
            alias: wanted.clone(),
            strategy: "direct".into(),
            max_fallbacks: matches.len() as i32 - 1,
            rules: (0..)
                .zip(matches)
                .map(|(position, model)| Rule {
                    model,
                    position,
                    weight: 1,
                    conditions: Some(Conditions::default()),
                })
                .collect(),
            ..Policy::default()
        };
        (policy, permitted)
    };
    if !permitted {
        let message = format!("This API key may not use model '{wanted}'");
        return Err(RelayError::new(403, "model_not_allowed", message)
            .kind("permission_error")
            .param("model"));
    }
    Ok(policy)
}

const TOOL_PROMPT_TOKENS: i64 = 804;
const CLIENT_TOOL_TOKENS: i64 = 1000;

/// What Anthropic adds to a request with tools: at most this for having any (its documentation
/// lists 285 to 804 tokens by model), and the definitions of those that it defines itself.
fn tool_prompt(body: &ChatRequest) -> i64 {
    let built_in = body.tools.iter().filter(|t| t["function"].get("parameters").is_none());
    match body.tools.len() {
        0 => 0,
        _ => TOOL_PROMPT_TOKENS + built_in.count() as i64 * CLIENT_TOOL_TOKENS,
    }
}

/// What a message adds to the token estimate.
fn counted(message: &Message) -> String {
    let mut out = run::generated(&message.text, &message.tool_calls);
    let carried = message.tool_calls.iter().flat_map(|c| &c.reasoning);
    carried.chain(&message.reasoning).for_each(|sealed| out.push_str(sealed));
    out
}

pub fn is_json(text: &str) -> bool {
    serde_json::from_str::<serde::de::IgnoredAny>(text).is_ok()
}

/// Who wrote the encrypted reasoning that this request needs understood. In Chat Completions
/// that is only what belongs to the tool calls being answered now.
fn origins(body: &ChatRequest) -> Vec<String> {
    let sealed: Vec<&String> = match body.endpoint {
        Endpoint::Responses => body.messages.iter().filter_map(|m| m.reasoning.as_ref()).collect(),
        Endpoint::Chat | Endpoint::Messages => {
            let current = body.messages.iter().rev().take_while(|m| m.role != "user");
            current.flat_map(|m| &m.tool_calls).flat_map(|c| &c.reasoning).collect()
        }
    };
    let mut found: Vec<_> =
        sealed.into_iter().filter_map(|s| Some(Sealed::open(s)?.origin.to_owned())).collect();
    found.sort_unstable();
    found.dedup();
    found
}

/// Whether text follows an image within one message.
fn interleaved(message: &Message) -> bool {
    use crate::schema::Part;
    let after = message.parts.iter().skip_while(|p| matches!(p, Part::Text(_)));
    after.skip(1).any(|p| matches!(p, Part::Text(_)))
}

fn traits<'a>(run: &'a Run, origins: &'a [String]) -> Traits<'a> {
    let body = &run.body;
    let native = body.native.as_deref();
    let base = Traits {
        input_tokens: run.input_estimate,
        max_tokens: run.max_tokens,
        stream: body.stream,
        custom_temperature: body.temperature.is_some_and(|t| t != 1.0)
            || native.is_some_and(|n| n.sampling),
        has_stop: !body.stop.is_empty(),
        tools: body.offers_tools(),
        forced_tool: body.forces_tool(),
        single_tool_call: body.parallel_tool_calls == Some(false),
        parallel_tools: body.parallel_tool_calls == Some(true) && body.offers_tools(),
        strict_tools: body.tools.iter().any(|t| t["function"]["strict"] == true),
        strict_schema: body
            .response_format
            .as_ref()
            .is_some_and(|f| f["json_schema"]["strict"] == true),
        foreign_calls: foreign_calls(body),
        json_format: body.json_format(),
        responses: body.endpoint == Endpoint::Responses,
        messages: body.endpoint == Endpoint::Messages,
        messages_only: native.and_then(|n| n.needs),
        cache: native.map(|n| n.cache).unwrap_or_default(),
        effort: body.effort,
        items_only: body.messages.iter().any(|m| m.phase.is_some()),
        origin: origins.first().map(String::as_str),
        mixed_origins: origins.len() > 1,
        images: &run.images,
        interleaved: body.messages.iter().any(interleaved),
        project: run.principal.labels.project.as_deref(),
        ..Traits::default()
    };
    match &run.embeddings {
        None => base,
        Some(found) => Traits {
            embedding: true,
            dimensions: found.dimensions,
            largest_input: found.inputs.iter().map(|t| money::estimate_text(t)).max(),
            ..base
        },
    }
}

/// Whether the turn in progress holds tool calls that Gemini would refuse. Only the first call
/// of each answer since the last user message has to be Gemini's own.
fn foreign_calls(body: &crate::schema::ChatRequest) -> bool {
    let current = body.messages.iter().rev().take_while(|m| m.role != "user");
    current.filter_map(|m| m.tool_calls.first()).any(|c| !crate::providers::made_by_gemini(c))
}

fn no_candidates(decision: &Decision) -> RelayError {
    // Reasons that describe the request, not provider availability.
    const REQUEST: [&str; 23] = [
        "condition",
        "no_messages",
        "no_streaming",
        "unsupported_parameter",
        "output_limit",
        "context_window",
        "wrong_kind",
        "no_tools",
        "no_tool_choice",
        "no_json_mode",
        "no_json_schema",
        "no_streaming_tools",
        "no_parallel_tools",
        "no_strict_schema",
        "incompatible_features",
        "foreign_tool_calls",
        "foreign_reasoning",
        "no_responses",
        "no_reasoning_effort",
        "no_vision",
        "no_image_detail",
        "no_image_bound",
        "image_limit",
    ];
    let alias = &decision.policy.alias;
    let excluded: Vec<_> = decision
        .excluded
        .iter()
        .map(|c| json!({"model": c.model.reference, "reason": c.excluded, "detail": c.detail}))
        .collect();
    let details = json!({"excluded": excluded});
    let about_request = |c: &routing::Candidate| c.excluded.is_some_and(|r| REQUEST.contains(&r));
    if !decision.excluded.is_empty() && decision.excluded.iter().all(about_request) {
        let mut reasons: Vec<_> = decision.excluded.iter().map(|c| c.detail.as_str()).collect();
        reasons.sort_unstable();
        reasons.dedup();
        let message =
            format!("No model behind '{alias}' supports this request: {}", reasons.join("; "));
        return RelayError::new(400, "no_compatible_model", message).details(details);
    }
    let message = format!("No provider is currently available for '{alias}'");
    RelayError::new(503, "no_eligible_provider", message)
        .kind("service_unavailable")
        .header("retry-after", "5")
        .details(details)
}
