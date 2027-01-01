//! The semantic cache: may an answer to a similar question be used, and what did asking cost.
//!
//! The question is embedded by a provider, so a lookup is a billable call like any other. It is
//! attempt 0 of the request: reserved against the budgets, held to the deployment's circuit,
//! slots and quota, settled in the ledger once, and reconciled if this process dies. Whatever
//! goes wrong with it, the request itself goes on without it.

use std::{sync::Arc, time::Duration};

use chrono::Utc;
use opentelemetry::KeyValue;
use serde_json::{Value, json};
use tokio_util::sync::CancellationToken;
use uuid::Uuid;

use super::{
    Source, Stop,
    attempts::{cancelled, price_failure},
    run::{Attempt, Run},
    traits,
};
use crate::{
    app::App,
    messages::CacheUse,
    metrics::METRICS,
    providers::{EmbeddingCall, Wire},
    schema::Endpoint,
    semantic::{self, Entry, Found, Kept, Mode, Reason, Rules},
    snapshot::{Model, Policy},
    state::{self, CachedResponse, Permit},
    telemetry,
};

/// What became of the lookup, for the record, the headers and the metrics.
pub struct Semantic {
    /// `bypass`, `skipped`, `miss`, `abstain`, `would_hit` or `hit`.
    pub status: &'static str,
    pub reason: Option<Reason>,
    pub rules: Option<Uuid>,
    pub similarity: Option<f64>,
    /// What generating the answer cost the first time.
    pub saved_micro: i64,
    /// In observe mode: whether the fresh answer has the words of the one that was found.
    pub agreed: Option<bool>,
    found_text: Option<String>,
    keep: Option<Keep>,
}

/// Where the answer to this question goes, if it gets a good one.
struct Keep {
    rules: Rules,
    partition: String,
    guard: [u8; 16],
    vector: Vec<f32>,
    /// See `semantic_entries`.
    since: String,
}

impl Semantic {
    fn without(status: &'static str, reason: Reason) -> Self {
        Self {
            status,
            reason: Some(reason),
            rules: None,
            similarity: None,
            saved_micro: 0,
            agreed: None,
            found_text: None,
            keep: None,
        }
    }
}

/// The question, if this is the kind of request whose answers may be shared at all.
fn question(run: &Run) -> Result<&str, Reason> {
    let body = &run.body;
    if body.cache == "bypass" {
        return Err("bypassed_by_request");
    }
    if body.endpoint != Endpoint::Chat || run.embeddings.is_some() {
        return Err("other_endpoint");
    }
    if body.stream {
        return Err("streaming");
    }
    if body.temperature != Some(0.0) {
        return Err("not_deterministic");
    }
    if !body.extras().is_empty() {
        return Err("tools_or_format");
    }
    if run.principal.labels.session.is_some() {
        return Err("session");
    }
    if body.prompt.as_ref().is_some_and(|p| p.split.is_some()) {
        return Err("experiment");
    }
    if !run.guardrails.is_empty() || run.withheld {
        return Err("guardrail_finding");
    }
    let Some((last, before)) = body.messages.split_last() else { return Err("not_single_turn") };
    let plain = |m: &crate::schema::Message| {
        m.parts.is_empty() && m.tool_calls.is_empty() && m.tool_call_id.is_none()
    };
    let instructions = before.iter().all(|m| matches!(m.role, "system" | "developer") && plain(m));
    if last.role != "user" || !instructions {
        return Err("not_single_turn");
    }
    if !plain(last) || !run.images.is_empty() {
        return Err("not_plain_text");
    }
    Ok(&last.text)
}

/// Whose answers this caller may be given, as the administrator chose. A project or an end
/// user that a header names makes the circle smaller, never larger.
fn circle(run: &Run, rules: &Rules) -> Result<Value, Reason> {
    let who = &run.principal;
    let owner = match rules.scope.as_str() {
        "team" => json!("team"),
        "project" => json!({"project": who.project.as_ref().ok_or("key_without_project")?}),
        _ => json!({"key": who.api_key_id, "user": who.user_id}),
    };
    // A key that may use less must not be able to put an answer before one that may use more.
    let mut allowed = who.allowed_models.clone();
    allowed.sort_unstable();
    Ok(json!([owner, who.labels.project, who.labels.end_user, allowed, who.source.name()]))
}

