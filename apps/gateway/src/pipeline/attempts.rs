//! Attempts, retries and fallback.

use std::{sync::Arc, time::Duration};

use chrono::{DateTime, TimeDelta, Utc};
use opentelemetry::KeyValue;
use serde_json::{Value, json};
use tokio_util::sync::CancellationToken;
use uuid::Uuid;

use super::{
    Outcome, Run, Source, Stop,
    run::{Attempt, generated},
    shapes::attempt_summary,
    stream::{self, Opened},
};
use crate::{
    app::App,
    budgets::{self, Hold, ReserveError},
    config::FaultScope,
    db,
    error::RelayError,
    messages::CacheUse,
    metrics::{METRICS, provider_label},
    money::usd,
    providers::{
        CallContext, ChatMessage, Completion, EmbeddingCall, Embeddings, ErrorClass, ProviderError,
        ProviderRequest, ToolCall, Wire,
    },
    routing::Candidate,
    schema::{Endpoint, Message},
    snapshot::{Budget, Model, Policy, Provider},
    state::{self, Permit},
    telemetry,
};

pub(super) struct Exceeded {
    budget: Budget,
    committed_micro: i64,
    needed_micro: i64,
}

enum Begun {
    Started,
    /// Circuit open or provider saturated: try the next candidate.
    Skipped,
    /// Its quota for this minute is used up, and when there is room again if that helps.
    OverQuota(Option<i64>),
    OverBudget(Exceeded),
}

enum Answer {
    Complete(Completion),
    Embedded(Embeddings),
    Streaming(stream::Started),
}

enum CallError {
    Provider(ProviderError),
    ClientGone,
}

/// What routing worked out for one candidate.
#[derive(Clone, Copy)]
struct Plan {
    estimated_micro: i64,
    wire: Wire,
    image_tokens: i64,
}

impl Plan {
    fn of(c: &Candidate) -> Self {
        Self { estimated_micro: c.estimated_micro, wire: c.wire, image_tokens: c.image_tokens }
    }
}

fn ms(value: f64) -> Duration {
    Duration::from_secs_f64(value.max(0.0) / 1000.0)
}

fn millis(value: f64) -> TimeDelta {
    TimeDelta::milliseconds(value as i64)
}

