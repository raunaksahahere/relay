//! The provider contract. Everything vendor-specific stays behind this module.

mod anthropic;
mod http;
mod mock;
mod ollama;
mod openai;

use std::{pin::Pin, sync::Arc, time::Duration};

use futures_util::Stream;
use uuid::Uuid;

use crate::{config::Settings, redact::redact, state::Store};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ErrorClass {
    RateLimited,
    Unavailable,
    Connection,
    Timeout,
    InvalidCredentials,
    InvalidRequest,
    Unsupported,
    ContentPolicy,
    Internal,
}

impl ErrorClass {
    pub fn name(self) -> &'static str {
        match self {
            Self::RateLimited => "rate_limited",
            Self::Unavailable => "unavailable",
            Self::Connection => "connection",
            Self::Timeout => "timeout",
            Self::InvalidCredentials => "invalid_credentials",
            Self::InvalidRequest => "invalid_request",
            Self::Unsupported => "unsupported_capability",
            Self::ContentPolicy => "content_policy",
            Self::Internal => "internal",
        }
    }
}

/// A normalized upstream failure.
///
/// `may_have_executed` is true when the provider could have run (and billed) the request even
/// though no usable answer arrived. Such attempts are never repeated blindly and are charged
/// conservatively.
#[derive(Clone, Debug, PartialEq)]
pub struct ProviderError {
    pub kind: ErrorClass,
    pub message: String,
    pub status: Option<u16>,
    pub retry_after: Option<f64>,
    pub may_have_executed: bool,
}

impl ProviderError {
    pub fn new(kind: ErrorClass, message: impl AsRef<str>) -> Self {
        Self {
            kind,
            message: redact(message.as_ref()).chars().take(300).collect(),
            status: None,
            retry_after: None,
            may_have_executed: false,
        }
    }

    pub fn ambiguous(kind: ErrorClass, message: impl AsRef<str>) -> Self {
        Self { may_have_executed: true, ..Self::new(kind, message) }
    }

    pub fn status(mut self, status: u16) -> Self {
        self.status = Some(status);
        self
    }

    fn retry_after(mut self, seconds: Option<f64>) -> Self {
        self.retry_after = seconds;
        self
    }

    /// Failures that say something about provider health and count toward opening the circuit.
    /// Rate limits do not: the provider is up, it only refuses this account for now.
    pub fn is_breaker_failure(&self) -> bool {
        use ErrorClass::{Connection, Internal, Timeout, Unavailable};
        matches!(self.kind, Unavailable | Connection | Timeout | Internal)
    }

    /// Never when the first try may already have run and been billed.
    pub fn can_retry_same(&self) -> bool {
        (self.is_breaker_failure() || self.kind == ErrorClass::RateLimited)
            && !self.may_have_executed
    }

    /// A refusal of the request itself ends it: trying another provider would route around a
    /// client error or a safety decision.
    pub fn can_fall_back(&self, fallback_on_ambiguous: bool) -> bool {
        !matches!(self.kind, ErrorClass::InvalidRequest | ErrorClass::ContentPolicy)
            && (fallback_on_ambiguous || !self.may_have_executed)
    }
}

fn truncated_stream() -> ProviderError {
    ProviderError::ambiguous(ErrorClass::Connection, "Provider stream ended before completion")
}

#[derive(Clone, Debug)]
pub struct ChatMessage {
    pub role: &'static str,
    pub content: String,
}

#[derive(Clone, Debug)]
pub struct ProviderRequest {
    pub model: String,
    pub messages: Vec<ChatMessage>,
    pub max_tokens: i64,
    pub temperature: Option<f64>,
    pub stop: Vec<String>,
}

#[derive(Clone, Debug)]
pub struct CallContext {
    pub provider_id: Uuid,
    pub slug: String,
    pub base_url: Option<String>,
    pub api_key: Option<String>,
    /// Whether a simulated provider may act on an injected fault.
    pub faults: bool,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Usage {
    pub input_tokens: i64,
    pub output_tokens: i64,
}

#[derive(Clone, Debug, PartialEq)]
pub struct Completion {
    pub text: String,
    pub finish_reason: &'static str,
    pub usage: Option<Usage>,
}

/// One normalized stream step; only the fields that apply are set.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct StreamEvent {
    pub text: String,
    pub finish_reason: Option<&'static str>,
    pub usage: Option<Usage>,
}

impl StreamEvent {
    fn text(text: impl Into<String>) -> Self {
        Self { text: text.into(), ..Self::default() }
    }

    fn finish(reason: &'static str, usage: Option<Usage>) -> Self {
        Self { finish_reason: Some(reason), usage, ..Self::default() }
    }

    fn usage(usage: Option<Usage>) -> Self {
        Self { usage, ..Self::default() }
    }
}

/// Dropping the stream closes the connection to the provider.
pub type Events = Pin<Box<dyn Stream<Item = Result<StreamEvent, ProviderError>> + Send>>;

/// Adapters are stateless and share one pooled HTTP client.
pub struct Providers {
    http: http::Http,
    store: Store,
}

impl Providers {
    pub fn new(settings: &Settings, store: Store) -> anyhow::Result<Self> {
        let client = reqwest::Client::builder()
            .user_agent("relay-gateway")
            .connect_timeout(Duration::from_secs(5))
            .pool_max_idle_per_host(100)
            .redirect(reqwest::redirect::Policy::none()) // a redirect could leave the allowlist
            .retry(reqwest::retry::never()) // the pipeline alone decides what may be repeated
            .no_proxy()
            .build()?;
        Ok(Self { http: http::Http::new(client, settings.provider_hosts.clone()), store })
    }

    pub async fn chat(
        &self,
        kind: &str,
        req: &ProviderRequest,
        ctx: &CallContext,
    ) -> Result<Completion, ProviderError> {
        match kind {
            "openai" => openai::chat(&self.http, req, ctx).await,
            "anthropic" => anthropic::chat(&self.http, req, ctx).await,
            "ollama" => ollama::chat(&self.http, req, ctx).await,
            "mock" => mock::chat(&self.store, req, ctx).await,
            _ => Err(unknown_kind()),
        }
    }

    pub fn stream(&self, kind: &str, req: ProviderRequest, ctx: CallContext) -> Events {
        match kind {
            "openai" => openai::stream(self.http.clone(), req, ctx),
            "anthropic" => anthropic::stream(self.http.clone(), req, ctx),
            "ollama" => ollama::stream(self.http.clone(), req, ctx),
            "mock" => mock::stream(self.store.clone(), req, ctx),
            _ => Box::pin(futures_util::stream::iter([Err(unknown_kind())])),
        }
    }
}

fn unknown_kind() -> ProviderError {
    ProviderError::new(ErrorClass::Unsupported, "This provider kind is not supported")
}

pub type SharedProviders = Arc<Providers>;