impl App {
    /// An answer to serve, or None to go on. What was found is in `run.semantic` either way.
    pub(super) async fn similar(
        &self,
        run: &mut Run,
        policy: &Policy,
        gone: &CancellationToken,
    ) -> Result<Option<CachedResponse>, Stop> {
        if !run.body.semantic_cache {
            return Ok(None);
        }
        let span = telemetry::child(&run.span, "semantic_cache.lookup", vec![]);
        let looked = self.look(run, policy, gone).await;
        let (found, hit) = match looked {
            Ok(found) => found,
            Err(Stop::ClientGone) => {
                run.semantic = Some(Semantic::without("skipped", "cancelled"));
                return Err(Stop::ClientGone);
            }
            Err(refused) => return Err(refused),
        };
        span.set("relay.semantic_cache.status", found.status);
        if let Some(reason) = found.reason {
            span.set("relay.semantic_cache.reason", reason);
        }
        drop(span);
        let (status, message) = match found.status {
            "hit" => ("ok", "Semantic cache: answered with a stored answer".to_owned()),
            "would_hit" => ("ok", "Semantic cache: a stored answer matches; not used".into()),
            other => {
                let why = found.reason.unwrap_or("").replace('_', " ");
                ("ok", format!("Semantic cache {other}: {why}"))
            }
        };
        run.event(
            "semantic_cache",
            message,
            status,
            json!({
                "result": found.status, "reason": found.reason,
                "similarity": found.similarity.map(|s| crate::routing::round(s, 4)),
                "threshold": found.keep.as_ref().map(|k| k.rules.threshold),
            }),
        );
        run.semantic = Some(found);
        Ok(hit)
    }