impl App {
    /// Tries candidates in order. On success the winning attempt is the last in `run.attempts`.
    pub(super) async fn attempts(
        &self,
        run: &mut Run,
        gone: &CancellationToken,
    ) -> Result<Outcome, Stop> {
        let (policy, candidates) = {
            let decision = run.decision.as_ref().expect("routing ran before attempts");
            let candidates: Vec<_> =
                decision.ranked.iter().map(|c| (c.model.clone(), Plan::of(c))).collect();
            (decision.policy.clone(), candidates)
        };
        let budget_ms = f64::from(policy.deadline_ms).min(self.settings.max_deadline_ms);
        let mut last: Option<ProviderError> = None;
        let mut over_budget: Option<Exceeded> = None;
        let mut over_quota: Vec<Option<i64>> = vec![];
        let mut used_candidates = 0;

        for (index, (model, plan)) in candidates.into_iter().enumerate() {
            if used_candidates > policy.max_fallbacks {
                run.event("fallback", "Fallback limit reached", "error", Value::Null);
                break;
            }
            let (mut retries, mut backoff_ms) = (0, 0.0);
            loop {
                if gone.is_cancelled() {
                    return Err(Stop::ClientGone);
                }
                let remaining_ms = budget_ms - run.now_ms();
                if remaining_ms <= 0.0 {
                    return Err(deadline(run, &policy).into());
                }
                let reason = last.as_ref().map(|e| e.kind.name());
                let begun = self
                    .begin(run, index, &model, plan, &policy, remaining_ms, backoff_ms, reason)
                    .await?;
                match begun {
                    Begun::Started => {}
                    Begun::Skipped => break,
                    Begun::OverQuota(wait) => {
                        over_quota.push(wait);
                        break;
                    }
                    Begun::OverBudget(exceeded) => {
                        budget_blocked(run, index, &exceeded);
                        over_budget = Some(exceeded);
                        break;
                    }
                }
                if retries == 0 {
                    used_candidates += 1;
                }
                let i = run.attempts.len() - 1;
                let error = match self.call(run, &model, &policy, remaining_ms, gone).await {
                    Ok(Answer::Complete(done)) => {
                        if run.body.endpoint != Endpoint::Chat && done.raw.is_none() {
                            run.steps = done.steps();
                        }
                        run.raw = done.raw;
                        run.attempts[i].upstream = done.upstream;
                        succeed(run, i, done.text, done.finish_reason, done.usage, done.tool_calls);
                        let took = crate::routing::round(run.attempts[i].latency_ms, 1);
                        run.event(
                            "response",
                            format!("Response received from {}", model.provider.slug),
                            "ok",
                            json!({
                                "provider": model.provider.slug, "attempt": i + 1,
                                "took_ms": took, "upstream": run.attempts[i].upstream,
                            }),
                        );
                        return Ok(Outcome::Complete);
                    }
                    Ok(Answer::Embedded(done)) => {
                        succeed(run, i, String::new(), "stop", done.usage, vec![]);
                        run.finish_reason = None;
                        run.vectors = done.vectors;
                        let took = crate::routing::round(run.attempts[i].latency_ms, 1);
                        run.event(
                            "response",
                            format!("Embeddings received from {}", model.provider.slug),
                            "ok",
                            json!({"provider": model.provider.slug, "attempt": i + 1, "took_ms": took}),
                        );
                        return Ok(Outcome::Complete);
                    }
                    Ok(Answer::Streaming(started)) => {
                        return Ok(Outcome::Streaming(Box::new(Opened { attempt: i, started })));
                    }
                    Err(CallError::ClientGone) => {
                        cancelled(run, i);
                        return Err(Stop::ClientGone);
                    }
                    Err(CallError::Provider(error)) => error,
                };
                self.attempt_failed(run, i, error.clone()).await;
                last = Some(error.clone());

                let allowed =
                    model.provider.max_retries.unwrap_or(i32::MAX).min(policy.max_retries);
                if !error.can_retry_same() || retries >= allowed {
                    break;
                }
                let Some(delay) = self.backoff_ms(retries, &error) else {
                    run.event(
                        "retry",
                        "Provider asked for a longer wait than allowed",
                        "warn",
                        json!({"retry_after_s": error.retry_after}),
                    );
                    break;
                };
                if delay >= budget_ms - run.now_ms() {
                    break;
                }
                if !self.store.spend_retry(run.config.team_id).await.unwrap_or(false) {
                    run.event("retry", "Retry budget exhausted; not retrying", "warn", Value::Null);
                    break;
                }
                let slug = &model.provider.slug;
                METRICS.retries.with_label_values(&[provider_label(slug), error.kind.name()]).inc();
                run.event(
                    "retry",
                    format!("Retrying {} in {delay:.0}ms", model.reference),
                    "warn",
                    json!({"provider": slug, "delay_ms": delay.round() as i64}),
                );
                let span = telemetry::child(
                    &run.span,
                    "retry.backoff",
                    vec![KeyValue::new("delay_ms", delay)],
                );
                tokio::select! {
                    () = tokio::time::sleep(ms(delay)) => {}
                    () = gone.cancelled() => return Err(Stop::ClientGone),
                }
                drop(span);
                backoff_ms = delay;
                retries += 1;
            }
            if last.as_ref().is_some_and(|e| !e.can_fall_back(policy.fallback_on_timeout)) {
                break;
            }
        }
        Err(exhausted(run, last.as_ref(), over_budget.as_ref(), &over_quota).into())
    }

    /// Full-jitter exponential delay; None when the provider asks for too long a wait.
    fn backoff_ms(&self, retry: i32, error: &ProviderError) -> Option<f64> {
        let s = &self.settings;
        let ceiling = s.retry_cap_ms.min(s.retry_base_ms * 2f64.powi(retry));
        let jittered = if ceiling > 0.0 { rand::random_range(0.0..=ceiling) } else { 0.0 };
        match error.retry_after.map(|s| s * 1000.0) {
            None => Some(jittered),
            Some(asked) if asked > s.retry_after_max_ms => None,
            Some(asked) => Some(asked + jittered),
        }
    }

