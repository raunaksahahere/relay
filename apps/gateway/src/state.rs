//! Shared runtime state in Redis: rate limits, circuits, slots, signals, retry budget, cache.
//!
//! The Lua scripts are the same files the Python API loads, so both change this state in
//! exactly the same way and cannot grant one quota twice.

use std::{
    collections::HashMap,
    sync::Arc,
    time::{Duration, Instant},
};

use anyhow::Result;
use redis::{
    AsyncCommands, RedisError, RedisResult, Script,
    aio::{ConnectionManager, ConnectionManagerConfig},
};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};
use uuid::Uuid;

use crate::schema::ToolCall;

use crate::{
    config::Settings,
    routing::Signal,
    semantic::{Entry, Kept},
    snapshot::{Limit, Model, Provider},
};

/// One lookup compares with at most this many.
const MOST_IN_PARTITION: usize = 128;
/// How long the mark of a removal is kept. When it goes, one answer is not stored.
const MARK_MS: i64 = 30 * 86_400_000;

macro_rules! lua {
    ($name:literal) => {
        Script::new(include_str!(concat!("../../api/app/lua/", $name, ".lua")))
    };
}

struct Scripts {
    limit_acquire: Script,
    limit_adjust: Script,
    breaker_acquire: Script,
    breaker_record: Script,
    slot_acquire: Script,
    signal_observe: Script,
    round_robin: Script,
    semantic_put: Script,
}

#[derive(Clone, Debug, PartialEq)]
pub struct Bucket {
    pub scope: &'static str,
    pub metric: &'static str,
    subject: String,
    pub per_minute: i64,
    pub burst: i64,
}

impl Bucket {
    fn key(&self) -> String {
        format!("rl:{}:{}:{}", self.scope, self.subject, self.metric)
    }
}

pub fn buckets(
    settings: &Settings,
    team_id: Uuid,
    limits: &[Limit],
    api_key_ids: &[Uuid],
) -> Vec<Bucket> {
    let mut out = vec![];
    let mut add = |scope, subject: &str, metric, rate: Option<i64>, burst: Option<i32>| {
        if let Some(per_minute) = rate.filter(|r| *r > 0) {
            let burst = burst.map_or(per_minute, i64::from);
            out.push(Bucket { scope, metric, subject: subject.to_owned(), per_minute, burst });
        }
    };
    add("global", "all", "requests", Some(settings.global_rpm), None);
    add("global", "all", "tokens", Some(settings.global_tpm), None);
    for limit in limits {
        let (scope, subject) = match limit.api_key_id {
            None => ("team", team_id),
            Some(id) if api_key_ids.contains(&id) => ("api_key", id),
            Some(_) => continue,
        };
        let subject = subject.to_string();
        add(scope, &subject, "requests", limit.rpm.map(i64::from), limit.rpm_burst);
        add(scope, &subject, "tokens", limit.tpm.map(i64::from), limit.tpm_burst);
    }
    out
}

/// The quota of one deployment, which is the vendor's and so shared by whoever uses the account.
pub fn deployment_buckets(p: &Provider) -> Vec<Bucket> {
    [("requests", p.rpm), ("tokens", p.tpm)]
        .into_iter()
        .filter_map(|(metric, rate)| {
            let per_minute = i64::from(rate?);
            let subject = p.id.to_string();
            Some(Bucket { scope: "deployment", metric, subject, per_minute, burst: per_minute })
        })
        .collect()
}

#[derive(Clone, Debug)]
pub struct LimitResult {
    /// Tokens left per bucket, in bucket order.
    pub remaining: Vec<i64>,
    /// The bucket that refused, and how long to wait (-1: waiting will not help).
    pub denied: Option<(usize, i64)>,
}

#[derive(Clone, Debug)]
pub struct Transition {
    pub from: String,
    pub to: String,
}

#[derive(Clone, Debug)]
pub struct Permit {
    pub allowed: bool,
    pub state: String,
    generation: i64,
    token: String,
    pub is_probe: bool,
    pub transition: Option<Transition>,
}

impl Permit {
    /// Used when quotas fail open: without shared state every call is allowed.
    pub fn unchecked() -> Self {
        Self {
            allowed: true,
            state: "closed".into(),
            generation: 0,
            token: String::new(),
            is_probe: false,
            transition: None,
        }
    }
}

