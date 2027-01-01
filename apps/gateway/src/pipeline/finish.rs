//! Settlement, shared-state release and the permanent record.

use std::time::Duration;

use chrono::Utc;
use opentelemetry::{KeyValue, trace::TraceContextExt};
use serde_json::{Value, json};
use sqlx::PgConnection;
use uuid::Uuid;

use super::{Run, run::Attempt};
use crate::{
    app::App,
    budgets::{self, Charge},
    db,
    error::RelayError,
    images,
    messages::CacheUse,
    metrics::{METRICS, model_label, provider_label},
    money::usd,
    routing::round,
    schema::{Endpoint, Part, ToolCall, extra_content},
    snapshot::Model,
    state::{CachedResponse, Permit, Transition},
    telemetry,
};

const REJECTION_LOGS_PER_SECOND: u32 = 20;

/// PostgreSQL text cannot hold NUL, and one in a prompt must not lose the request's record.
fn clean(text: &str) -> String {
    text.replace('\0', "\u{fffd}")
}

fn clean_json(value: &mut Value) {
    match value {
        Value::String(s) if s.contains('\0') => *s = clean(s),
        Value::Array(items) => items.iter_mut().for_each(clean_json),
        Value::Object(map) => map.values_mut().for_each(clean_json),
        _ => {}
    }
}

fn small(tokens: i64) -> i32 {
    i32::try_from(tokens.max(0)).unwrap_or(i32::MAX)
}

fn charge<'a>(run: &'a Run, a: &'a Attempt) -> Charge<'a> {
    let usage = a.usage.unwrap_or_default();
    Charge {
        team_id: run.config.team_id,
        api_key_id: run.principal.api_key_id,
        request_id: run.id,
        attempt_no: a.no,
        provider: &a.model.provider.slug,
        model: &a.model.upstream_id,
        input_tokens: small(usage.input_tokens),
        output_tokens: small(usage.output_tokens),
        cached_tokens: small(usage.cached_tokens),
        reported_micro: usage.reported_micro,
        estimated_micro: a.reserved_micro,
        cost_micro: a.cost_micro,
        cost_status: a.cost_status,
        price_version: a.model.price.map_or(0, |p| p.version),
        started_at: a.started_at,
        project: run.principal.labels.project.as_deref(),
        end_user: run.principal.labels.end_user.as_deref(),
    }
}

/// What was asked, in numbers and names: never the content.
/// What routing looked at and nothing else in the record says, so that the decision can be
/// replayed. A fact that is left out was not so; without a version nothing is known.
fn routing_facts(run: &Run) -> Value {
    let origins = super::origins(&run.body);
    let t = super::traits(run, &origins);
    let mut out = json!({"v": 1, "config": run.config.version});
    let facts = [
        // The count of tools does not tell, if only the conversation has calls.
        ("tools", t.tools),
        ("custom_temperature", t.custom_temperature),
        ("forced_tool", t.forced_tool),
        ("single_tool_call", t.single_tool_call),
        ("parallel_tools", t.parallel_tools),
        ("strict_tools", t.strict_tools),
        ("strict_schema", t.strict_schema),
        ("foreign_calls", t.foreign_calls),
        ("items_only", t.items_only),
        ("interleaved", t.interleaved),
        ("sealed", t.origin.is_some()),
    ];
    for (name, _) in facts.iter().filter(|(_, is)| *is) {
        out[*name] = json!(true);
    }
    match t.cache {
        CacheUse::None => {}
        CacheUse::Short => out["cache"] = json!("short"),
        CacheUse::Long => out["cache"] = json!("long"),
    }
    if let Some(needs) = t.messages_only {
        out["messages_only"] = json!(needs);
    }
    if let Some(strategy) = run.body.strategy {
        out["strategy"] = json!(strategy);
    }
    if let Some(largest) = t.largest_input {
        out["largest_input"] = json!(largest);
    }
    if !t.images.is_empty() {
        let sizes = t.images.iter().map(|i| json!([i.width, i.height, i.detail.name()]));
        out["images"] = sizes.collect();
    }
    out
}

