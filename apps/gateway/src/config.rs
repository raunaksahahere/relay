//! Settings from the environment. Names and defaults match the Python API's `Settings`.

use std::{collections::HashSet, str::FromStr, time::Duration};

use anyhow::{Context, Result, bail, ensure};

use crate::images::Limits;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum FaultScope {
    /// Injected faults apply only to requests in a Failover Lab sandbox.
    Lab,
    /// Faults apply to every simulated provider. For tests and benchmarks.
    All,
}

#[derive(Clone, Debug)]
pub struct Settings {
    pub environment: String,
    pub log_level: String,
    pub listen: String,
    pub internal_listen: String,

    pub database_url: String,
    pub redis_url: String,
    pub db_pool_size: u32,
    /// Requests being worked on at once, streams included. Beyond it, callers get 503.
    pub max_in_flight: usize,

    pub secret_key: String,
    pub encryption_keys: String,
    pub internal_key: String,

    pub cors_origins: Vec<String>,
    pub max_body_bytes: usize,
    /// For requests with images, whose text still has to fit the limit above.
    pub max_image_body_bytes: usize,
    /// What the bodies of all such requests in progress may take together, per replica.
    pub image_memory_bytes: usize,
    pub images: Limits,
    pub default_max_output_tokens: i64,
    pub max_output_tokens: i64,

    pub global_rpm: i64,
    pub global_tpm: i64,
    pub rate_limit_fail_open: bool,

    pub retry_base_ms: f64,
    pub retry_cap_ms: f64,
    pub retry_after_max_ms: f64,
    pub retry_budget_ratio: f64,
    pub retry_budget_burst: i64,
    pub stream_idle_timeout_ms: f64,
    pub max_deadline_ms: f64,
    pub reservation_grace_seconds: f64,
    pub health_stale_seconds: f64,
    pub stats_stale_seconds: f64,
    pub drain: Duration,

    pub provider_hosts: HashSet<String>,
    /// Extra hosts, approved for plain HTTP as well.
    pub provider_local_hosts: HashSet<String>,
    /// Teams may use any HTTPS endpoint on the public internet.
    pub public_endpoints: bool,
    pub mock_faults: FaultScope,
    pub lab_enabled: bool,
    /// Off stops it for every team, whatever they configured.
    pub semantic_cache: bool,
    /// What all stored answers and vectors may take together.
    pub semantic_cache_max_bytes: i64,

    pub otel_endpoint: String,
    pub otel_sample_ratio: f64,
    pub metrics_token: String,
}

/// `client_max_body_size` in `infrastructure/edge/default.conf.template`.
pub const EDGE_BODY_BYTES: usize = 32_000_000;

/// The built-in providers and this machine. The Python API has the same default.
const PROVIDER_HOSTS: &str = "api.openai.com,api.anthropic.com,generativelanguage.googleapis.com,\
    api.groq.com,api.mistral.ai,api.deepseek.com,openrouter.ai,api.together.ai,\
    *.openai.azure.com,*.services.ai.azure.com,bedrock-runtime.*.amazonaws.com,\
    localhost,127.0.0.1,host.docker.internal,ollama";

fn text(name: &str, default: &str) -> String {
    std::env::var(format!("RELAY_{name}")).unwrap_or_else(|_| default.to_owned())
}

fn required(name: &str) -> Result<String> {
    let value = text(name, "");
    ensure!(!value.is_empty(), "RELAY_{name} is required");
    Ok(value)
}

fn number<T: FromStr>(name: &str, default: T) -> Result<T>
where
    T::Err: std::error::Error + Send + Sync + 'static,
{
    match std::env::var(format!("RELAY_{name}")) {
        Ok(raw) if !raw.is_empty() => {
            raw.trim().parse().with_context(|| format!("RELAY_{name} is not a valid number"))
        }
        _ => Ok(default),
    }
}

fn flag(name: &str, default: bool) -> Result<bool> {
    match text(name, "").to_lowercase().as_str() {
        "" => Ok(default),
        "1" | "true" | "yes" | "on" => Ok(true),
        "0" | "false" | "no" | "off" => Ok(false),
        _ => bail!("RELAY_{name} must be true or false"),
    }
}

fn list(raw: &str) -> impl Iterator<Item = String> + '_ {
    raw.split(',').map(|x| x.trim().to_owned()).filter(|x| !x.is_empty())
}