    /// Circuit check, concurrency slot and budget hold, in order of cost.
    #[allow(clippy::too_many_arguments)]
    async fn begin(
        &self,
        run: &mut Run,
        candidate: usize,
        model: &Arc<Model>,
        plan: Plan,
        policy: &Policy,
        remaining_ms: f64,
        backoff_ms: f64,
        reason: Option<&'static str>,
    ) -> Result<Begun, RelayError> {
        let estimate = plan.estimated_micro;
        let provider = &model.provider;
        let slug = provider.slug.as_str();
        let lease_ms = (remaining_ms + self.settings.max_deadline_ms) as i64;
        let limit = policy.attempt_timeout_ms.min(provider.timeout_ms);
        let probe_lease_ms = remaining_ms.min(f64::from(limit)) as i64 + 5000;

        let mut permit = Permit::unchecked();
        let mut slot = None;
        // An error here is possible only when quotas fail open; without shared state every
        // call is allowed.
        if let Ok(acquired) = self.store.breaker_acquire(provider, probe_lease_ms).await {
            permit = acquired;
            if let Some(moved) = permit.transition.take() {
                self.breaker_moved(run, model, &moved, "Open period elapsed");
            }
            if !permit.allowed {
                run.event(
                    "circuit",
                    format!("{slug} skipped: circuit {}", permit.state),
                    "warn",
                    json!({"provider": slug, "state": permit.state}),
                );
                return Ok(Begun::Skipped);
            }
            match self.store.slot_acquire(provider, lease_ms).await {
                Ok(Some(token)) => slot = Some(token),
                Ok(None) => {
                    self.record_breaker(run, model, &permit, "neutral", "").await;
                    run.event(
                        "concurrency",
                        format!("{slug} skipped: at its concurrency limit"),
                        "warn",
                        json!({"provider": slug}),
                    );
                    return Ok(Begun::Skipped);
                }
                Err(_) => permit = Permit::unchecked(),
            }
        }

        let quota = state::deployment_buckets(provider);
        let quota_tokens = run.input_estimate + plan.image_tokens + run.max_tokens;
        match self.store.limit_acquire(&quota, quota_tokens).await {
            Ok(found) => {
                if let Some((bucket, wait)) = found.denied {
                    self.free(run, model, &permit, slot.as_deref(), "neutral", "").await;
                    let metric = quota[bucket].metric;
                    METRICS.rate_limited.with_label_values(&["deployment"]).inc();
                    run.event(
                        "quota",
                        format!("{slug} skipped: its {metric} for this minute are used up"),
                        "warn",
                        json!({
                            "provider": slug, "metric": metric,
                            "limit_per_minute": quota[bucket].per_minute,
                        }),
                    );
                    return Ok(Begun::OverQuota((wait >= 0).then_some(wait)));
                }
            }
            Err(_) if self.settings.rate_limit_fail_open => {}
            Err(_) => {
                self.free(run, model, &permit, slot.as_deref(), "neutral", "").await;
                return Err(RelayError::unavailable(
                    "rate_limiter_unavailable",
                    "Quota state is unavailable, so the request was refused",
                ));
            }
        }

        let number = run.attempts.len() as i32 + 1;
        let started_at = Utc::now();
        let reserved = {
            let amount = KeyValue::new("amount_micro", estimate);
            let span = telemetry::child(&run.span, "budget.reserve", vec![amount]);
            let reserved = self.reserve(run, number, estimate, started_at, remaining_ms).await;
            match &reserved {
                Ok(None) => {}
                Ok(Some(_)) => span.fail("budget_exceeded"),
                Err(e) => span.fail(e.code),
            }
            reserved
        };
        match reserved {
            Ok(None) => {}
            other => {
                let _ = self.store.limit_reconcile(&quota, quota_tokens, 0).await;
                self.free(run, model, &permit, slot.as_deref(), "neutral", "").await;
                return other.map(|exceeded| Begun::OverBudget(exceeded.expect("matched above")));
            }
        }

        let previous = run.attempts.last().filter(|a| a.candidate != candidate);
        let previous = previous.map(|a| a.model.provider.slug.clone());
        let is_fallback = previous.is_some();
        if let Some(previous) = previous {
            METRICS
                .fallbacks
                .with_label_values(&[provider_label(&previous), provider_label(slug)])
                .inc();
            run.event(
                "fallback",
                format!("Falling back to {}", model.reference),
                "warn",
                json!({"provider": slug, "model": model.upstream_id, "reason": reason}),
            );
        }
        let is_probe = permit.is_probe;
        let span = telemetry::child(
            &run.span,
            "provider.attempt",
            vec![
                KeyValue::new("relay.provider", provider.slug.clone()),
                KeyValue::new("relay.model", model.upstream_id.clone()),
                KeyValue::new("relay.attempt", i64::from(number)),
                KeyValue::new("relay.fallback", is_fallback),
                KeyValue::new("relay.probe", is_probe),
            ],
        );
        run.attempts.push(Attempt {
            no: number,
            candidate,
            model: model.clone(),
            wire: plan.wire,
            input_estimate: run.input_estimate + plan.image_tokens,
            permit,
            slot,
            quota,
            quota_tokens,
            span: Some(span),
            started_at,
            started_ms: run.now_ms(),
            reserved_micro: estimate,
            is_fallback,
            backoff_ms,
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
        });
        run.simulated |= provider.kind == "mock";
        let verb = if is_probe { "Probing" } else { "Calling" };
        run.event(
            "attempt",
            format!("{verb} {} (attempt {number})", model.reference),
            "ok",
            json!({
                "provider": slug, "model": model.upstream_id, "attempt": number,
                "probe": is_probe.then_some(true),
                // Named only where it is not the endpoint's own.
                "upstream_api": (plan.wire.name() != run.body.endpoint.wire().name())
                    .then_some(plan.wire.name()),
            }),
        );
        Ok(Begun::Started)
    }

