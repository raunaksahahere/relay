//! A team's configuration as an immutable snapshot, cached by version.
//!
//! Every configuration change bumps `teams.config_version` in its own transaction, and that
//! version is read with each request. Changes therefore apply to the next request on every
//! replica, with no invalidation messages.

use std::{
    collections::{BTreeMap, HashMap},
    num::NonZeroUsize,
    sync::{Arc, Mutex},
};

use chrono::{DateTime, Utc};
use lru::LruCache;
use serde_json::Value;
use sqlx::{FromRow, PgPool};
use uuid::Uuid;

use crate::{
    db,
    error::RelayError,
    guardrails::{self, Guardrail},
    images,
    money::Price,
    prompts::{Label, Prompt},
    providers::preset::{Auth, Dialect, Protocol},
};

const CACHE_SIZE: usize = 1000;

#[derive(Clone, Debug, FromRow)]
pub struct Provider {
    pub id: Uuid,
    pub slug: String,
    pub name: String,
    /// The wire protocol.
    pub kind: String,
    pub preset: Option<String>,
    pub auth: Option<String>,
    pub options: Value,
    /// How to talk to it, worked out from the four fields above when the row is loaded.
    #[sqlx(skip)]
    pub dialect: Option<Dialect>,
    pub base_url: Option<String>,
    pub credential_ciphertext: Option<String>,
    pub enabled: bool,
    pub is_local: bool,
    pub priority: i32,
    pub timeout_ms: i32,
    pub connect_timeout_ms: i32,
    /// Lowers a policy's retries, never raises them.
    pub max_retries: Option<i32>,
    pub max_concurrency: i32,
    /// What the vendor lets this account do in a minute. Beyond it the next candidate serves.
    pub rpm: Option<i32>,
    pub tpm: Option<i32>,
    pub breaker_threshold: i32,
    pub breaker_open_ms: i32,
    pub breaker_probes: i32,
}

impl Provider {
    pub fn configured(&self) -> bool {
        self.dialect
            .as_ref()
            .is_some_and(|d| d.auth == Auth::None || self.credential_ciphertext.is_some())
    }
}

#[derive(Clone, Debug)]
pub struct Model {
    pub id: Uuid,
    pub provider: Arc<Provider>,
    pub upstream_id: String,
    /// What to send instead of `upstream_id`, for endpoints that name the model differently.
    pub provider_model: Option<String>,
    pub reference: String,
    pub context_window: i32,
    pub max_output_tokens: i32,
    pub supports_streaming: bool,
    pub supports_temperature: bool,
    pub supports_stop: bool,
    /// "chat" or "embedding".
    pub kind: String,
    pub supports_tools: bool,
    pub supports_tool_choice: bool,
    pub supports_json_mode: bool,
    pub supports_json_schema: bool,
    pub supports_streaming_tools: bool,
    pub supports_parallel_tools: bool,
    pub supports_strict: bool,
    pub supports_dimensions: bool,
    pub embedding_dimensions: Option<i32>,
    pub supports_vision: bool,
    /// The deployment answers this model on the Responses API as well.
    pub supports_responses: bool,
    /// Function tools on that API, which some models do not take over Chat Completions.
    pub supports_responses_tools: bool,
    /// The `reasoning.effort` values the model takes on that API.
    pub reasoning_efforts: Vec<String>,
    pub image_rule: Option<images::Rule>,
    /// Where each capability was learnt, for the explanation of a decision.
    pub capability_sources: Value,
    pub enabled: bool,
    pub price: Option<Price>,
}

impl Model {
    pub fn wire_id(&self) -> &str {
        self.provider_model.as_deref().unwrap_or(&self.upstream_id)
    }

    /// Both the endpoint and the model have to offer the Responses API.
    pub fn speaks_responses(&self) -> bool {
        self.supports_responses
            && self.provider.dialect.as_ref().is_some_and(|d| d.profile.responses)
    }

    /// Whether the deployment takes a Messages request as it is.
    pub fn speaks_messages(&self) -> bool {
        match self.provider.dialect.as_ref().map(|d| d.protocol) {
            Some(Protocol::Anthropic) => true,
            Some(Protocol::Mock) => self.provider.slug == "anthropic-sim",
            _ => false,
        }
    }