fn params(run: &Run) -> Value {
    let characters =
        |texts: &mut dyn Iterator<Item = &String>| texts.map(|t| t.chars().count()).sum::<usize>();
    if let Some(found) = &run.embeddings {
        return json!({
            "endpoint": "embeddings",
            "input_count": found.inputs.len(),
            "input_characters": characters(&mut found.inputs.iter()),
            "estimated_input_tokens": run.input_estimate,
            "dimensions": found.dimensions,
            "routing": routing_facts(run),
        });
    }
    let body = &run.body;
    let chosen = body.tool_choice.as_ref().map(|c| match c.get("function") {
        Some(function) => function["name"].clone(),
        None => c.clone(),
    });
    let mut out = json!({
        "temperature": body.temperature,
        "max_tokens": run.max_tokens,
        "stop_sequences": body.stop.len(),
        "message_count": body.messages.len(),
        "input_characters": characters(&mut body.messages.iter().map(|m| &m.text)),
        "estimated_input_tokens": run.input_estimate,
        "cache_mode": body.cache,
        "tool_count": body.tools.len(),
        "tool_choice": chosen,
        "tool_calls": run.tool_calls.len(),
        "response_format": body.json_format(),
        "routing": routing_facts(run),
    });
    // As for embeddings, only what differs from a plain chat completion is named.
    if body.endpoint != Endpoint::Chat {
        out["endpoint"] = json!(body.endpoint.name());
    }
    if let Some(attempt) = run.attempts.last() {
        if body.endpoint != Endpoint::Chat || attempt.wire != body.endpoint.wire() {
            out["upstream_api"] = json!(attempt.wire.name());
        }
        // Part of the input tokens.
        let written = run.tokens().cache_write_tokens;
        if written > 0 && body.endpoint == Endpoint::Messages {
            out["cache_write_tokens"] = json!(written);
        }
        // Part of the output tokens, not in addition to them.
        let reasoning = run.tokens().reasoning_tokens;
        if reasoning > 0 {
            out["reasoning_tokens"] = json!(reasoning);
        }
    }
    if let Some(effort) = body.effort {
        out["reasoning_effort"] = json!(effort);
    }
    for (key, value) in images::summary(&run.images) {
        out[key] = value;
    }
    if !run.images.is_empty() {
        out["estimated_image_tokens"] = json!(run.image_estimate);
    }
    out
}

fn shown(parts: &[Part]) -> String {
    let words = parts.iter().map(|part| match part {
        Part::Text(text) => text.clone(),
        Part::Image(i) => {
            format!("[{} {}x{}]", i.facts.media_type, i.facts.width, i.facts.height)
        }
    });
    words.collect::<Vec<_>>().join("\n")
}

/// Stored only when the team turned content logging on.
fn content(run: &Run) -> Value {
    if let Some(found) = &run.embeddings {
        return json!({"input": found.inputs});
    }
    // Reasoning, even encrypted, is not kept.
    let call = |call: &ToolCall| {
        let mut out = call.to_plain();
        if let Some(extra) = extra_content(call.signature.as_ref(), &[]) {
            out["extra_content"] = extra;
        }
        out
    };
    let calls = |calls: &[ToolCall]| calls.iter().map(call).collect::<Value>();
    let said = run.body.messages.iter().filter(|m| m.reasoning.is_none());
    let messages = said.map(|m| {
        let mut entry = json!({"role": m.role, "content": m.text});
        if !m.parts.is_empty() {
            // Where an image was, never the image.
            entry["content"] = json!(shown(&m.parts));
        }
        if !m.tool_calls.is_empty() {
            entry["tool_calls"] = calls(&m.tool_calls);
        }
        if let Some(id) = &m.tool_call_id {
            entry["tool_call_id"] = json!(id);
        }
        entry
    });
    let mut content = json!({"messages": messages.collect::<Vec<_>>(), "completion": run.text});
    if !run.tool_calls.is_empty() {
        content["tool_calls"] = calls(&run.tool_calls);
    }
    content
}