    /// Records the request and holds the attempt's maximum cost, in one short transaction that
    /// ends before the provider is called.
    pub(super) async fn reserve(
        &self,
        run: &mut Run,
        attempt_no: i32,
        amount_micro: i64,
        now: DateTime<Utc>,
        remaining_ms: f64,
    ) -> Result<Option<Exceeded>, RelayError> {
        let who = &run.principal;
        let mine = |b: &&Budget| b.covers(&who.quota_keys, who.labels.project.as_deref());
        let subject = |b: &Budget| match b.per_end_user {
            false => Some((b.clone(), String::new())),
            // Without an end user only people signed in to the dashboard get this far.
            true => Some((b.clone(), who.labels.end_user.clone()?)),
        };
        let chosen: Vec<_> = run.config.budgets.iter().filter(mine).filter_map(subject).collect();
        if run.persisted && chosen.is_empty() {
            return Ok(None);
        }
        // Outlasts the longest stream this gateway allows, so the reconciler never touches the
        // hold of a request that is still running.
        let grace =
            self.settings.max_deadline_ms + self.settings.reservation_grace_seconds * 1000.0;
        let hold = Hold {
            team_id: run.config.team_id,
            request_id: run.id,
            attempt_no,
            amount_micro,
            now,
            expires_at: now + millis(remaining_ms + grace),
        };
        let result = db::bounded(async {
            let mut tx = self.db.begin().await?;
            if !run.persisted {
                // Written first, so a crash leaves a visible record for reconciliation.
                self.save_request(&mut tx, run).await?;
            }
            match budgets::reserve(&mut tx, &chosen, &hold).await {
                Ok(()) => tx.commit().await.map(|()| None),
                Err(ReserveError::Database(e)) => Err(e),
                Err(ReserveError::Exceeded { budget, committed_micro, needed_micro }) => {
                    tx.rollback().await?;
                    Ok(Some(Exceeded { budget, committed_micro, needed_micro }))
                }
            }
        })
        .await;
        match result {
            Ok(None) => {}
            Ok(exceeded) => return Ok(exceeded),
            Err(e) => {
                // The commit may have gone through although its answer was lost. Nothing was
                // sent to the provider, so the hold must not be charged later.
                self.release_later(run.id, attempt_no);
                return Err(db::refuse(
                    &e,
                    "accounting_unavailable",
                    "Accounting store is unavailable",
                ));
            }
        }
        run.persisted = true;
        if !chosen.is_empty() {
            run.event(
                "budget",
                format!("Budget reserved: ${}", usd(amount_micro)),
                "ok",
                json!({"amount_micro": amount_micro}),
            );
        }
        Ok(None)
    }