    async fn look(
        &self,
        run: &mut Run,
        policy: &Policy,
        gone: &CancellationToken,
    ) -> Result<(Semantic, Option<CachedResponse>), Stop> {
        let without = |status, reason| Ok((Semantic::without(status, reason), None));
        if !self.settings.semantic_cache {
            return without("bypass", "off_for_this_gateway");
        }
        let config = run.config.clone();
        if config.is_lab || run.principal.source == Source::Lab {
            return without("bypass", "lab");
        }
        let Some(rules) = config.semantic.iter().find(|r| r.alias == run.body.model) else {
            return without("bypass", "not_enabled_for_model");
        };
        let (features, words) = match question(run) {
            Err(reason) => return without("bypass", reason),
            Ok(text) => match semantic::features(text, &rules.protected_terms) {
                Err(reason) => return without("bypass", reason),
                Ok(mut found) => {
                    // Without the subject words most matches were wrong, so that is for
                    // observing only, whatever the settings say.
                    if rules.same_subject || rules.mode() == Mode::Serve {
                        found.extend(semantic::subject(text));
                    }
                    (found, text.to_owned())
                }
            },
        };
        let circle = match circle(run, rules) {
            Err(reason) => return without("bypass", reason),
            Ok(circle) => circle,
        };
        let named = |mut s: Semantic| {
            s.rules = Some(rules.id);
            (s, None)
        };
        let Some(model) = config.models.iter().find(|m| m.id == rules.embedding_model_id).cloned()
        else {
            return Ok(named(Semantic::without("skipped", "embedding_model_unavailable")));
        };
        if !model.enabled || !model.provider.enabled || model.kind != "embedding" {
            return Ok(named(Semantic::without("skipped", "embedding_model_unavailable")));
        }
        if (config.local_only || policy.local_only) && !model.provider.is_local {
            return Ok(named(Semantic::without("skipped", "embedding_model_not_local")));
        }
        let vector = match self.embed_question(run, &model, words, policy, rules, gone).await? {
            Ok(vector) => vector,
            Err(reason) => return Ok(named(Semantic::without("skipped", reason))),
        };

        let body = &run.body;
        let system: Vec<_> =
            body.messages.iter().rev().skip(1).map(|m| json!([m.role, m.text])).collect();
        // Any change to the team's models, prices, policies, guardrails, prompts or keys makes a
        // new version, and with it an empty partition.
        let partition = json!([
            1,
            config.team_id,
            config.version,
            rules.id,
            circle,
            body.model,
            body.strategy,
            system,
            body.prompt.as_ref().map(|p| (p.id, p.version)),
            run.max_tokens,
            body.stop,
            body.effort,
            model.id,
            model.wire_id(),
            vector.len(),
        ]);
        let partition =
            hex::encode(&self.secrets.keyed("semantic_partition", &partition.to_string())[..16]);
        let guard = self.secrets.keyed(&partition, &json!(features).to_string());
        let guard: [u8; 16] = guard[..16].try_into().expect("a digest has 32 bytes");

        let Ok((entries, since)) = self.store.semantic_entries(rules.id, &partition, run.t0).await
        else {
            return Ok(named(Semantic::without("skipped", "store_unavailable")));
        };
        METRICS.semantic_candidates.observe(entries.len() as f64);
        let now = Utc::now().timestamp_millis();
        let found = semantic::pick(&entries, &vector, &guard, rules.threshold, rules.margin, now);
        let keep = since.map(|since| Keep {
            rules: rules.clone(),
            partition: partition.clone(),
            guard,
            vector,
            since,
        });
        let result = |status, reason, similarity, keep| Semantic {
            rules: Some(rules.id),
            similarity,
            keep,
            reason,
            ..Semantic::without(status, "")
        };
        let (id, similarity) = match found {
            Found::Miss { reason, similarity } => {
                return Ok((result("miss", Some(reason), similarity, keep), None));
            }
            Found::Abstain { reason, similarity } => {
                // A third answer to a question that has two would settle nothing.
                let keep = keep.filter(|_| reason != "ambiguous");
                return Ok((result("abstain", Some(reason), Some(similarity), keep), None));
            }
            Found::Match { id, similarity } => (id, Some(similarity)),
        };
        let Ok(Some(kept)) = self.store.semantic_answer(&partition, &id).await else {
            return Ok((result("miss", Some("nothing_stored"), similarity, keep), None));
        };
        // The model that wrote it has to be one that this request could be sent to right now.
        let traits = traits(run, &[]);
        let decision = self.decide(&config, policy.clone(), &traits, false).await;
        if !decision.ranked.iter().any(|c| c.model.id == kept.model_id) {
            return Ok((result("abstain", Some("model_not_eligible_now"), similarity, None), None));
        }
        let serve = rules.mode() == Mode::Serve;
        let status = if serve { "hit" } else { "would_hit" };
        let mut found = result(status, None, similarity, None);
        found.saved_micro = kept.cost_micro;
        if !serve {
            found.found_text = Some(kept.text);
            return Ok((found, None));
        }
        let hit = CachedResponse {
            text: kept.text,
            finish_reason: "stop".into(),
            provider: kept.provider,
            model: kept.model,
            input_tokens: kept.input_tokens,
            output_tokens: kept.output_tokens,
            cost_micro: kept.cost_micro,
            tool_calls: vec![],
        };
        Ok((found, Some(hit)))
    }