    /// The effort to send. A custom temperature is only accepted with reasoning off.
    pub fn effort(&self, asked: Option<&'static str>, temperature: bool) -> Option<&'static str> {
        let off = temperature && self.reasoning_efforts.iter().any(|e| e == "none");
        asked.or(off.then_some("none"))
    }
}

#[derive(Clone, Debug)]
pub struct Rule {
    pub model: Arc<Model>,
    pub position: i32,
    pub weight: i32,
    /// None if they could not be read: the rule then never applies.
    pub conditions: Option<Conditions>,
}

/// When a rule applies. All that are given have to hold.
#[derive(Clone, Debug, Default, PartialEq, serde::Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Conditions {
    /// Estimated input tokens, from this many and up to that many.
    pub min_input_tokens: Option<i64>,
    pub max_input_tokens: Option<i64>,
    pub stream: Option<bool>,
    pub tools: Option<bool>,
    pub images: Option<bool>,
    pub json: Option<bool>,
    /// Empty means any project, or none.
    pub projects: Vec<String>,
}

#[derive(Clone, Copy, Debug, PartialEq, serde::Serialize, serde::Deserialize)]
#[serde(default)]
pub struct Weights {
    pub cost: f64,
    pub latency: f64,
    pub errors: f64,
    pub availability: f64,
}

impl Default for Weights {
    fn default() -> Self {
        Self { cost: 0.3, latency: 0.3, errors: 0.2, availability: 0.2 }
    }
}

#[derive(Clone, Debug)]
pub struct Policy {
    pub alias: String,
    pub strategy: String,
    pub rules: Vec<Rule>,
    pub weights: Weights,
    pub max_retries: i32,
    pub max_fallbacks: i32,
    pub deadline_ms: i32,
    pub attempt_timeout_ms: i32,
    pub fallback_on_timeout: bool,
    pub local_only: bool,
}

impl Default for Policy {
    fn default() -> Self {
        Self {
            alias: String::new(),
            strategy: "priority".into(),
            rules: vec![],
            weights: Weights::default(),
            max_retries: 1,
            max_fallbacks: 2,
            deadline_ms: 60_000,
            attempt_timeout_ms: 30_000,
            fallback_on_timeout: true,
            local_only: false,
        }
    }
}

#[derive(Clone, Debug, FromRow)]
pub struct Limit {
    pub api_key_id: Option<Uuid>,
    pub rpm: Option<i32>,
    pub tpm: Option<i32>,
    pub rpm_burst: Option<i32>,
    pub tpm_burst: Option<i32>,
}

#[derive(Clone, Debug, FromRow)]
pub struct Budget {
    pub id: Uuid,
    pub api_key_id: Option<Uuid>,
    pub name: String,
    pub period: String,
    pub limit_micro: i64,
    pub hard_limit: bool,
    pub project: Option<String>,
    /// The limit holds for each end user on their own.
    pub per_end_user: bool,
}

#[derive(Clone, Debug)]
pub struct TeamConfig {
    pub team_id: Uuid,
    pub slug: String,
    pub is_lab: bool,
    pub version: i32,
    pub cache_enabled: bool,
    pub cache_ttl_seconds: i32,
    pub log_content: bool,
    pub local_only: bool,
    pub models: Vec<Arc<Model>>,
    pub policies: BTreeMap<String, Policy>,
    pub limits: Vec<Limit>,
    /// Without those that are off.
    pub guardrails: Vec<Guardrail>,
    /// Without those that are off.
    pub semantic: Vec<crate::semantic::Rules>,
    /// In budget-id order: the order in which rows are locked.
    pub budgets: Vec<Budget>,
    /// By name, without those that were archived. What they say is loaded when it is used.
    pub prompts: HashMap<String, Prompt>,
    /// When a price that was entered in advance starts. The snapshot is out of date then.
    pub next_price_at: Option<DateTime<Utc>>,
}

#[derive(FromRow)]
struct TeamRow {
    slug: String,
    kind: String,
    config_version: i32,
    cache_enabled: bool,
    cache_ttl_seconds: i32,
    log_content: bool,
    local_only: bool,
}

