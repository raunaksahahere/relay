//! Known providers and how their endpoints differ, read from the file the control plane uses.
//!
//! A preset is data. It picks a wire protocol and describes the differences that protocol's
//! adapter has to respect, so most providers need no code of their own.

use std::{
    collections::HashMap,
    sync::{Arc, LazyLock},
};

use serde::Deserialize;
use serde_json::Value;

/// The wire formats this gateway speaks. Every operation matches on it exhaustively, so a new
/// protocol does not compile until each operation has been decided for it.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Protocol {
    OpenAi,
    Anthropic,
    Gemini,
    Ollama,
    Mock,
}

impl Protocol {
    pub fn parse(kind: &str) -> Option<Self> {
        Some(match kind {
            "openai" => Self::OpenAi,
            "anthropic" => Self::Anthropic,
            "gemini" => Self::Gemini,
            "ollama" => Self::Ollama,
            "mock" => Self::Mock,
            _ => return None,
        })
    }

    pub fn name(self) -> &'static str {
        match self {
            Self::OpenAi => "openai",
            Self::Anthropic => "anthropic",
            Self::Gemini => "gemini",
            Self::Ollama => "ollama",
            Self::Mock => "mock",
        }
    }
}

/// How a credential travels. Only these headers can carry one.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "kebab-case")]
pub enum Auth {
    Bearer,
    ApiKey,
    XApiKey,
    XGoogApiKey,
    None,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TokenLimit {
    MaxTokens,
    MaxCompletionTokens,
}

/// Which switch keeps a provider's private reasoning out of requests that cannot carry it.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Reasoning {
    None,
    OpenAi,
    DeepSeek,
    OpenRouter,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum CallIds {
    Any,
    /// Mistral accepts only nine letters and digits.
    Alphanumeric9,
}

/// What an endpoint accepts beyond plain chat. The defaults assume as little as possible.
#[derive(Clone, Debug, PartialEq, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct Profile {
    /// Added to a base URL that does not end in a version already.
    pub path_prefix: String,
    pub token_limit: TokenLimit,
    /// Ask for token counts at the end of a stream (`stream_options`).
    pub stream_usage: bool,
    pub parallel_tool_calls: bool,
    pub strict_tools: bool,
    pub schema_with_stream: bool,
    pub schema_with_tools: bool,
    pub reasoning: Reasoning,
    pub tool_call_ids: CallIds,
    /// Tool results also name their function.
    pub tool_result_name: bool,
    /// The word that makes the model call some tool.
    pub forced_choice: String,
    /// The field that shortens embeddings.
    pub dimensions: String,
    /// The endpoint also has a Responses API that takes `store: false`.
    pub responses: bool,
    /// Accepts OpenAI's image parts. Which models read them is a fact about each model.
    pub image_parts: bool,
    /// Price of input written to the provider's cache, as a percentage of the input price.
    pub cache_write_percent: i64,
    /// The same for input that is kept for an hour.
    pub cache_write_long_percent: i64,
    /// Nothing is written unless a request marks what to keep.
    pub cache_on_request: bool,
    /// The provider is itself a router (OpenRouter): bound it and record what it chose.
    pub upstream_routing: bool,
}

impl Default for Profile {
    fn default() -> Self {
        Self {
            path_prefix: "/v1".into(),
            token_limit: TokenLimit::MaxTokens,
            stream_usage: false,
            parallel_tool_calls: false,
            strict_tools: false,
            schema_with_stream: true,
            schema_with_tools: true,
            reasoning: Reasoning::None,
            tool_call_ids: CallIds::Any,
            tool_result_name: false,
            forced_choice: "required".into(),
            dimensions: "dimensions".into(),
            responses: false,
            image_parts: false,
            cache_write_percent: 100,
            cache_write_long_percent: 100,
            cache_on_request: false,
            upstream_routing: false,
        }
    }
}

struct Preset {
    protocol: Protocol,
    auth: Auth,
    /// Kept as JSON so a deployment's own options can be laid over it.
    profile: Value,
}

static PRESETS: LazyLock<HashMap<String, Preset>> = LazyLock::new(|| {
    #[derive(Deserialize)]
    struct Entry {
        id: String,
        protocol: Protocol,
        auth: Vec<Auth>,
        profile: Value,
    }
    #[derive(Deserialize)]
    struct File {
        presets: Vec<Entry>,
    }
    let file: File = serde_json::from_str(include_str!("../../../api/app/presets.json"))
        .expect("presets.json is checked by a test");
    file.presets
        .into_iter()
        .map(|p| {
            let auth = p.auth.first().copied().unwrap_or(Auth::None);
            (p.id, Preset { protocol: p.protocol, auth, profile: p.profile })
        })
        .collect()
});

/// How to talk to one deployment: its protocol, credential header and compatibility profile.
#[derive(Clone, Debug)]
pub struct Dialect {
    pub protocol: Protocol,
    pub auth: Auth,
    pub profile: Arc<Profile>,
}

impl Dialect {
    /// None when the stored configuration is not understood; such a provider is never called.
    pub fn resolve(
        kind: &str,
        preset: Option<&str>,
        auth: Option<&str>,
        options: &Value,
    ) -> Option<Self> {
        let protocol = Protocol::parse(kind)?;
        if protocol == Protocol::Mock {
            let profile = Profile {
                parallel_tool_calls: true,
                strict_tools: true,
                responses: true,
                image_parts: true,
                ..Profile::default()
            };
            return Some(Self { protocol, auth: Auth::None, profile: Arc::new(profile) });
        }
        let found = PRESETS.get(preset.unwrap_or(kind)).filter(|p| p.protocol == protocol)?;
        let mut merged = found.profile.clone();
        for (key, value) in options.as_object()? {
            merged[key] = value.clone();
        }
        let auth = match auth {
            None => found.auth,
            Some(name) => serde_json::from_value(Value::from(name)).ok()?,
        };
        let profile = serde_json::from_value(merged).ok()?;
        Some(Self { protocol, auth, profile: Arc::new(profile) })
    }
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    #[test]
    fn every_preset_resolves() {
        for (id, preset) in PRESETS.iter() {
            let kind = preset.protocol.name();
            assert!(Dialect::resolve(kind, Some(id), None, &json!({})).is_some(), "{id}");
        }
    }

    #[test]
    fn rows_from_before_presets_use_the_one_named_like_their_protocol() {
        let openai = Dialect::resolve("openai", None, None, &json!({})).unwrap();
        assert_eq!(openai.auth, Auth::Bearer);
        assert_eq!(openai.profile.token_limit, TokenLimit::MaxCompletionTokens);
        assert_eq!(Dialect::resolve("ollama", None, None, &json!({})).unwrap().auth, Auth::None);
    }

    #[test]
    fn a_deployments_options_win_and_unknown_ones_are_refused() {
        let custom = |options| {
            Dialect::resolve("openai", Some("openai-compatible"), Some("api-key"), &options)
        };
        let found = custom(json!({"stream_usage": true})).unwrap();
        assert!(found.profile.stream_usage);
        assert_eq!(found.auth, Auth::ApiKey);
        assert!(custom(json!({"surprise": 1})).is_none());
        assert!(Dialect::resolve("anthropic", Some("groq"), None, &json!({})).is_none());
    }
}