    /// The billable part. The inner error says why there is no vector; the request goes on.
    async fn embed_question(
        &self,
        run: &mut Run,
        model: &Arc<Model>,
        text: String,
        policy: &Policy,
        rules: &Rules,
        gone: &CancellationToken,
    ) -> Result<Result<Vec<f32>, Reason>, Stop> {
        let Some(price) = model.price else { return Ok(Err("embedding_price_unknown")) };
        let provider = &model.provider;
        let tokens = crate::money::estimate_text(&text);
        let estimate = price.cost(tokens, 0, CacheUse::None);
        let remaining = f64::from(policy.deadline_ms) - run.now_ms();
        let patience = f64::from(rules.deadline_ms).min(remaining / 2.0);
        if patience < 1.0 {
            return Ok(Err("no_time_left"));
        }
        let lease = (remaining + self.settings.max_deadline_ms) as i64;
        // Unlike the request itself, an optional call is not made when it cannot be counted.
        let Ok(mut permit) = self.store.breaker_acquire(provider, patience as i64 + 5000).await
        else {
            return Ok(Err("store_unavailable"));
        };
        if let Some(moved) = permit.transition.take() {
            self.breaker_moved(run, model, &moved, "Open period elapsed");
        }
        if !permit.allowed {
            return Ok(Err("embedding_circuit_open"));
        }
        let slot = match self.store.slot_acquire(provider, lease).await {
            Ok(Some(token)) => token,
            other => {
                self.record_breaker(run, model, &permit, "neutral", "").await;
                return Ok(Err(if other.is_ok() {
                    "embedding_at_limit"
                } else {
                    "store_unavailable"
                }));
            }
        };
        let quota = state::deployment_buckets(provider);
        let refused = match self.store.limit_acquire(&quota, tokens).await {
            Ok(found) if found.denied.is_none() => None,
            Ok(_) => Some("embedding_quota_used_up"),
            Err(_) => Some("store_unavailable"),
        };
        if let Some(reason) = refused {
            self.free(run, model, &permit, Some(&slot), "neutral", "").await;
            return Ok(Err(reason));
        }
        let started_at = Utc::now();
        match self.reserve(run, 0, estimate, started_at, remaining).await {
            Ok(None) => {}
            refused => {
                let _ = self.store.limit_reconcile(&quota, tokens, 0).await;
                self.free(run, model, &permit, Some(&slot), "neutral", "").await;
                return match refused {
                    Ok(_) => Ok(Err("budget_exceeded")),
                    // The request could not be recorded either.
                    Err(e) => Err(Stop::Refused(e)),
                };
            }
        }
        let span = telemetry::child(
            &run.span,
            "provider.attempt",
            vec![
                KeyValue::new("relay.provider", provider.slug.clone()),
                KeyValue::new("relay.model", model.upstream_id.clone()),
                KeyValue::new("relay.purpose", "semantic_cache"),
            ],
        );
        debug_assert!(run.attempts.is_empty());
        run.simulated |= provider.kind == "mock";
        let lookup = Attempt::lookup(
            model.clone(),
            permit,
            slot,
            quota,
            tokens,
            span,
            started_at,
            run.now_ms(),
            estimate,
        );
        // The first and only one for the moment, so it is priced and closed like the others.
        run.attempts.push(lookup);
        let call = EmbeddingCall {
            model: model.wire_id().to_owned(),
            inputs: vec![text],
            dimensions: None,
        };
        let done = match self.context(run, provider) {
            Err(e) => Some(Err(e)),
            Ok(context) => {
                let wait = Duration::from_secs_f64(patience / 1000.0);
                tokio::select! {
                    done = tokio::time::timeout(wait, self.providers.embed(&call, &context)) => done.ok(),
                    () = gone.cancelled() => None,
                }
            }
        };
        let result = match done {
            // Given up by us, which says nothing about the provider's health.
            None => {
                cancelled(run, 0);
                Err("embedding_too_slow")
            }
            Some(Err(error)) => {
                let now = run.now_ms();
                let attempt = &mut run.attempts[0];
                attempt.status = "failed";
                attempt.latency_ms = now - attempt.started_ms;
                attempt.error = Some(error);
                price_failure(run, 0);
                Err("embedding_failed")
            }
            Some(Ok(answer)) => {
                let now = run.now_ms();
                let attempt = &mut run.attempts[0];
                attempt.status = "success";
                attempt.latency_ms = now - attempt.started_ms;
                let exact = answer.usage.is_some() && !price.is_maximum;
                let usage = answer.usage.unwrap_or(crate::providers::Usage {
                    input_tokens: tokens,
                    ..Default::default()
                });
                attempt.cost_status = if exact { "metered" } else { "estimated" };
                attempt.cost_micro = price.charge(&usage);
                attempt.usage = Some(usage);
                let vector = answer.vectors.first().and_then(|v| semantic::normalized(v));
                vector.ok_or("embedding_unusable")
            }
        };
        self.close_attempt(run, 0).await;
        run.lookup = run.attempts.pop();
        run.decision_changed = true; // the record was made before there was one
        let took = run.lookup.as_ref().map_or(0.0, |a| a.latency_ms);
        METRICS.semantic_lookup.observe(took / 1000.0);
        if gone.is_cancelled() {
            return Err(Stop::ClientGone);
        }
        Ok(result)
    }