    fn release_later(&self, request_id: Uuid, attempt_no: i32) {
        let pool = self.db.clone();
        self.tasks.spawn(async move {
            for wait in [1, 5, 15] {
                tokio::time::sleep(Duration::from_secs(wait)).await;
                let done = db::bounded(async {
                    let mut tx = pool.begin().await?;
                    budgets::release(&mut tx, request_id, attempt_no).await?;
                    tx.commit().await
                });
                if done.await.is_ok() {
                    return;
                }
            }
        });
    }

    /// The provider call itself. No database connection or transaction is held here.
    async fn call(
        &self,
        run: &Run,
        model: &Model,
        policy: &Policy,
        remaining_ms: f64,
        gone: &CancellationToken,
    ) -> Result<Answer, CallError> {
        let provider = &model.provider;
        let limit_ms =
            remaining_ms.min(f64::from(provider.timeout_ms.min(policy.attempt_timeout_ms)));
        let wire = run.attempts.last().map_or(Wire::Chat, |a| a.wire);
        let native = wire == Wire::Responses;
        let message = |m: &Message| ChatMessage {
            role: if m.role == "developer" && !native { "system" } else { m.role },
            content: m.text.clone(),
            parts: m.parts.clone(),
            tool_calls: m.tool_calls.clone(),
            tool_call_id: m.tool_call_id.clone(),
            reasoning: m.reasoning.clone(),
            phase: m.phase,
        };
        let messages: Vec<_> = if run.body.endpoint == Endpoint::Responses && !native {
            crate::responses::merged(run.body.messages.clone()).iter().map(message).collect()
        } else {
            run.body.messages.iter().map(message).collect()
        };
        let request = ProviderRequest {
            wire,
            effort: model
                .effort(run.body.effort, run.body.temperature.is_some())
                .filter(|_| native),
            instructions: run.body.instructions,
            loose_tools: run.body.endpoint == Endpoint::Chat,
            model: model.wire_id().to_owned(),
            messages,
            max_tokens: run.max_tokens,
            // Routing only lets the default (1) get this far for models that take no other.
            temperature: run.body.temperature.filter(|_| model.supports_temperature),
            stop: run.body.stop.clone(),
            tools: run.body.tools.clone(),
            tool_choice: run.body.tool_choice.clone(),
            parallel_tool_calls: run.body.parallel_tool_calls,
            response_format: run.body.response_format.clone(),
            max_price: model.price.map(|p| (p.input_micro, p.output_micro)),
            native: run.body.native.clone().filter(|_| wire == Wire::Messages),
        };
        let embedding = run.embeddings.as_ref().map(|found| EmbeddingCall {
            model: model.wire_id().to_owned(),
            inputs: found.inputs.clone(),
            dimensions: found.dimensions,
        });
        let context = self.context(run, provider).map_err(CallError::Provider)?;
        let work = async {
            if let Some(call) = &embedding {
                let done = self.providers.embed(call, &context).await;
                done.map(Answer::Embedded)
            } else if run.body.stream {
                let events = self.providers.stream(request, context);
                stream::open(events).await.map(Answer::Streaming)
            } else {
                self.providers.chat(&request, &context).await.map(Answer::Complete)
            }
        };
        tokio::select! {
            done = tokio::time::timeout(ms(limit_ms), work) => match done {
                Ok(result) => result.map_err(CallError::Provider),
                Err(_) => Err(CallError::Provider(ProviderError::ambiguous(
                    ErrorClass::Timeout,
                    format!("No response within {limit_ms:.0}ms"),
                ))),
            },
            () = gone.cancelled() => Err(CallError::ClientGone),
        }
    }

    /// Asks the provider to count, for as long as it is quick about it.
    pub(super) async fn provider_count(&self, run: &Run, model: &Model) -> Option<i64> {
        const PATIENCE: Duration = Duration::from_secs(5);
        let native = run.body.native.as_ref()?;
        let context = self.context(run, &model.provider).ok()?;
        let payload = native.payload(model.wire_id(), run.body.images().map(|i| &*i.data));
        let counted = self.providers.count_tokens(native, &payload, &context);
        tokio::time::timeout(PATIENCE, counted).await.ok()?.ok()
    }