impl Settings {
    pub fn from_env() -> Result<Self> {
        let limits = Limits::default();
        let settings = Self {
            environment: text("ENVIRONMENT", "development"),
            log_level: text("LOG_LEVEL", "INFO"),
            listen: text("GATEWAY_LISTEN", "0.0.0.0:8080"),
            internal_listen: text("GATEWAY_INTERNAL_LISTEN", "0.0.0.0:8081"),
            // The Python API names its driver in the scheme.
            database_url: required("DATABASE_URL")?.replacen(
                "postgresql+asyncpg:",
                "postgresql:",
                1,
            ),
            redis_url: required("REDIS_URL")?,
            db_pool_size: number("GATEWAY_DB_POOL_SIZE", 20)?,
            max_in_flight: number("GATEWAY_MAX_IN_FLIGHT", 1024)?,
            secret_key: required("SECRET_KEY")?,
            encryption_keys: required("ENCRYPTION_KEYS")?,
            internal_key: required("INTERNAL_KEY")?,
            cors_origins: list(&text("CORS_ORIGINS", ""))
                .chain([text("WEB_ORIGIN", "http://localhost:3000")])
                .map(|o| o.trim_end_matches('/').to_owned())
                .collect(),
            max_body_bytes: number("MAX_BODY_BYTES", 1_000_000)?,
            max_image_body_bytes: number("MAX_IMAGE_BODY_BYTES", 20_000_000)?,
            image_memory_bytes: number("IMAGE_MEMORY_BYTES", 64_000_000)?,
            images: Limits {
                count: number("MAX_IMAGES", limits.count)?,
                bytes: number("MAX_IMAGE_BYTES", limits.bytes)?,
                total_bytes: number("MAX_IMAGE_TOTAL_BYTES", limits.total_bytes)?,
                side: number("MAX_IMAGE_SIDE", limits.side)?,
                pixels: number("MAX_IMAGE_PIXELS", limits.pixels)?,
                total_pixels: number("MAX_IMAGE_TOTAL_PIXELS", limits.total_pixels)?,
            },
            default_max_output_tokens: number("DEFAULT_MAX_OUTPUT_TOKENS", 1024)?,
            max_output_tokens: number("MAX_OUTPUT_TOKENS", 16_384)?,
            global_rpm: number("GLOBAL_RPM", 0)?,
            global_tpm: number("GLOBAL_TPM", 0)?,
            rate_limit_fail_open: match text("RATE_LIMIT_FAIL_MODE", "closed").as_str() {
                "closed" => false,
                "open" => true,
                _ => bail!("RELAY_RATE_LIMIT_FAIL_MODE must be closed or open"),
            },
            retry_base_ms: number("RETRY_BASE_MS", 100.0)?,
            retry_cap_ms: number("RETRY_CAP_MS", 2_000.0)?,
            retry_after_max_ms: number("RETRY_AFTER_MAX_MS", 2_000.0)?,
            retry_budget_ratio: number("RETRY_BUDGET_RATIO", 0.2)?,
            retry_budget_burst: number("RETRY_BUDGET_BURST", 20)?,
            stream_idle_timeout_ms: number("STREAM_IDLE_TIMEOUT_MS", 30_000.0)?,
            max_deadline_ms: number("MAX_DEADLINE_MS", 300_000.0)?,
            reservation_grace_seconds: number("RESERVATION_GRACE_SECONDS", 60.0)?,
            health_stale_seconds: number("HEALTH_STALE_SECONDS", 120.0)?,
            stats_stale_seconds: number("STATS_STALE_SECONDS", 600.0)?,
            drain: Duration::from_secs(number("GATEWAY_DRAIN_SECONDS", 25)?),
            provider_hosts: list(&text("PROVIDER_HOST_ALLOWLIST", PROVIDER_HOSTS))
                .map(|h| h.to_lowercase())
                .collect(),
            provider_local_hosts: list(&text("PROVIDER_LOCAL_HOSTS", ""))
                .map(|h| h.to_lowercase())
                .collect(),
            public_endpoints: match text("CUSTOM_ENDPOINTS", "allowlist").as_str() {
                "allowlist" => false,
                "public" => true,
                _ => bail!("RELAY_CUSTOM_ENDPOINTS must be allowlist or public"),
            },
            mock_faults: match text("MOCK_FAULTS", "lab").as_str() {
                "lab" => FaultScope::Lab,
                "all" => FaultScope::All,
                _ => bail!("RELAY_MOCK_FAULTS must be lab or all"),
            },
            lab_enabled: flag("LAB_ENABLED", true)?,
            semantic_cache: flag("SEMANTIC_CACHE", true)?,
            semantic_cache_max_bytes: number("SEMANTIC_CACHE_MAX_BYTES", 33_554_432)?,
            otel_endpoint: text("OTEL_ENDPOINT", ""),
            otel_sample_ratio: number("OTEL_SAMPLE_RATIO", 1.0)?,
            metrics_token: text("METRICS_TOKEN", ""),
        };
        ensure!(settings.max_in_flight > 0, "RELAY_GATEWAY_MAX_IN_FLIGHT must be at least 1");
        ensure!(
            settings.max_image_body_bytes <= settings.image_memory_bytes,
            "RELAY_IMAGE_MEMORY_BYTES must hold at least one RELAY_MAX_IMAGE_BODY_BYTES"
        );
        ensure!(
            settings.max_image_body_bytes <= EDGE_BODY_BYTES,
            "RELAY_MAX_IMAGE_BODY_BYTES may not exceed 32000000, the limit of the edge proxy"
        );
        ensure!(settings.secret_key.len() >= 32, "RELAY_SECRET_KEY needs at least 32 characters");
        ensure!(
            settings.internal_key.len() >= 32,
            "RELAY_INTERNAL_KEY needs at least 32 characters"
        );
        ensure!(
            settings.internal_key != settings.secret_key,
            "RELAY_INTERNAL_KEY must differ from RELAY_SECRET_KEY"
        );
        if settings.environment == "production" {
            ensure!(
                !settings.metrics_token.is_empty(),
                "RELAY_METRICS_TOKEN is required in production"
            );
            ensure!(
                settings.mock_faults == FaultScope::Lab,
                "RELAY_MOCK_FAULTS=all is not allowed in production"
            );
        }
        Ok(settings)
    }
}
