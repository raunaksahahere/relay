//! The provider contract. Everything vendor-specific stays behind this module.

mod anthropic;
mod gemini;
mod http;
pub(crate) mod mock;
mod ollama;
mod openai;
mod outbound;
pub mod preset;
mod responses;

use std::{pin::Pin, sync::Arc};

use futures_util::Stream;
use serde_json::Value;
use uuid::Uuid;

pub use self::gemini::made_by_gemini;
use self::{
    outbound::Outbound,
    preset::{Dialect, Protocol},
};
pub use crate::schema::{Part, ToolCall};
use crate::{config::Settings, redact::redact, state::Store};

/// Which of a deployment's generation APIs an attempt uses.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum Wire {
    /// The provider's ordinary one: Chat Completions, Messages, generateContent, /api/chat.
    #[default]
    Chat,
    Responses,
    /// Anthropic's Messages API with the client's own body.
    Messages,
}

impl Wire {
    pub fn name(self) -> &'static str {
        match self {
            Self::Chat => "chat",
            Self::Responses => "responses",
            Self::Messages => "messages",
        }
    }
}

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
    /// Text and images in order; empty when there is no image.
    pub parts: Vec<Part>,
    pub tool_calls: Vec<ToolCall>,
    pub tool_call_id: Option<String>,
    /// Sealed reasoning, for the Responses API only. Such a message holds nothing else.
    pub reasoning: Option<String>,
    pub phase: Option<&'static str>,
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
    /// The configured price (input, output), as a ceiling for providers that route on price.
    pub max_price: Option<(i64, i64)>,
    pub wire: Wire,
    pub effort: Option<&'static str>,
    /// The first message is a Responses request's `instructions`.
    pub instructions: bool,
    /// What to send on the Messages wire, instead of the translated fields above.
    pub native: Option<Arc<crate::messages::Native>>,
    /// Tools without `strict` came from Chat Completions, where that means not strict.
    pub loose_tools: bool,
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
    /// Opaque state some providers need back with the call (Gemini's thought signature).
    pub signature: Option<String>,
    /// Sealed reasoning that came before this call.
    pub reasoning: Vec<String>,
}

#[derive(Clone, Debug)]
pub struct CallContext {
    pub provider_id: Uuid,
    pub slug: String,
    pub dialect: Dialect,
    pub base_url: Option<String>,
    pub api_key: Option<String>,
    pub connect_timeout_ms: i32,
    /// Whether a simulated provider may act on an injected fault.
    pub faults: bool,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Usage {
    pub input_tokens: i64,
    pub output_tokens: i64,
    /// Part of `input_tokens`, billed at the cached rate where one is configured.
    pub cached_tokens: i64,
    /// Part of `input_tokens`, for which some providers charge more.
    pub cache_write_tokens: i64,
    /// Part of `cache_write_tokens`: those kept for an hour, which cost more again.
    pub cache_write_long_tokens: i64,
    /// Part of `output_tokens`, where the provider reports it.
    pub reasoning_tokens: i64,
    /// The provider's own statement of what the call cost.
    pub reported_micro: Option<i64>,
}

#[derive(Clone, Debug, PartialEq)]
pub struct Completion {
    pub text: String,
    pub finish_reason: &'static str,
    pub usage: Option<Usage>,
    pub tool_calls: Vec<ToolCall>,
    /// Who ran the model, when the provider is itself a router.
    pub upstream: Option<String>,
    /// The text is the model's refusal.
    pub refusal: bool,
    /// The answer item by item, from an API that has items.
    pub items: Vec<StreamEvent>,
    /// The provider's own answer, on the Messages wire.
    pub raw: Option<Value>,
}

impl Completion {
    /// The answer as the steps a stream would have sent, without the final one.
    pub fn steps(&self) -> Vec<StreamEvent> {
        if !self.items.is_empty() {
            return self.items.clone();
        }
        let mut out = vec![];
        if !self.text.is_empty() {
            out.push(StreamEvent {
                text: self.text.clone(),
                refusal: self.refusal,
                ..StreamEvent::default()
            });
        }
        out.extend(self.tool_calls.iter().enumerate().map(|(index, call)| {
            StreamEvent::tool(ToolDelta {
                index,
                arguments: call.arguments.clone(),
                id: Some(call.id.clone()),
                name: Some(call.name.clone()),
                signature: None,
                reasoning: vec![],
            })
        }));
        out
    }
}

/// The start or end of an output item, from an API that has items.
#[derive(Clone, Debug, PartialEq)]
pub enum Item {
    Message {
        phase: Option<&'static str>,
    },
    ReasoningStarted,
    /// Sealed, ready to be handed to the client.
    Reasoning {
        sealed: String,
    },
}

/// One normalized stream step; only the fields that apply are set.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct StreamEvent {
    pub text: String,
    pub finish_reason: Option<&'static str>,
    pub usage: Option<Usage>,
    pub tool: Option<ToolDelta>,
    pub upstream: Option<String>,
    pub refusal: bool,
    pub item: Option<Item>,
    /// The provider's own event, on the Messages wire.
    pub raw: Option<Value>,
    /// How much was generated that no other field shows: thinking, in bytes.
    pub hidden: usize,
}