    /// Where and how to reach a provider, with its credential.
    pub(super) fn context(
        &self,
        run: &Run,
        provider: &Provider,
    ) -> Result<CallContext, ProviderError> {
        let api_key = match provider.credential_ciphertext.as_deref() {
            None => None,
            Some(stored) => Some(self.secrets.decrypt(stored).ok_or_else(|| {
                ProviderError::new(
                    ErrorClass::InvalidCredentials,
                    "The stored credential cannot be decrypted with the current keys",
                )
            })?),
        };
        let Some(dialect) = provider.dialect.clone() else {
            return Err(ProviderError::new(
                ErrorClass::Unsupported,
                "This gateway does not know the provider's configuration",
            ));
        };
        Ok(CallContext {
            dialect,
            connect_timeout_ms: provider.connect_timeout_ms,
            provider_id: provider.id,
            slug: provider.slug.clone(),
            base_url: provider.base_url.clone(),
            api_key,
            faults: run.principal.source == Source::Lab
                || self.settings.mock_faults == FaultScope::All,
        })
    }

    pub(super) async fn attempt_failed(&self, run: &mut Run, i: usize, error: ProviderError) {
        let now = run.now_ms();
        let attempt = &mut run.attempts[i];
        attempt.status = "failed";
        attempt.latency_ms = now - attempt.started_ms;
        attempt.error = Some(error.clone());
        price_failure(run, i);
        let attempt = &run.attempts[i];
        if let Some(span) = &attempt.span {
            span.fail(error.kind.name());
            span.set("relay.error_class", error.kind.name());
        }
        let slug = attempt.model.provider.slug.clone();
        let data = json!({
            "provider": slug,
            "attempt": attempt.no,
            "error_class": error.kind.name(),
            "took_ms": crate::routing::round(attempt.latency_ms, 1),
            "charged_micro": (attempt.cost_micro != 0).then_some(attempt.cost_micro),
        });
        run.event("attempt_failed", format!("{slug} failed: {}", error.message), "error", data);
        self.close_attempt(run, i).await;
    }
}

/// Charges a failed attempt only if the provider may have billed it.
pub(super) fn price_failure(run: &mut Run, i: usize) {
    let cache = run.body.native.as_ref().map_or(CacheUse::None, |n| n.cache);
    let attempt = &mut run.attempts[i];
    let input_tokens = attempt.input_estimate;
    if attempt.error.as_ref().is_some_and(|e| !e.may_have_executed) {
        return;
    }
    // A stream may have said what the input was before it broke off.
    let known = attempt.usage.filter(|u| u.input_tokens > 0);
    let mut usage = known.unwrap_or(crate::providers::Usage { input_tokens, ..Default::default() });
    let received = attempt.received();
    if received.is_empty() && attempt.hidden == 0 {
        // Nothing arrived. Assume the most the attempt could have cost.
        attempt.cost_status = "unknown";
        attempt.cost_micro = attempt.reserved_micro;
    } else {
        // Interrupted mid-answer: we know what arrived, not what was generated.
        let said = (received.len() + attempt.hidden).div_ceil(2) as i64;
        usage.output_tokens = usage.output_tokens.max(said);
        attempt.cost_status = "estimated";
        let price = attempt.model.price;
        attempt.cost_micro = price.map_or(0, |p| match known {
            Some(_) => p.charge(&usage),
            None => p.cost(usage.input_tokens, usage.output_tokens, cache),
        });
    }
    attempt.usage = Some(usage);
}

pub(super) fn cancelled(run: &mut Run, i: usize) {
    let now = run.now_ms();
    let attempt = &mut run.attempts[i];
    attempt.status = "cancelled";
    attempt.latency_ms = now - attempt.started_ms;
    if let Some(span) = &attempt.span {
        span.fail("cancelled");
    }
    price_failure(run, i);
}

pub(super) fn succeed(
    run: &mut Run,
    i: usize,
    text: String,
    finish_reason: &str,
    usage: Option<crate::providers::Usage>,
    tool_calls: Vec<ToolCall>,
) {
    let now = run.now_ms();
    let attempt = &mut run.attempts[i];
    let input_estimate = attempt.input_estimate;
    attempt.status = "success";
    attempt.latency_ms = now - attempt.started_ms;
    // A charge is exact when both the tokens and the price are.
    let exact = usage.is_some_and(|u| {
        u.reported_micro.is_some() || !attempt.model.price.is_some_and(|p| p.is_maximum)
    });
    attempt.cost_status = if exact { "metered" } else { "estimated" };
    let usage = usage.unwrap_or_else(|| crate::providers::Usage {
        input_tokens: input_estimate,
        output_tokens: crate::money::estimate_text(&generated(&text, &tool_calls)),
        ..Default::default()
    });
    attempt.usage = Some(usage);
    attempt.cost_micro = attempt.model.price.map_or(0, |p| p.charge(&usage));
    run.provider = Some(attempt.model.provider.slug.clone());
    run.model = Some(attempt.model.upstream_id.clone());
    run.text = text;
    run.tool_calls = tool_calls;
    run.finish_reason = Some(finish_reason.to_owned());
    run.status = "success";
    run.http_status = Some(200);
}