impl App {
    /// Settles money first, then frees shared state. Safe to call twice.
    pub(super) async fn close_attempt(&self, run: &mut Run, i: usize) {
        if std::mem::replace(&mut run.attempts[i].closed, true) {
            return;
        }
        let cost = KeyValue::new("cost_micro", run.attempts[i].cost_micro);
        let span = telemetry::child(&run.span, "usage.settle", vec![cost]);
        self.settle(run, &run.attempts[i]).await;
        drop(span);

        let a = &run.attempts[i];
        if !a.quota.is_empty() {
            // Without a report the vendor may have counted all of it.
            let used = a.usage.map_or(a.quota_tokens, |u| u.input_tokens + u.output_tokens);
            let used = if a.cost_status == "none" { 0 } else { used };
            let _ = self.store.limit_reconcile(&a.quota, a.quota_tokens, used).await;
        }
        let (model, permit, slot) = (a.model.clone(), a.permit.clone(), a.slot.clone());
        let (outcome, reason) = match (&a.error, a.status) {
            (_, "success") => ("success", "Probes succeeded".to_owned()),
            (Some(e), _) => {
                let outcome = if e.is_breaker_failure() { "failure" } else { "neutral" };
                (outcome, format!("{}: {}", e.kind.name(), e.message))
            }
            _ => ("neutral", String::new()),
        };
        self.free(run, &model, &permit, slot.as_deref(), outcome, &reason).await;

        let a = &mut run.attempts[i];
        if outcome != "neutral" {
            let timed = if run.body.stream { a.ttft_ms } else { Some(a.latency_ms) };
            let timed = timed.filter(|_| outcome == "success");
            let _ = self.store.observe(model.id, timed, outcome == "failure").await;
        }
        let (slug, name) = (model.provider.slug.as_str(), model.upstream_id.as_str());
        METRICS
            .provider_requests
            .with_label_values(&[provider_label(slug), model_label(slug, name), a.status])
            .inc();
        if !run.images.is_empty() {
            METRICS
                .images
                .with_label_values(&[provider_label(slug)])
                .inc_by(run.images.len() as u64);
        }
        METRICS
            .provider_latency
            .with_label_values(&[provider_label(slug)])
            .observe(a.latency_ms / 1000.0);
        if let Some(e) = &a.error {
            METRICS.provider_errors.with_label_values(&[provider_label(slug), e.kind.name()]).inc();
        }
        if let Some(usage) = a.usage.filter(|_| a.cost_status != "none") {
            let count = |direction, n: i64| {
                METRICS
                    .tokens
                    .with_label_values(&[provider_label(slug), model_label(slug, name), direction])
                    .inc_by(n.max(0) as u64);
            };
            count("input", usage.input_tokens);
            count("output", usage.output_tokens);
            if usage.reasoning_tokens > 0 {
                METRICS
                    .reasoning_tokens
                    .with_label_values(&[provider_label(slug), model_label(slug, name)])
                    .inc_by(usage.reasoning_tokens as u64);
            }
            let spent = a.cost_micro as f64 / 1e6;
            METRICS
                .cost
                .with_label_values(&[provider_label(slug), model_label(slug, name), a.cost_status])
                .inc_by(spent);
        }
        a.span = None; // ends it
    }

    async fn settle(&self, run: &Run, a: &Attempt) {
        for wait in [Some(50), Some(250), Some(1000), None] {
            let done = db::bounded(async {
                let mut tx = self.db.begin().await?;
                if a.cost_status == "none" {
                    budgets::release(&mut tx, run.id, a.no).await?;
                } else {
                    budgets::settle(&mut tx, &charge(run, a)).await?;
                }
                tx.commit().await
            });
            match (done.await, wait) {
                (Ok(()), _) => return,
                (Err(_), Some(ms)) => tokio::time::sleep(Duration::from_millis(ms)).await,
                (Err(e), None) => {
                    // The hold stays active and the reconciler charges it once it expires.
                    tracing::error!(error = %e, request_id = %run.id, attempt = a.no, "settlement failed");
                }
            }
        }
    }

    pub(super) async fn free(
        &self,
        run: &mut Run,
        model: &Model,
        permit: &Permit,
        slot: Option<&str>,
        outcome: &str,
        reason: &str,
    ) {
        if let Some(token) = slot {
            let _ = self.store.slot_release(model.provider.id, token).await;
        }
        self.record_breaker(run, model, permit, outcome, reason).await;
    }

