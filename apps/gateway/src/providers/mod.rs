//! The provider contract. Everything vendor-specific stays behind this module.

mod anthropic;
mod http;
mod mock;
mod ollama;
mod openai;

use std::{pin::Pin, sync::Arc, time::Duration};

use futures_util::Stream;
use serde_json::Value;
use uuid::Uuid;

pub use crate::schema::ToolCall;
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

#[derive(Clone, Debug, Default)]
pub struct ChatMessage {
    pub role: &'static str,
    pub content: String,
    pub tool_calls: Vec<ToolCall>,
    pub tool_call_id: Option<String>,
}

#[derive(Clone, Debug, Default)]
pub struct ProviderRequest {
    pub model: String,
    pub messages: Vec<ChatMessage>,
    pub max_tokens: i64,
    pub temperature: Option<f64>,
    pub stop: Vec<String>,
    /// OpenAI-shaped, as the client sent them; each adapter translates.
    pub tools: Vec<Value>,
    pub tool_choice: Option<Value>,
    pub parallel_tool_calls: Option<bool>,
    /// None means ordinary text.
    pub response_format: Option<Value>,
}

impl ProviderRequest {
    /// The function a call named, for providers that match results to calls by name.
    pub fn tool_name(&self, call_id: &str) -> &str {
        let calls = self.messages.iter().flat_map(|m| &m.tool_calls);
        calls.filter(|c| c.id == call_id).map(|c| c.name.as_str()).next_back().unwrap_or("")
    }
}

#[derive(Clone, Debug, Default)]
pub struct EmbeddingCall {
    pub model: String,
    pub inputs: Vec<String>,
    pub dimensions: Option<i64>,
}

#[derive(Clone, Debug, PartialEq)]
pub struct Embeddings {
    pub vectors: Vec<Vec<f64>>,
    pub usage: Option<Usage>,
}

/// One numeric vector per input, or the call failed after it may have been billed.
fn checked_vectors<'a>(
    rows: impl Iterator<Item = &'a Value>,
    expected: usize,
) -> Result<Vec<Vec<f64>>, ProviderError> {
    let vector = |row: &Value| -> Option<Vec<f64>> {
        let values = row.as_array().filter(|v| !v.is_empty())?;
        values.iter().map(Value::as_f64).collect()
    };
    let vectors: Option<Vec<_>> = rows.map(vector).collect();
    vectors.filter(|v| v.len() == expected).ok_or_else(|| {
        ProviderError::ambiguous(ErrorClass::Internal, "Provider returned unusable embeddings")
    })
}

/// A piece of a streamed tool call. `id` and `name` arrive once, on the first piece.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct ToolDelta {
    pub index: usize,
    pub arguments: String,
    pub id: Option<String>,
    pub name: Option<String>,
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
    pub tool_calls: Vec<ToolCall>,
}

/// One normalized stream step; only the fields that apply are set.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct StreamEvent {
    pub text: String,
    pub finish_reason: Option<&'static str>,
    pub usage: Option<Usage>,
    pub tool: Option<ToolDelta>,
}

impl StreamEvent {
    fn tool(delta: ToolDelta) -> Self {
        Self { tool: Some(delta), ..Self::default() }
    }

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

    pub async fn embed(
        &self,
        kind: &str,
        req: &EmbeddingCall,
        ctx: &CallContext,
    ) -> Result<Embeddings, ProviderError> {
        match kind {
            "openai" => openai::embed(&self.http, req, ctx).await,
            "ollama" => ollama::embed(&self.http, req, ctx).await,
            "mock" => mock::embed(&self.store, req, ctx).await,
            "anthropic" => Err(ProviderError::new(
                ErrorClass::Unsupported,
                "This provider has no embeddings endpoint",
            )),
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