fn budget_blocked(run: &mut Run, index: usize, e: &Exceeded) {
    METRICS.budget_rejections.with_label_values(&[e.budget.period.as_str()]).inc();
    let detail = format!(
        "Needs up to ${}; '{}' has ${} left",
        usd(e.needed_micro),
        e.budget.name,
        usd((e.budget.limit_micro - e.committed_micro).max(0)),
    );
    let Some(candidate) = run.decision.as_mut().and_then(|d| d.ranked.get_mut(index)) else {
        return;
    };
    candidate.excluded = Some("budget");
    run.decision_changed = run.persisted;
    candidate.detail.clone_from(&detail);
    let (reference, slug) = (candidate.model.reference.clone(), candidate.provider().to_owned());
    run.event(
        "budget",
        format!("{reference} skipped: {detail}"),
        "error",
        json!({"provider": slug}),
    );
}

fn deadline(run: &Run, policy: &Policy) -> RelayError {
    let limit = policy.deadline_ms;
    RelayError::new(
        504,
        "deadline_exceeded",
        format!("The request did not finish within its {limit}ms deadline"),
    )
    .kind("timeout_error")
    .details(json!({"attempts": attempt_summary(run)}))
}

fn exhausted(
    run: &Run,
    last: Option<&ProviderError>,
    over: Option<&Exceeded>,
    quota: &[Option<i64>],
) -> RelayError {
    let details = json!({"attempts": attempt_summary(run)});
    let Some(last) = last else {
        if over.is_none() && !quota.is_empty() {
            let message = "Every deployment that could serve this has used up its quota";
            let error = RelayError::new(429, "deployment_quota_exceeded", message)
                .kind("rate_limit_error")
                .details(details);
            // Without a wait the request is larger than any of the quotas.
            let Some(wait) = quota.iter().flatten().min() else { return error };
            return error.header("retry-after", ((wait + 999) / 1000).max(1).to_string());
        }
        let Some(e) = over else {
            return RelayError::new(
                503,
                "no_eligible_provider",
                "Every eligible provider is unavailable right now",
            )
            .kind("service_unavailable")
            .header("retry-after", "5")
            .details(details);
        };
        let b = &e.budget;
        let message = format!(
            "The {} budget '{}' cannot cover this request, which may cost up to ${}",
            b.period,
            b.name,
            usd(e.needed_micro)
        );
        return RelayError::new(402, "budget_exceeded", message).kind("budget_error").details(
            json!({
                "budget": b.name,
                "period": b.period,
                "limit_usd": usd(b.limit_micro),
                "committed_usd": usd(e.committed_micro),
                "requested_usd": usd(e.needed_micro),
            }),
        );
    };
    let (status, code, kind, message) = match last.kind {
        ErrorClass::ContentPolicy => {
            (400, "content_policy_violation", "invalid_request_error", last.message.clone())
        }
        ErrorClass::InvalidRequest => {
            (400, "provider_rejected_request", "invalid_request_error", last.message.clone())
        }
        ErrorClass::Timeout => (
            504,
            "provider_timeout",
            "timeout_error",
            "The provider did not respond in time".into(),
        ),
        ErrorClass::RateLimited => {
            (503, "provider_rate_limited", "provider_error", "The provider is rate limiting".into())
        }
        _ => {
            let message = format!("All provider attempts failed: {}", last.message);
            (502, "provider_error", "provider_error", message)
        }
    };
    let error = RelayError::new(status, code, message).kind(kind).details(details);
    if last.kind == ErrorClass::RateLimited {
        let wait = last.retry_after.unwrap_or(1.0).round().max(1.0);
        return error.header("retry-after", format!("{wait:.0}"));
    }
    error
}