impl StreamEvent {
    fn item(item: Item) -> Self {
        Self { item: Some(item), ..Self::default() }
    }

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

/// An ID for a tool call the provider did not name.
fn new_call_id() -> String {
    format!("call_{}", &Uuid::new_v4().simple().to_string()[..24])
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
        Ok(Self { http: http::Http::new(Outbound::new(settings))?, store })
    }

    pub async fn chat(
        &self,
        req: &ProviderRequest,
        ctx: &CallContext,
    ) -> Result<Completion, ProviderError> {
        match ctx.dialect.protocol {
            Protocol::OpenAi if req.wire == Wire::Responses => {
                responses::create(&self.http, req, ctx).await
            }
            Protocol::OpenAi => openai::chat(&self.http, req, ctx).await,
            Protocol::Anthropic => anthropic::chat(&self.http, req, ctx).await,
            Protocol::Gemini => gemini::chat(&self.http, req, ctx).await,
            Protocol::Ollama => ollama::chat(&self.http, req, ctx).await,
            Protocol::Mock => mock::chat(&self.store, req, ctx).await,
        }
    }

    /// Input tokens as the provider counts them. Only Anthropic has a free endpoint for it.
    pub async fn count_tokens(
        &self,
        native: &crate::messages::Native,
        payload: &Value,
        ctx: &CallContext,
    ) -> Result<i64, ProviderError> {
        match ctx.dialect.protocol {
            Protocol::Anthropic => anthropic::count(&self.http, native, payload, ctx).await,
            _ => Err(ProviderError::new(ErrorClass::Unsupported, "No token counting")),
        }
    }

    pub async fn embed(
        &self,
        req: &EmbeddingCall,
        ctx: &CallContext,
    ) -> Result<Embeddings, ProviderError> {
        match ctx.dialect.protocol {
            Protocol::OpenAi => openai::embed(&self.http, req, ctx).await,
            Protocol::Gemini => gemini::embed(&self.http, req, ctx).await,
            Protocol::Ollama => ollama::embed(&self.http, req, ctx).await,
            Protocol::Mock => mock::embed(&self.store, req, ctx).await,
            Protocol::Anthropic => Err(ProviderError::new(
                ErrorClass::Unsupported,
                "This provider has no embeddings endpoint",
            )),
        }
    }

    pub fn stream(&self, req: ProviderRequest, ctx: CallContext) -> Events {
        match ctx.dialect.protocol {
            Protocol::OpenAi if req.wire == Wire::Responses => {
                responses::stream(self.http.clone(), req, ctx)
            }
            Protocol::OpenAi => openai::stream(self.http.clone(), req, ctx),
            Protocol::Anthropic => anthropic::stream(self.http.clone(), req, ctx),
            Protocol::Gemini => gemini::stream(self.http.clone(), req, ctx),
            Protocol::Ollama => ollama::stream(self.http.clone(), req, ctx),
            Protocol::Mock => mock::stream(self.store.clone(), req, ctx),
        }
    }
}

pub type SharedProviders = Arc<Providers>;