    /// Keeps a finished answer, if it is one that may be given again.
    pub(super) async fn remember(&self, run: &mut Run) {
        let whole = run.status == "success"
            && run.finish_reason.as_deref() == Some("stop")
            && !run.text.trim().is_empty()
            && run.tool_calls.is_empty()
            && run.guardrails.is_empty()
            && !run.withheld;
        let used = run.tokens();
        let Some(semantic) = run.semantic.as_mut() else { return };
        if let Some(text) = semantic.found_text.take().filter(|_| run.status == "success") {
            semantic.agreed = Some(semantic::alike(&text, &run.text));
        }
        let (Some(keep), Some(last), true) = (semantic.keep.take(), run.attempts.last(), whole)
        else {
            return;
        };
        let answer = Kept {
            text: run.text.clone(),
            provider: last.model.provider.slug.clone(),
            model: last.model.upstream_id.clone(),
            model_id: last.model.id,
            input_tokens: used.input_tokens,
            output_tokens: used.output_tokens,
            cost_micro: last.cost_micro,
        };
        let ttl_ms = i64::from(keep.rules.ttl_seconds) * 1000;
        let digest = self.secrets.keyed(&keep.partition, &answer.text);
        let entry = Entry {
            id: run.id.simple().to_string(),
            guard: keep.guard,
            answer: digest[..16].try_into().expect("a digest has 32 bytes"),
            expires_ms: Utc::now().timestamp_millis() + ttl_ms,
            vector: semantic::packed(&keep.vector),
        };
        let who = &run.principal;
        let or_none = |v: &Option<String>| v.clone().unwrap_or_default();
        let owner = [
            keep.rules.id.to_string(),
            who.api_key_id.map(|k| k.to_string()).unwrap_or_default(),
            or_none(&who.labels.project),
            or_none(&who.labels.end_user),
        ]
        .join("|");
        let most = (keep.rules.max_entries, self.settings.semantic_cache_max_bytes);
        let stored = self.store.semantic_put(
            &owner,
            &keep.partition,
            &entry,
            &answer,
            ttl_ms,
            most,
            &keep.since,
        );
        let result = stored.await.unwrap_or("failed");
        METRICS.semantic_stored.with_label_values(&[result]).inc();
    }
}

impl Attempt {
    /// The call that embeds a question: number 0, before those that answer it.
    #[allow(clippy::too_many_arguments)]
    fn lookup(
        model: Arc<Model>,
        permit: Permit,
        slot: String,
        quota: Vec<state::Bucket>,
        tokens: i64,
        span: telemetry::SpanGuard,
        started_at: chrono::DateTime<Utc>,
        started_ms: f64,
        reserved_micro: i64,
    ) -> Self {
        Self {
            no: 0,
            candidate: usize::MAX,
            model,
            wire: Wire::Chat,
            input_estimate: tokens,
            permit,
            slot: Some(slot),
            quota,
            quota_tokens: tokens,
            span: Some(span),
            started_at,
            started_ms,
            reserved_micro,
            is_fallback: false,
            backoff_ms: 0.0,
            latency_ms: 0.0,
            ttft_ms: None,
            status: "running",
            error: None,
            usage: None,
            text: String::new(),
            hidden: 0,
            calls: std::collections::BTreeMap::new(),
            upstream: None,
            cost_micro: 0,
            cost_status: "none",
            closed: false,
        }
    }
}