/// The same JSON the Python engine stores, so either can answer from the other's entries.
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct CachedResponse {
    pub text: String,
    pub finish_reason: String,
    pub provider: String,
    pub model: String,
    pub input_tokens: i64,
    pub output_tokens: i64,
    pub cost_micro: i64,
    #[serde(default)]
    pub tool_calls: Vec<ToolCall>,
}

/// Covers everything that can change the answer, including the configuration version: any
/// routing, model or price change starts a fresh key space. `request` must have sorted keys.
pub fn cache_digest(config_version: i32, request: &Value) -> String {
    let canonical = format!(r#"{{"config":{config_version},"request":{request},"v":1}}"#);
    hex::encode(Sha256::digest(canonical))
}

/// A simulated outage. `remaining` fails that many calls, then recovers.
#[derive(Clone, Debug, Default, Deserialize)]
pub struct Fault {
    pub mode: Option<String>,
    pub latency_ms: Option<f64>,
    pub remaining: Option<i64>,
}

#[derive(Clone)]
pub struct Store {
    redis: ConnectionManager,
    scripts: Arc<Scripts>,
    stats_stale_s: f64,
    health_stale_s: f64,
    retry_ratio: f64,
    retry_burst: i64,
}

const RETRY_WINDOW_S: i64 = 10;

fn token() -> String {
    Uuid::new_v4().simple().to_string()
}

fn unix_seconds() -> i64 {
    chrono::Utc::now().timestamp()
}

/// The circuit's hash and its half-open probes share a slot in a Redis cluster.
fn breaker_keys(provider: Uuid) -> (String, String) {
    (format!("cb:{{{provider}}}"), format!("cb:{{{provider}}}:probes"))
}

impl Store {
    /// Connects in the background, so the gateway starts (not ready) without Redis.
    pub fn connect(settings: &Settings) -> Result<Self> {
        let limit = Duration::from_secs(2);
        let config = ConnectionManagerConfig::new()
            .set_connection_timeout(Some(limit))
            .set_response_timeout(Some(limit))
            .set_number_of_retries(1)
            .set_max_delay(Duration::from_millis(200));
        let client = redis::Client::open(settings.redis_url.as_str())?;
        Ok(Self {
            redis: ConnectionManager::new_lazy_with_config(client, config)?,
            scripts: Arc::new(Scripts {
                limit_acquire: lua!("limit_acquire"),
                limit_adjust: lua!("limit_adjust"),
                breaker_acquire: lua!("breaker_acquire"),
                breaker_record: lua!("breaker_record"),
                slot_acquire: lua!("slot_acquire"),
                signal_observe: lua!("signal_observe"),
                round_robin: lua!("round_robin"),
                semantic_put: lua!("semantic_put"),
            }),
            stats_stale_s: settings.stats_stale_seconds,
            health_stale_s: settings.health_stale_seconds,
            retry_ratio: settings.retry_budget_ratio,
            retry_burst: settings.retry_budget_burst,
        })
    }

    pub async fn ping(&self) -> RedisResult<()> {
        redis::cmd("PING").query_async(&mut self.redis.clone()).await
    }

    // --- rate limits ---

    pub async fn limit_acquire(&self, buckets: &[Bucket], tokens: i64) -> RedisResult<LimitResult> {
        if buckets.is_empty() {
            return Ok(LimitResult { remaining: vec![], denied: None });
        }
        let mut call = self.scripts.limit_acquire.prepare_invoke();
        for b in buckets {
            call.key(b.key());
            call.arg(b.burst)
                .arg(format!("{:.10}", b.per_minute as f64 / 60_000.0))
                .arg(if b.metric == "requests" { 1 } else { tokens });
        }
        let out: Vec<i64> = call.invoke_async(&mut self.redis.clone()).await?;
        if out.len() != buckets.len() + 2 {
            return Err(RedisError::from((redis::ErrorKind::UnexpectedReturnType, "limit reply")));
        }
        Ok(LimitResult {
            remaining: out[2..].iter().map(|v| (*v).max(0)).collect(),
            denied: (out[0] > 0).then(|| (out[0] as usize - 1, out[1])),
        })
    }

    /// Returns unused tokens, or charges the excess, once real usage is known.
    pub async fn limit_reconcile(
        &self,
        buckets: &[Bucket],
        estimated: i64,
        actual: i64,
    ) -> RedisResult<()> {
        let delta = estimated - actual;
        if delta == 0 {
            return Ok(());
        }
        for b in buckets.iter().filter(|b| b.metric == "tokens") {
            let mut call = self.scripts.limit_adjust.key(b.key());
            let _: i64 = call.arg(b.burst).arg(delta).invoke_async(&mut self.redis.clone()).await?;
        }
        Ok(())
    }

    // --- circuits ---

    pub async fn breaker_acquire(&self, p: &Provider, lease_ms: i64) -> RedisResult<Permit> {
        let token = token();
        let (state, probes) = breaker_keys(p.id);
        let (allowed, state, generation, probe, _wait, moved): (i64, String, i64, i64, i64, i64) =
            self.scripts
                .breaker_acquire
                .key(state)
                .key(probes)
                .arg(&token)
                .arg(p.breaker_probes)
                .arg(lease_ms)
                .invoke_async(&mut self.redis.clone())
                .await?;
        let transition =
            (moved == 1).then(|| Transition { from: "open".into(), to: "half_open".into() });
        Ok(Permit {
            allowed: allowed == 1,
            state,
            generation,
            token,
            is_probe: probe == 1,
            transition,
        })
    }

    /// `outcome`: success, failure or neutral (no verdict; only frees the probe slot).
    pub async fn breaker_record(
        &self,
        p: &Provider,
        permit: &Permit,
        outcome: &str,
    ) -> RedisResult<Option<Transition>> {
        // Up to 20% jitter keeps circuits that opened together from all probing together.
        let open_ms = f64::from(p.breaker_open_ms) * rand::random_range(1.0..=1.2);
        let (state, probes) = breaker_keys(p.id);
        let (from, to): (String, String) = self
            .scripts
            .breaker_record
            .key(state)
            .key(probes)
            .arg(&permit.token)
            .arg(permit.generation)
            .arg(outcome)
            .arg(p.breaker_threshold)
            .arg(open_ms as i64)
            .arg(p.breaker_probes)
            .invoke_async(&mut self.redis.clone())
            .await?;
        Ok((!from.is_empty()).then_some(Transition { from, to }))
    }

    // --- provider concurrency ---

    pub async fn slot_acquire(&self, p: &Provider, lease_ms: i64) -> RedisResult<Option<String>> {
        let token = token();
        let ok: i64 = self
            .scripts
            .slot_acquire
            .key(format!("conc:{}", p.id))
            .arg(&token)
            .arg(p.max_concurrency)
            .arg(lease_ms)
            .invoke_async(&mut self.redis.clone())
            .await?;
        Ok((ok == 1).then_some(token))
    }

    pub async fn slot_release(&self, provider: Uuid, token: &str) -> RedisResult<()> {
        self.redis.clone().zrem(format!("conc:{provider}"), token).await
    }

    // --- signals ---

    pub async fn observe(
        &self,
        model: Uuid,
        latency: Option<f64>,
        failed: bool,
    ) -> RedisResult<()> {
        let _: i64 = self
            .scripts
            .signal_observe
            .key(format!("stats:{model}"))
            .arg(0.2) // weight of the newest sample
            .arg(latency.map(|ms| format!("{ms:.3}")).unwrap_or_default())
            .arg(i64::from(failed))
            .arg(unix_seconds())
            .invoke_async(&mut self.redis.clone())
            .await?;
        Ok(())
    }

    fn request_count_key(team: Uuid) -> String {
        format!("retry:{team}:{}:req", unix_seconds() / RETRY_WINDOW_S)
    }

    /// Reads every signal in one round trip. Stale data is reported as unknown. With
    /// `count_for`, the request also counts toward that team's retry budget.
    pub async fn signals(
        &self,
        models: &[Arc<Model>],
        count_for: Option<Uuid>,
    ) -> RedisResult<HashMap<Arc<str>, Signal>> {
        let mut pipe = redis::pipe();
        pipe.cmd("TIME");
        for m in models {
            pipe.hgetall(format!("stats:{}", m.id));
            pipe.hgetall(format!("health:{}", m.provider.id));
            pipe.cmd("HMGET").arg(breaker_keys(m.provider.id).0).arg("state").arg("until");
        }
        if let Some(team) = count_for {
            let key = Self::request_count_key(team);
            pipe.incr(&key, 1).ignore();
            pipe.expire(&key, 2 * RETRY_WINDOW_S).ignore();
        }
        let rows: Vec<redis::Value> = pipe.query_async(&mut self.redis.clone()).await?;
        let mut rows = rows.into_iter();
        let mut next = || rows.next().unwrap_or(redis::Value::Nil);
        let (seconds, micros): (i64, i64) = redis::from_redis_value(next())?;
        let now_ms = seconds * 1000 + micros / 1000;
        let fresh = |mut hash: HashMap<String, String>, limit: f64| {
            let ts = hash.get("ts").and_then(|v| v.parse::<f64>().ok()).unwrap_or(0.0);
            if now_ms as f64 / 1000.0 - ts > limit {
                hash.clear();
            }
            hash
        };
        let mut out = HashMap::with_capacity(models.len());
        for m in models {
            let stats = fresh(redis::from_redis_value(next())?, self.stats_stale_s);
            let health: HashMap<String, String> = redis::from_redis_value(next())?;
            // Providers that are checked less often than usual say how long a result lasts.
            let lasts = health.get("ttl").and_then(|v| v.parse::<f64>().ok()).unwrap_or(0.0);
            let health = fresh(health, self.health_stale_s.max(lasts));
            let (state, until): (Option<String>, Option<String>) = redis::from_redis_value(next())?;
            let number = |h: &HashMap<String, String>, k| {
                h.get(k).and_then(|v: &String| v.parse::<f64>().ok())
            };
            let mut breaker = state.unwrap_or_else(|| "closed".into());
            let mut wait = 0;
            if breaker == "open" {
                let until = until.and_then(|u| u.parse::<i64>().ok()).unwrap_or(0);
                wait = (until - now_ms).max(0);
                if wait == 0 {
                    breaker = "half_open".into(); // due for a probe; acquire makes the move
                }
            }
            let signal = Signal {
                breaker,
                breaker_retry_in_ms: wait,
                health: health.get("status").cloned().unwrap_or_else(|| "unknown".into()),
                availability: number(&health, "avail"),
                latency_ms: number(&stats, "lat"),
                error_rate: number(&stats, "err"),
                samples: number(&stats, "n").unwrap_or(0.0) as i64,
            };
            out.insert(Arc::from(m.reference.as_str()), signal);
        }
        Ok(out)
    }

    pub async fn round_robin(
        &self,
        scope: &str,
        weighted: impl Iterator<Item = (&str, i32)>,
    ) -> RedisResult<Option<String>> {
        let mut call = self.scripts.round_robin.prepare_invoke();
        call.key(format!("wrr:{scope}"));
        let mut any = false;
        for (reference, weight) in weighted.filter(|(_, w)| *w > 0) {
            call.arg(reference).arg(weight);
            any = true;
        }
        if !any {
            return Ok(None);
        }
        call.invoke_async(&mut self.redis.clone()).await
    }

    // --- retry budget ---

    /// Caps retries at a share of recent traffic so they cannot amplify an outage.
    pub async fn spend_retry(&self, team: Uuid) -> RedisResult<bool> {
        let key = Self::request_count_key(team);
        let retries_key = format!("{key}:retries");
        let (requests, retries): (Option<i64>, i64) = redis::pipe()
            .get(&key)
            .incr(&retries_key, 1)
            .expire(&retries_key, 2 * RETRY_WINDOW_S)
            .ignore()
            .query_async(&mut self.redis.clone())
            .await?;
        let share = (requests.unwrap_or(0) as f64 * self.retry_ratio) as i64;
        Ok(retries <= share.max(self.retry_burst))
    }

    // --- response cache ---

    pub async fn cache_get(&self, team: Uuid, digest: &str) -> RedisResult<Option<CachedResponse>> {
        let raw: Option<String> = self.redis.clone().get(format!("cache:{team}:{digest}")).await?;
        // An entry another version wrote in a form this one cannot read is a miss.
        Ok(raw.and_then(|r| serde_json::from_str(&r).ok()))
    }

    pub async fn cache_put(
        &self,
        team: Uuid,
        digest: &str,
        value: &CachedResponse,
        ttl_s: i32,
    ) -> RedisResult<()> {
        let body = serde_json::to_string(value).unwrap_or_default();
        self.redis.clone().set_ex(format!("cache:{team}:{digest}"), body, ttl_s.max(1) as u64).await
    }

    // --- semantic cache ---

    /// What is stored, and the mark with which an answer to this request may be added: None if
    /// answers of the rule were removed after the request `arrived`.
    pub async fn semantic_entries(
        &self,
        rule: Uuid,
        partition: &str,
        arrived: Instant,
    ) -> RedisResult<(Vec<Entry>, Option<String>)> {
        type Found = ((i64, i64), Option<String>, Vec<(String, Vec<u8>)>);
        let ((seconds, micros), since, raw): Found = redis::pipe()
            .cmd("TIME")
            .get(format!("sem:since:{rule}"))
            .hgetall(format!("sem:v:{partition}"))
            .query_async(&mut self.redis.clone())
            .await?;
        // By the clock of Redis, as the mark is. Measured after the reply, so never too late.
        let age = i64::try_from(arrived.elapsed().as_micros()).unwrap_or(i64::MAX);
        let arrived = seconds * 1_000_000 + micros - age;
        let since = since.unwrap_or_default();
        let current = since.is_empty() || since.parse().is_ok_and(|s: i64| s <= arrived);
        let entries = raw.into_iter().filter_map(|(id, raw)| Entry::unpack(id, &raw)).collect();
        Ok((entries, current.then_some(since)))
    }

    pub async fn semantic_answer(&self, partition: &str, id: &str) -> RedisResult<Option<Kept>> {
        let raw: Option<String> = self.redis.clone().hget(format!("sem:a:{partition}"), id).await?;
        Ok(raw.and_then(|r| serde_json::from_str(&r).ok()))
    }

    /// Whether it was `stored`, there is no room (`full`), or answers of the rule were removed
    /// since the request saw the mark `since` (`outdated`). `owner` is the rule, key, project and
    /// end user.
    #[allow(clippy::too_many_arguments)]
    pub async fn semantic_put(
        &self,
        owner: &str,
        partition: &str,
        entry: &Entry,
        answer: &Kept,
        ttl_ms: i64,
        (most_entries, most_bytes): (i32, i64),
        since: &str,
    ) -> RedisResult<&'static str> {
        let answer = serde_json::to_string(answer).unwrap_or_default();
        let vector = entry.pack();
        // Redis keeps the member itself in three places.
        let size = vector.len() + answer.len() + 1024;
        let rule = owner.split('|').next().unwrap_or_default();
        let mut call = self.scripts.semantic_put.prepare_invoke();
        call.key("sem:all").key("sem:bytes").key(format!("sem:r:{rule}"));
        for kind in ["p", "v", "a"] {
            call.key(format!("sem:{kind}:{partition}"));
        }
        call.key(format!("sem:since:{rule}"));
        call.arg(format!("{owner}|{partition}|{}|{size}", entry.id)).arg(ttl_ms).arg(vector);
        call.arg(answer).arg(MOST_IN_PARTITION).arg(most_entries).arg(most_bytes);
        call.arg(since).arg(MARK_MS);
        let (stored, _evicted): (i64, i64) = call.invoke_async(&mut self.redis.clone()).await?;
        Ok(match stored {
            1 => "stored",
            0 => "full",
            _ => "outdated",
        })
    }

    // --- simulated outages ---

    pub async fn take_fault(&self, provider: Uuid) -> RedisResult<Fault> {
        let key = format!("mock:fault:{provider}");
        let mut redis = self.redis.clone();
        let raw: Option<String> = redis.get(&key).await?;
        let fault: Fault = raw.and_then(|r| serde_json::from_str(&r).ok()).unwrap_or_default();
        if let (Some(_), Some(remaining)) = (&fault.mode, fault.remaining) {
            let counter = format!("{key}:n");
            let used: i64 = redis.incr(&counter, 1).await?;
            if used > remaining {
                let _: () = redis.del(&[key, counter]).await?;
                return Ok(Fault { latency_ms: fault.latency_ms, ..Fault::default() });
            }
        }
        Ok(fault)
    }

    // --- events ---

    pub async fn publish(&self, batch: &[(Uuid, String)]) -> RedisResult<()> {
        let mut pipe = redis::pipe();
        for (team, data) in batch {
            let key = format!("events:{team}");
            pipe.cmd("XADD").arg(&key).arg("MAXLEN").arg("~").arg(2000).arg("*").arg("d").arg(data);
            pipe.expire(&key, 86_400);
        }
        pipe.query_async(&mut self.redis.clone()).await
    }
}

#[test]
fn cache_digests_match_python() {
    let cases: Vec<Value> =
        serde_json::from_str(include_str!("../tests/fixtures/cache.json")).unwrap();
    for c in cases {
        let mut request = c["request"].clone();
        request.sort_all_objects();
        let digest = cache_digest(c["version"].as_i64().unwrap() as i32, &request);
        assert_eq!(digest, c["digest"].as_str().unwrap(), "{c}");
    }
}