#[derive(FromRow)]
struct ModelRow {
    id: Uuid,
    provider_id: Uuid,
    upstream_id: String,
    context_window: i32,
    max_output_tokens: i32,
    supports_streaming: bool,
    supports_temperature: bool,
    supports_stop: bool,
    kind: String,
    supports_tools: bool,
    supports_tool_choice: bool,
    supports_json_mode: bool,
    supports_json_schema: bool,
    provider_model: Option<String>,
    supports_streaming_tools: bool,
    supports_parallel_tools: bool,
    supports_strict: bool,
    supports_dimensions: bool,
    embedding_dimensions: Option<i32>,
    supports_vision: bool,
    supports_responses: bool,
    supports_responses_tools: bool,
    reasoning_efforts: Value,
    image_rule: Option<Value>,
    capability_sources: Value,
    enabled: bool,
    version: Option<i32>,
    input_micro_per_mtok: Option<i64>,
    output_micro_per_mtok: Option<i64>,
    long_context_threshold: Option<i32>,
    long_input_micro_per_mtok: Option<i64>,
    long_output_micro_per_mtok: Option<i64>,
    cached_input_micro_per_mtok: Option<i64>,
    basis: Option<String>,
}

#[derive(FromRow)]
struct PolicyRow {
    id: Uuid,
    alias: String,
    strategy: String,
    weights: Value,
    max_retries: i32,
    max_fallbacks: i32,
    deadline_ms: i32,
    attempt_timeout_ms: i32,
    fallback_on_timeout: bool,
    local_only: bool,
}