    pub(super) async fn record_breaker(
        &self,
        run: &mut Run,
        model: &Model,
        permit: &Permit,
        outcome: &str,
        reason: &str,
    ) {
        if let Ok(Some(moved)) = self.store.breaker_record(&model.provider, permit, outcome).await {
            self.breaker_moved(run, model, &moved, reason);
        }
    }

    pub(super) fn breaker_moved(
        &self,
        run: &mut Run,
        model: &Model,
        moved: &Transition,
        reason: &str,
    ) {
        let (provider, to) = (&model.provider, moved.to.as_str());
        let slug = provider.slug.as_str();
        METRICS.breaker_transitions.with_label_values(&[provider_label(slug), to]).inc();
        let level = match to {
            "open" => 2.0,
            "half_open" => 1.0,
            _ => 0.0,
        };
        METRICS
            .breaker_state
            .with_label_values(&[run.config.slug.as_str(), provider_label(slug)])
            .set(level);
        run.event(
            "breaker",
            format!("{slug} circuit {} → {to}", moved.from),
            if to == "closed" { "ok" } else { "warn" },
            json!({"provider": slug, "state": to}),
        );
        tracing::warn!(provider = slug, to, reason, request_id = %run.id, "circuit breaker transition");
        let (pool, team, id) = (self.db.clone(), run.config.team_id, provider.id);
        let (moved, reason) = (moved.clone(), clean(&reason.chars().take(200).collect::<String>()));
        self.tasks.spawn(async move {
            let stored = sqlx::query(
                "INSERT INTO circuit_breaker_events
                     (id, team_id, provider_id, from_state, to_state, reason)
                 VALUES ($1, $2, $3, $4, $5, $6)",
            )
            .bind(Uuid::new_v4())
            .bind(team)
            .bind(id)
            .bind(moved.from)
            .bind(moved.to)
            .bind(reason)
            .execute(&pool);
            if let Err(e) = db::bounded(stored).await {
                tracing::error!(error = %e, "circuit event could not be written");
            }
        });
    }

    pub(super) async fn reject(&self, run: &mut Run, error: &RelayError) {
        run.http_status = Some(error.status);
        run.error_code = Some(error.code);
        run.error_message = Some(error.message.chars().take(500).collect());
        run.status = match error.code {
            "rate_limit_exceeded" | "request_exceeds_token_limit" | "deployment_quota_exceeded" => {
                "rate_limited"
            }
            "budget_exceeded" => "budget_rejected",
            _ if error.status >= 500 || !run.attempts.is_empty() => "error",
            _ => "rejected",
        };
        run.event("rejected", error.message.clone(), "error", json!({"code": error.code}));
        self.finish(run).await;
    }

    /// Closes attempts and writes the final record. Runs exactly once per request.
    pub(super) async fn finish(&self, run: &mut Run) {
        if std::mem::replace(&mut run.finished, true) {
            return;
        }
        for i in 0..run.attempts.len() {
            self.close_attempt(run, i).await;
        }
        if run.calls().next().is_some() {
            let (cost, status) = (run.cost_micro(), run.cost_status());
            run.event(
                "settled",
                format!("Usage recorded: ${}", usd(cost)),
                "ok",
                json!({"cost_micro": cost, "cost_status": status}),
            );
        }
        if run.latency_ms.is_none() {
            run.latency_ms = Some(run.now_ms());
        }
        run.provider_wait_ms = run.calls().map(|a| a.latency_ms + a.backoff_ms).sum();
        let used = run.tokens();
        if run.limit.as_ref().is_some_and(|l| l.denied.is_none()) {
            let estimated = run.input_estimate + run.image_estimate + run.max_tokens;
            let looked = run.lookup.as_ref().filter(|a| a.cost_status != "none");
            let looked = looked.and_then(|a| a.usage).map_or(0, |u| u.input_tokens);
            let actual = used.input_tokens + used.output_tokens + looked;
            let _ = self.store.limit_reconcile(&run.buckets, estimated, actual).await;
        }
        // An answer cut short of the requested format is not worth repeating.
        let broken = run.body.response_format.is_some()
            && match run.finish_reason.as_deref() {
                Some("stop") => !super::is_json(&run.text),
                Some("tool_calls") | None => false,
                Some(_) => true,
            };
        let private = run.tool_calls.iter().any(|c| !c.reasoning.is_empty());
        // The answer to another question. Those who did not ask for such would get it from here.
        let borrowed = run.semantic.as_ref().is_some_and(|s| s.status == "hit");
        if let Some(digest) = &run.cache_digest
            && run.status == "success"
            && run.cache_status == "miss"
            && !broken
            && !private
            && !borrowed
        {
            let value = CachedResponse {
                text: run.text.clone(),
                finish_reason: run.finish_reason.clone().unwrap_or_else(|| "stop".into()),
                provider: run.provider.clone().unwrap_or_default(),
                model: run.model.clone().unwrap_or_default(),
                input_tokens: used.input_tokens,
                output_tokens: used.output_tokens,
                cost_micro: run.attempts.last().map_or(0, |a| a.cost_micro),
                tool_calls: run.tool_calls.clone(),
            };
            let ttl = run.config.cache_ttl_seconds;
            let _ = self.store.cache_put(run.config.team_id, digest, &value, ttl).await;
        }
        self.remember(run).await;
        // What reached a provider or is stored already is always written. The rest is capped.
        if (!run.attempts.is_empty()
            || run.persisted
            || run.status == "success"
            || self.may_log_rejection(run.config.team_id))
            && let Err(e) = db::bounded(self.persist(run)).await
        {
            tracing::error!(error = %e, request_id = %run.id, "request record could not be written");
        }
        self.observe(run);
    }

    /// Rejections are cheap to send, so storing each one would let a flood reach PostgreSQL.
    /// Beyond this cap per replica they are only counted in metrics.
    fn may_log_rejection(&self, team: Uuid) -> bool {
        let second = Utc::now().timestamp();
        let mut seen = self.rejections.lock().expect("no panics hold this lock");
        if seen.0 != second {
            seen.0 = second;
            seen.1.clear();
        }
        let count = seen.1.entry(team).or_insert(0);
        *count += 1;
        *count <= REJECTION_LOGS_PER_SECOND
    }

    async fn persist(&self, run: &Run) -> Result<(), sqlx::Error> {
        let mut tx = self.db.begin().await?;
        self.save_request(&mut tx, run).await?;
        for a in run.calls() {
            let usage = a.usage.unwrap_or_default();
            sqlx::query(
                "INSERT INTO provider_attempts (id, request_id, team_id, provider_id, attempt_no,
                     provider, model, status, error_class, error_message, http_status, is_fallback,
                     is_probe, started_ms, latency_ms, ttft_ms, backoff_ms, input_tokens,
                     output_tokens, cost_micro, cost_status, created_at, cached_input_tokens,
                     upstream_provider)
                 VALUES ($1, $2, $3, (SELECT id FROM providers WHERE id = $4), $5, $6, $7, $8, $9,
                     $10, $11, $12, $13, $14, $15, $16, $17, $18, $19, $20, $21, $22, $23,
                     $24)",
            )
            .bind(Uuid::new_v4())
            .bind(run.id)
            .bind(run.config.team_id)
            .bind(a.model.provider.id)
            .bind(a.no)
            .bind(&a.model.provider.slug)
            .bind(&a.model.upstream_id)
            .bind(a.status)
            .bind(a.error.as_ref().map(|e| e.kind.name()))
            .bind(a.error.as_ref().map(|e| clean(&e.message)))
            .bind(a.error.as_ref().and_then(|e| e.status).map(i32::from))
            .bind(a.is_fallback)
            .bind(a.permit.is_probe)
            .bind(round(a.started_ms, 2))
            .bind(round(a.latency_ms, 2))
            .bind(a.ttft_ms)
            .bind(a.backoff_ms)
            .bind(small(usage.input_tokens))
            .bind(small(usage.output_tokens))
            .bind(a.cost_micro)
            .bind(a.cost_status)
            .bind(a.started_at)
            .bind(small(usage.cached_tokens))
            .bind(a.upstream.as_deref().map(clean))
            .execute(&mut *tx)
            .await?;
        }
        tx.commit().await
    }

    /// Writes the request's record, first when an attempt is reserved and again at the end.
    pub(super) async fn save_request(
        &self,
        db: &mut PgConnection,
        run: &Run,
    ) -> Result<(), sqlx::Error> {
        let (body, used) = (&run.body, run.tokens());
        let done = run.status != "in_progress";
        let overhead =
            run.latency_ms.filter(|_| done).map(|ms| (ms - run.provider_wait_ms).max(0.0));
        // Of a large policy the decision is most of the record, so it is not written twice.
        let keep_routing = run.persisted && !run.decision_changed;
        let decision = run.decision.as_ref().filter(|_| !keep_routing);
        let mut routing = decision.map_or_else(|| json!({}), |d| d.as_json());
        let mut timeline = Value::Array(run.timeline.clone());
        clean_json(&mut routing);
        clean_json(&mut timeline);
        let params = params(run);
        let content = (run.config.log_content && done && !run.withheld).then(|| {
            let mut content = content(run);
            clean_json(&mut content);
            content
        });
        sqlx::query(
            "INSERT INTO gateway_requests (id, team_id, api_key_id, user_id, source, simulated,
                 requested_model, strategy, provider, model, status, http_status, error_code,
                 error_message, stream, input_tokens, output_tokens, cost_micro, cost_status,
                 saved_micro, latency_ms, ttft_ms, overhead_ms, attempt_count, fallback_count,
                 cache_status, finish_reason, routing, timeline, params, content, trace_id,
                 created_at, completed_at, session_id, project, end_user,
                 prompt_id, prompt_version, prompt_label, prompt_split, guardrails,
                 semantic_status, semantic_reason, semantic_cache_id, semantic_similarity,
                 semantic_saved_micro, semantic_agreed)
             VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17,
                 $18, $19, $20, $21, $22, $23, $24, $25, $26, $27, $28, $29, $30, $31, $32, $33, $34,
                 $36, $37, $38, $39, $40, $41, $42, $43,
                 $44, $45, $46, $47, $48, $49)
             ON CONFLICT (id) DO UPDATE SET simulated = excluded.simulated,
                 strategy = excluded.strategy,
                 provider = excluded.provider, model = excluded.model, status = excluded.status,
                 http_status = excluded.http_status, error_code = excluded.error_code,
                 error_message = excluded.error_message, input_tokens = excluded.input_tokens,
                 output_tokens = excluded.output_tokens, cost_micro = excluded.cost_micro,
                 cost_status = excluded.cost_status, latency_ms = excluded.latency_ms,
                 ttft_ms = excluded.ttft_ms, overhead_ms = excluded.overhead_ms,
                 attempt_count = excluded.attempt_count, fallback_count = excluded.fallback_count,
                 finish_reason = excluded.finish_reason,
                 routing = CASE WHEN $35 THEN gateway_requests.routing ELSE excluded.routing END,
                 timeline = excluded.timeline, params = excluded.params,
                 content = excluded.content, guardrails = excluded.guardrails,
                 completed_at = excluded.completed_at,
                 semantic_status = excluded.semantic_status,
                 semantic_reason = excluded.semantic_reason,
                 semantic_cache_id = excluded.semantic_cache_id,
                 semantic_similarity = excluded.semantic_similarity,
                 semantic_saved_micro = excluded.semantic_saved_micro,
                 semantic_agreed = excluded.semantic_agreed",
        )
        .bind(run.id)
        .bind(run.config.team_id)
        .bind(run.principal.api_key_id)
        .bind(run.principal.user_id)
        .bind(run.principal.source.name())
        .bind(run.is_simulated())
        .bind(clean(&body.model))
        .bind(run.decision.as_ref().map(|d| d.policy.strategy.clone()))
        .bind(&run.provider)
        .bind(&run.model)
        .bind(run.status)
        .bind(run.http_status.map(i32::from))
        .bind(run.error_code)
        .bind(run.error_message.as_deref().map(clean))
        .bind(body.stream)
        .bind(small(used.input_tokens))
        .bind(small(used.output_tokens))
        .bind(run.cost_micro())
        .bind(run.cost_status())
        .bind(run.saved_micro)
        .bind(run.latency_ms)
        .bind(run.ttft_ms)
        .bind(overhead)
        .bind(run.attempts.len() as i32)
        .bind(run.fallback_count() as i32)
        .bind(run.cache_status)
        .bind(&run.finish_reason)
        .bind(routing)
        .bind(timeline)
        .bind(params)
        .bind(content)
        .bind(&run.trace_id)
        .bind(run.created_at)
        .bind(done.then(Utc::now))
        .bind(keep_routing)
        .bind(&run.principal.labels.session)
        .bind(&run.principal.labels.project)
        .bind(&run.principal.labels.end_user)
        .bind(body.prompt.as_ref().map(|p| p.id))
        .bind(body.prompt.as_ref().map(|p| p.version))
        .bind(body.prompt.as_ref().and_then(|p| p.label.as_deref()))
        .bind(body.prompt.as_ref().and_then(|p| p.split))
        .bind((!run.guardrails.is_empty()).then(|| json!(run.guardrails)))
        .bind(run.semantic.as_ref().map(|s| s.status))
        .bind(run.semantic.as_ref().and_then(|s| s.reason))
        .bind(run.semantic.as_ref().and_then(|s| s.rules))
        .bind(run.semantic.as_ref().and_then(|s| s.similarity))
        .bind(run.semantic.as_ref().map_or(0, |s| s.saved_micro))
        .bind(run.semantic.as_ref().and_then(|s| s.agreed))
        .execute(db)
        .await?;
        Ok(())
    }

    fn observe(&self, run: &Run) {
        let latency_ms = run.latency_ms.unwrap_or(0.0);
        let source = run.principal.source.name();
        let stream = if run.body.stream { "true" } else { "false" };
        METRICS.requests.with_label_values(&[run.status, source, stream]).inc();
        let endpoint = match (&run.embeddings, run.body.endpoint) {
            (Some(_), _) => "embeddings",
            (None, Endpoint::Responses) => "responses",
            (None, Endpoint::Messages) => "messages",
            (None, Endpoint::Chat) => "chat",
        };
        let upstream = match run.attempts.last() {
            None => "none",
            Some(_) if run.embeddings.is_some() => "embeddings",
            Some(a) => a.wire.name(),
        };
        METRICS.api_requests.with_label_values(&[endpoint, upstream, run.status]).inc();
        if !run.images.is_empty() {
            METRICS.image_requests.with_label_values(&[endpoint, run.status]).inc();
        }
        if let Some(s) = &run.semantic {
            METRICS.semantic.with_label_values(&[s.status, s.reason.unwrap_or("none")]).inc();
        }
        METRICS.duration.with_label_values(&[run.status]).observe(latency_ms / 1000.0);
        if run.status == "success" {
            METRICS.overhead.observe((latency_ms - run.provider_wait_ms).max(0.0) / 1000.0);
        }
        let span = run.span.span();
        span.set_attribute(KeyValue::new("relay.status", run.status));
        span.set_attribute(KeyValue::new("relay.cost_micro", run.cost_micro()));
        if !matches!(run.status, "success" | "cancelled") {
            telemetry::fail(&run.span, run.error_code.unwrap_or(run.status));
        }
        span.end();
        let used = run.tokens();
        self.events.publish(
            run.config.team_id,
            &json!({
                "type": "request",
                "request_id": run.id,
                "created_at": run.created_at.to_rfc3339_opts(chrono::SecondsFormat::Micros, false),
                "requested_model": run.body.model,
                "provider": run.provider,
                "model": run.model,
                "status": run.status,
                "error_code": run.error_code,
                "latency_ms": round(latency_ms, 1),
                "cost_micro": run.cost_micro(),
                "tokens": used.input_tokens + used.output_tokens,
                "attempts": run.attempts.len(),
                "fallback_count": run.fallback_count(),
                "cache_status": run.cache_status,
                "simulated": run.is_simulated(),
                "source": source,
            }),
        );
        tracing::info!(
            request_id = %run.id,
            trace_id = run.trace_id.as_deref(),
            status = run.status,
            http_status = run.http_status,
            error_code = run.error_code,
            team_id = %run.config.team_id,
            provider = run.provider.as_deref(),
            model = run.model.as_deref(),
            latency_ms = round(latency_ms, 1),
            attempts = run.attempts.len(),
            fallbacks = run.fallback_count(),
            cost_micro = run.cost_micro(),
            cache = run.cache_status,
            "request completed"
        );
    }
}