/// Reads the whole configuration in one repeatable-read transaction, so its parts agree.
async fn load(pool: &PgPool, team_id: Uuid) -> Result<Option<TeamConfig>, sqlx::Error> {
    let mut tx = pool.begin().await?;
    sqlx::query("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        .execute(&mut *tx)
        .await?;
    let team: Option<TeamRow> = sqlx::query_as(
        "SELECT slug, kind, config_version, cache_enabled, cache_ttl_seconds, log_content,
                local_only FROM teams WHERE id = $1",
    )
    .bind(team_id)
    .fetch_optional(&mut *tx)
    .await?;
    let Some(team) = team else { return Ok(None) };

    let providers: HashMap<Uuid, Arc<Provider>> = sqlx::query_as::<_, Provider>(
        "SELECT id, slug, name, kind, preset, auth, options, connect_timeout_ms, max_retries, base_url, credential_ciphertext, enabled, is_local, priority,
                timeout_ms, max_concurrency, rpm, tpm, breaker_threshold, breaker_open_ms, breaker_probes
         FROM providers WHERE team_id = $1",
    )
    .bind(team_id)
    .fetch_all(&mut *tx)
    .await?
    .into_iter()
    .map(|mut p| {
        p.dialect =
            Dialect::resolve(&p.kind, p.preset.as_deref(), p.auth.as_deref(), &p.options);
        (p.id, Arc::new(p))
    })
    .collect();

    let rows: Vec<ModelRow> = sqlx::query_as(
        "SELECT m.id, m.provider_id, m.upstream_id, m.context_window, m.max_output_tokens,
                m.supports_streaming, m.supports_temperature, m.supports_stop, m.enabled,
                m.kind, m.supports_tools, m.supports_tool_choice, m.supports_json_mode,
                m.supports_json_schema, m.provider_model, m.supports_streaming_tools,
                m.supports_parallel_tools, m.supports_strict, m.supports_dimensions,
                m.embedding_dimensions, m.capability_sources, m.supports_vision,
                m.supports_responses, m.supports_responses_tools, m.reasoning_efforts, m.image_rule,
                p.version, p.input_micro_per_mtok, p.output_micro_per_mtok,
                p.long_context_threshold, p.long_input_micro_per_mtok, p.long_output_micro_per_mtok,
                p.cached_input_micro_per_mtok, p.basis
         FROM models m
         LEFT JOIN LATERAL (SELECT * FROM model_pricing WHERE model_id = m.id AND effective_from <= now()
                            ORDER BY effective_from DESC, version DESC LIMIT 1) p ON true
         WHERE m.team_id = $1",
    )
    .bind(team_id)
    .fetch_all(&mut *tx)
    .await?;
    let mut models: HashMap<Uuid, Arc<Model>> = HashMap::with_capacity(rows.len());
    for r in rows {
        let Some(provider) = providers.get(&r.provider_id) else { continue };
        let price = match (r.version, r.input_micro_per_mtok, r.output_micro_per_mtok) {
            (Some(version), Some(input_micro), Some(output_micro)) => Some(Price {
                version,
                input_micro,
                output_micro,
                long_context_threshold: r.long_context_threshold,
                long_input_micro: r.long_input_micro_per_mtok,
                long_output_micro: r.long_output_micro_per_mtok,
                cached_micro: r.cached_input_micro_per_mtok,
                cache_write_percent: match &provider.dialect {
                    Some(d) if r.kind == "chat" => d.profile.cache_write_percent,
                    _ => 100,
                },
                cache_write_long_percent: provider
                    .dialect
                    .as_ref()
                    .map_or(100, |d| d.profile.cache_write_long_percent),
                cache_on_request: provider
                    .dialect
                    .as_ref()
                    .is_some_and(|d| d.profile.cache_on_request),
                is_maximum: r.basis.as_deref() == Some("maximum"),
            }),
            _ => None,
        };
        let model = Model {
            id: r.id,
            provider: provider.clone(),
            reference: format!("{}/{}", provider.slug, r.upstream_id),
            upstream_id: r.upstream_id,
            context_window: r.context_window,
            max_output_tokens: r.max_output_tokens,
            supports_streaming: r.supports_streaming,
            supports_temperature: r.supports_temperature,
            supports_stop: r.supports_stop,
            kind: r.kind,
            supports_tools: r.supports_tools,
            supports_tool_choice: r.supports_tool_choice,
            supports_json_mode: r.supports_json_mode,
            supports_json_schema: r.supports_json_schema,
            provider_model: r.provider_model,
            supports_streaming_tools: r.supports_streaming_tools,
            supports_parallel_tools: r.supports_parallel_tools,
            supports_strict: r.supports_strict,
            supports_dimensions: r.supports_dimensions,
            embedding_dimensions: r.embedding_dimensions,
            supports_vision: r.supports_vision,
            supports_responses: r.supports_responses,
            supports_responses_tools: r.supports_responses_tools,
            reasoning_efforts: serde_json::from_value(r.reasoning_efforts).unwrap_or_default(),
            image_rule: r.image_rule.as_ref().and_then(images::Rule::parse),
            capability_sources: r.capability_sources,
            enabled: r.enabled,
            price,
        };
        models.insert(r.id, Arc::new(model));
    }

    let mut rules: HashMap<Uuid, Vec<Rule>> = HashMap::new();
    type RuleRow = (Uuid, Uuid, i32, i32, Value);
    for (policy_id, model_id, position, weight, conditions) in sqlx::query_as::<_, RuleRow>(
        "SELECT r.policy_id, r.model_id, r.position, r.weight, r.conditions FROM routing_rules r
         JOIN routing_policies p ON p.id = r.policy_id WHERE p.team_id = $1 ORDER BY r.position",
    )
    .bind(team_id)
    .fetch_all(&mut *tx)
    .await?
    {
        if let Some(model) = models.get(&model_id) {
            rules.entry(policy_id).or_default().push(Rule {
                model: model.clone(),
                position,
                weight,
                conditions: serde_json::from_value(conditions).ok(),
            });
        }
    }
    let policies = sqlx::query_as::<_, PolicyRow>(
        "SELECT id, alias, strategy, weights, max_retries, max_fallbacks, deadline_ms,
                attempt_timeout_ms, fallback_on_timeout, local_only
         FROM routing_policies WHERE team_id = $1 AND enabled",
    )
    .bind(team_id)
    .fetch_all(&mut *tx)
    .await?
    .into_iter()
    .map(|p| {
        let policy = Policy {
            rules: rules.remove(&p.id).unwrap_or_default(),
            alias: p.alias.clone(),
            strategy: p.strategy,
            weights: serde_json::from_value(p.weights).unwrap_or_default(),
            max_retries: p.max_retries,
            max_fallbacks: p.max_fallbacks,
            deadline_ms: p.deadline_ms,
            attempt_timeout_ms: p.attempt_timeout_ms,
            fallback_on_timeout: p.fallback_on_timeout,
            local_only: p.local_only,
        };
        (p.alias, policy)
    })
    .collect();
    let limits = sqlx::query_as(
        "SELECT api_key_id, rpm, tpm, rpm_burst, tpm_burst FROM rate_limit_policies
         WHERE team_id = $1",
    )
    .bind(team_id)
    .fetch_all(&mut *tx)
    .await?;
    let budgets = sqlx::query_as(
        "SELECT id, api_key_id, name, period, limit_micro, hard_limit, project, per_end_user
         FROM budgets
         WHERE team_id = $1 AND enabled ORDER BY id",
    )
    .bind(team_id)
    .fetch_all(&mut *tx)
    .await?;
    let semantic = sqlx::query_as(
        "SELECT id, alias, mode, embedding_model_id, scope, threshold, margin, ttl_seconds,
                max_entries, deadline_ms, protected_terms, same_subject
         FROM semantic_caches WHERE team_id = $1 AND mode <> 'off'",
    )
    .bind(team_id)
    .fetch_all(&mut *tx)
    .await?;
    let guardrails = sqlx::query_as::<_, guardrails::Row>(
        "SELECT name, kind, stage, action, mode, settings FROM guardrails
         WHERE team_id = $1 AND mode <> 'off' ORDER BY created_at, id",
    )
    .bind(team_id)
    .fetch_all(&mut *tx)
    .await?
    .into_iter()
    .map(Guardrail::read)
    .collect();
    let mut prompts: HashMap<String, Prompt> = sqlx::query_as::<_, (Uuid, String)>(
        "SELECT id, name FROM prompts WHERE team_id = $1 AND archived_at IS NULL",
    )
    .bind(team_id)
    .fetch_all(&mut *tx)
    .await?
    .into_iter()
    .map(|(id, name)| (name, Prompt { id, labels: HashMap::new() }))
    .collect();
    if !prompts.is_empty() {
        let labels: Vec<Label> = sqlx::query_as(
            "SELECT l.prompt_id, l.label, l.version, l.candidate_version, l.candidate_percent,
                    l.split_id
             FROM prompt_labels l JOIN prompts p ON p.id = l.prompt_id WHERE p.team_id = $1",
        )
        .bind(team_id)
        .fetch_all(&mut *tx)
        .await?;
        for prompt in prompts.values_mut() {
            let own = labels.iter().filter(|l| l.prompt_id == prompt.id);
            prompt.labels = own.map(|l| (l.label.clone(), l.clone())).collect();
        }
    }
    let next_price_at = sqlx::query_scalar(
        "SELECT min(p.effective_from) FROM model_pricing p JOIN models m ON m.id = p.model_id
         WHERE m.team_id = $1 AND p.effective_from > now()",
    )
    .bind(team_id)
    .fetch_one(&mut *tx)
    .await?;
    tx.commit().await?;
    Ok(Some(TeamConfig {
        next_price_at,
        team_id,
        slug: team.slug,
        is_lab: team.kind == "lab",
        version: team.config_version,
        cache_enabled: team.cache_enabled,
        cache_ttl_seconds: team.cache_ttl_seconds,
        log_content: team.log_content,
        local_only: team.local_only,
        models: models.into_values().collect(),
        policies,
        limits,
        guardrails,
        semantic,
        budgets,
        prompts,
    }))
}

pub struct ConfigStore {
    pool: PgPool,
    cache: Mutex<LruCache<Uuid, Arc<TeamConfig>>>,
}

impl ConfigStore {
    pub fn new(pool: PgPool) -> Self {
        let size = NonZeroUsize::new(CACHE_SIZE).expect("a positive size");
        Self { pool, cache: Mutex::new(LruCache::new(size)) }
    }

    /// `version` must come from the database during this same request.
    pub async fn get(&self, team_id: Uuid, version: i32) -> Result<Arc<TeamConfig>, RelayError> {
        if let Some(found) = self.cache.lock().expect("no panics hold this lock").get(&team_id)
            && found.version >= version
            && found.next_price_at.is_none_or(|t| Utc::now() < t)
        {
            return Ok(found.clone());
        }
        let config = db::bounded(load(&self.pool, team_id))
            .await
            .map_err(|e| {
                db::refuse(&e, "dependency_unavailable", "A backing store is unavailable")
            })?
            .ok_or_else(|| RelayError::new(404, "not_found", "Team not found"))?;
        let config = Arc::new(config);
        let mut cache = self.cache.lock().expect("no panics hold this lock");
        // A slower, older read must not replace a newer snapshot.
        if cache.peek(&team_id).is_none_or(|c| c.version <= config.version) {
            cache.put(team_id, config.clone());
        }
        Ok(config)
    }
}
