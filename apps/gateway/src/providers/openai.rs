//! The OpenAI Chat Completions and Embeddings wire format.
//!
//! OpenAI, Groq, Mistral, DeepSeek, Together, OpenRouter, vLLM, LM Studio and endpoints that
//! teams configure themselves all speak it, with differences. Those differences are data (the
//! `Profile` of a deployment's preset), not separate adapters. What a deployment cannot do is
//! refused by routing before a request gets here; nothing is dropped silently.
//!
//! Contracts: <https://developers.openai.com/api/reference/resources/chat> read on 2026-12-25;
//! the others are listed in `docs/providers/`, read on 2026-12-28.

use futures_util::StreamExt;
use reqwest::header::HeaderMap;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use super::{
    CallContext, ChatMessage, Completion, EmbeddingCall, Embeddings, ErrorClass, Events, Part,
    ProviderError, ProviderRequest, StreamEvent, ToolCall, ToolDelta, Usage, checked_vectors,
    http::{Http, retry_after},
    new_call_id,
    preset::{CallIds, Profile, Reasoning, TokenLimit},
    truncated_stream,
};

/// The path below the base URL. A base URL that already ends in a version ("/v1",
/// "/openai/v1") is used as it is; any other gets the preset's prefix.
pub(super) fn path(ctx: &CallContext, resource: &str) -> String {
    let base = ctx.base_url.as_deref().unwrap_or("").trim_end_matches('/');
    let last = base.rsplit('/').next().unwrap_or("");
    let versioned =
        last.strip_prefix('v').is_some_and(|v| v.starts_with(|c: char| c.is_ascii_digit()));
    // A host such as "v1.example.com" is not a version.
    let versioned = versioned && base.split("://").nth(1).is_some_and(|rest| rest.contains('/'));
    if versioned {
        resource.to_owned()
    } else {
        format!("{}{resource}", ctx.dialect.profile.path_prefix)
    }
}

/// Mistral takes only nine letters and digits. The same ID always becomes the same one, so
/// calls and results keep matching.
fn call_id(id: &str, profile: &Profile) -> String {
    let fits = id.len() == 9 && id.bytes().all(|b| b.is_ascii_alphanumeric());
    if profile.tool_call_ids == CallIds::Any || fits {
        return id.to_owned();
    }
    hex::encode(Sha256::digest(id))[..9].to_owned()
}

fn content(m: &ChatMessage) -> Value {
    if m.parts.is_empty() {
        return json!(m.content);
    }
    let parts = m.parts.iter().map(|part| match part {
        Part::Text(text) => json!({"type": "text", "text": text}),
        Part::Image(image) => json!({
            "type": "image_url",
            "image_url": {"url": image.data_url(), "detail": image.facts.detail.name()},
        }),
    });
    parts.collect()
}

fn message(req: &ProviderRequest, m: &ChatMessage, profile: &Profile) -> Value {
    let mut out = json!({"role": m.role, "content": content(m)});
    if !m.tool_calls.is_empty() {
        if m.content.is_empty() {
            out["content"] = Value::Null;
        }
        let calls = m.tool_calls.iter().map(|call| {
            let mut plain = call.to_plain();
            plain["id"] = json!(call_id(&call.id, profile));
            plain
        });
        out["tool_calls"] = calls.collect();
    }
    if let Some(id) = &m.tool_call_id {
        out["tool_call_id"] = json!(call_id(id, profile));
        if profile.tool_result_name {
            out["name"] = json!(req.tool_name(id));
        }
    }
    out
}

fn payload(req: &ProviderRequest, stream: bool, profile: &Profile) -> Value {
    let messages: Vec<_> = req.messages.iter().map(|m| message(req, m, profile)).collect();
    let limit = match profile.token_limit {
        // max_tokens is deprecated at OpenAI; this limit also covers reasoning tokens.
        TokenLimit::MaxCompletionTokens => "max_completion_tokens",
        TokenLimit::MaxTokens => "max_tokens",
    };
    let mut body = json!({"model": req.model, "messages": messages, limit: req.max_tokens});
    let openai = profile.reasoning == Reasoning::OpenAi;
    if let Some(temperature) = req.temperature {
        body["temperature"] = json!(temperature);
        if openai {
            // A custom temperature is only accepted with reasoning off. Models that cannot turn
            // it off are marked supports_temperature=false in the catalog.
            body["reasoning_effort"] = json!("none");
        }
    }
    if !req.stop.is_empty() {
        body["stop"] = json!(req.stop);
    }
    if !req.tools.is_empty() {
        body["tools"] = json!(req.tools);
        if openai {
            // Chat Completions accepts function tools from the GPT-6 family only with reasoning
            // off. Models that refuse even then are marked supports_tools=false.
            body["reasoning_effort"] = json!("none");
        }
    }
    if let Some(choice) = &req.tool_choice {
        body["tool_choice"] =
            if choice == "required" { json!(profile.forced_choice) } else { choice.clone() };
    }
    if let Some(parallel) = req.parallel_tool_calls {
        body["parallel_tool_calls"] = json!(parallel);
    }
    if let Some(format) = &req.response_format {
        body["response_format"] = format.clone();
    }
    match profile.reasoning {
        // With thinking on, DeepSeek refuses forced tool calls and wants its private reasoning
        // sent back with every tool result.
        Reasoning::DeepSeek => body["thinking"] = json!({"type": "disabled"}),
        Reasoning::OpenRouter => body["reasoning"] = json!({"exclude": true}),
        Reasoning::OpenAi | Reasoning::None => {}
    }
    if profile.upstream_routing {
        // The router may not repeat a call on its own, drop a parameter, or pay more than the
        // price the budget reservation was made with.
        let mut rules = json!({"allow_fallbacks": false, "require_parameters": true});
        if let Some((input, output)) = req.max_price {
            let usd = |micro: i64| micro as f64 / 1e6;
            rules["max_price"] = json!({"prompt": usd(input), "completion": usd(output)});
        }
        body["provider"] = rules;
    }
    if stream {
        body["stream"] = json!(true);
        if profile.stream_usage {
            body["stream_options"] = json!({"include_usage": true});
        }
    }
    body
}

/// Why the model stopped. Some reasons mean the provider gave up, after billing for the start.
fn finish(reason: Option<&str>) -> Result<&'static str, ProviderError> {
    Ok(match reason {
        Some("length" | "model_length") => "length",
        Some("content_filter") => "content_filter",
        Some("tool_calls" | "function_call") => "tool_calls",
        Some("error" | "aborted" | "insufficient_system_resource") => {
            return Err(ProviderError::ambiguous(
                ErrorClass::Unavailable,
                "The provider stopped before the answer was complete",
            ));
        }
        _ => "stop",
    })
}

fn usage(raw: &Value, profile: &Profile) -> Option<Usage> {
    let cached = [
        &raw["prompt_tokens_details"]["cached_tokens"],
        &raw["prompt_cache_hit_tokens"],
        &raw["cached_tokens"],
    ];
    // Under the caller's own upstream key the figure covers only the router's fee.
    let reported = raw["cost"]
        .as_f64()
        .filter(|c| profile.upstream_routing && *c >= 0.0 && raw["is_byok"] != json!(true));
    // completion_tokens already includes reasoning tokens.
    Some(Usage {
        input_tokens: raw.get("prompt_tokens")?.as_i64()?,
        output_tokens: raw["completion_tokens"].as_i64().unwrap_or(0),
        cached_tokens: cached.iter().find_map(|v| v.as_i64()).unwrap_or(0),
        cache_write_long_tokens: 0,
        cache_write_tokens: raw["prompt_tokens_details"]["cache_write_tokens"]
            .as_i64()
            .unwrap_or(0),
        // Rounded up to a microdollar, after dropping the noise of the binary fraction.
        reasoning_tokens: raw["completion_tokens_details"]["reasoning_tokens"]
            .as_i64()
            .unwrap_or(0),
        reported_micro: reported.map(|usd| ((usd * 1e9).round() / 1e3).ceil() as i64),
    })
}

/// Text sent as a string or as parts. Reasoning parts and fields are private to the provider's
/// protocol and are left out.
fn text_of(content: &Value) -> Option<String> {
    let found = match content {
        Value::String(s) => s.clone(),
        Value::Array(parts) => parts
            .iter()
            .filter(|p| p["type"] == "text")
            .filter_map(|p| p["text"].as_str())
            .collect(),
        _ => return None,
    };
    (!found.is_empty()).then_some(found)
}

/// The first non-empty of the answer and a refusal, both of which are shown to the caller.
fn words(message: &Value) -> Option<String> {
    ["content", "refusal"].iter().find_map(|k| text_of(&message[*k]))
}

fn arguments(function: &Value) -> Option<String> {
    match &function["arguments"] {
        Value::String(s) => Some(s.clone()),
        found @ Value::Object(_) => Some(found.to_string()),
        _ => None,
    }
}

fn unexpected() -> ProviderError {
    ProviderError::ambiguous(ErrorClass::Internal, "Unexpected response shape")
}

/// An error sent with HTTP 200, for the whole answer or for its only choice.
fn embedded_error(body: &Value) -> Option<ProviderError> {
    let holder = [body, &body["choices"][0]].into_iter().find(|b| !b["error"].is_null())?;
    let status = holder["error"]["code"].as_u64().and_then(|c| u16::try_from(c).ok());
    Some(normalize(status.filter(|s| *s >= 400).unwrap_or(500), holder, &HeaderMap::new()))
}

pub async fn chat(
    http: &Http,
    req: &ProviderRequest,
    ctx: &CallContext,
) -> Result<Completion, ProviderError> {
    let profile = &ctx.dialect.profile;
    let sent = payload(req, false, profile);
    let body = http.json(&path(ctx, "/chat/completions"), ctx, vec![], &sent, normalize).await?;
    if let Some(error) = embedded_error(&body) {
        return Err(error);
    }
    let choice = &body["choices"][0];
    let message = &choice["message"];
    if !message.is_object() {
        return Err(unexpected());
    }
    let refused = message["refusal"].as_str().is_some_and(|r| !r.is_empty());
    let calls = message["tool_calls"].as_array().into_iter().flatten().map(|c| {
        Some(ToolCall {
            id: c["id"].as_str().filter(|i| !i.is_empty()).map_or_else(new_call_id, str::to_owned),
            name: c["function"]["name"].as_str()?.to_owned(),
            arguments: arguments(&c["function"])?,
            signature: None,
            reasoning: vec![],
        })
    });
    Ok(Completion {
        tool_calls: calls.collect::<Option<Vec<_>>>().ok_or_else(unexpected)?,
        text: words(message).unwrap_or_default(),
        finish_reason: if refused {
            "content_filter"
        } else {
            finish(choice["finish_reason"].as_str())?
        },
        usage: usage(&body["usage"], profile),
        upstream: upstream(&body, profile),
        refusal: refused,
        items: vec![],
        raw: None,
    })
}

/// The company that ran the model, if the provider only passed the request on.
fn upstream(body: &Value, profile: &Profile) -> Option<String> {
    let name = body["provider"].as_str().filter(|_| profile.upstream_routing)?;
    Some(name.chars().take(80).collect())
}

pub fn stream(http: Http, req: ProviderRequest, ctx: CallContext) -> Events {
    Box::pin(async_stream::try_stream! {
        let profile = ctx.dialect.profile.clone();
        let (mut finished, mut named, mut started) = (false, false, false);
        // Servers that leave out the index send whole calls: each new ID is a new call.
        let mut last_index = 0;
        let mut seen = 0;
        let sent = payload(&req, true, &profile);
        let path = path(&ctx, "/chat/completions");
        let chunks = http.sse(path, ctx, vec![], sent, normalize);
        tokio::pin!(chunks);
        while let Some(chunk) = chunks.next().await {
            let chunk = chunk?;
            if let Some(mut error) = embedded_error(&chunk) {
                // Once the answer has started it may be billed.
                error.may_have_executed |= started;
                Err(error)?;
            }
            started = true;
            if !named && let Some(upstream) = upstream(&chunk, &profile) {
                named = true;
                yield StreamEvent { upstream: Some(upstream), ..StreamEvent::default() };
            }
            for choice in chunk["choices"].as_array().into_iter().flatten() {
                if let Some(text) = words(&choice["delta"]) {
                    let refusal = text_of(&choice["delta"]["content"]).is_none();
                    yield StreamEvent { refusal, ..StreamEvent::text(text) };
                }
                for call in choice["delta"]["tool_calls"].as_array().into_iter().flatten() {
                    let function = &call["function"];
                    let id = call["id"].as_str().filter(|i| !i.is_empty()).map(str::to_owned);
                    let index = match call["index"].as_u64() {
                        Some(index) => index as usize,
                        None if id.is_some() => seen,
                        None => last_index,
                    };
                    let first = index >= seen;
                    seen = seen.max(index + 1);
                    last_index = index;
                    yield StreamEvent::tool(ToolDelta {
                        index,
                        arguments: arguments(function).unwrap_or_default(),
                        id: id.or_else(|| first.then(new_call_id)),
                        name: function["name"].as_str().filter(|n| !n.is_empty()).map(str::to_owned),
                        signature: None,
                        reasoning: vec![],
                    });
                }
                if let Some(reason) = choice["finish_reason"].as_str().filter(|_| !finished) {
                    finished = true;
                    yield StreamEvent::finish(finish(Some(reason))?, None);
                }
            }
            if chunk["usage"].is_object() {
                yield StreamEvent::usage(usage(&chunk["usage"], &profile));
            }
        }
        if !finished {
            Err(truncated_stream())?;
        }
    })
}

pub async fn embed(
    http: &Http,
    req: &EmbeddingCall,
    ctx: &CallContext,
) -> Result<Embeddings, ProviderError> {
    let profile = &ctx.dialect.profile;
    let mut payload = json!({"model": req.model, "input": req.inputs, "encoding_format": "float"});
    if let Some(dimensions) = req.dimensions {
        payload[profile.dimensions.as_str()] = json!(dimensions);
    }
    let body = http.json(&path(ctx, "/embeddings"), ctx, vec![], &payload, normalize).await?;
    if let Some(error) = embedded_error(&body) {
        return Err(error);
    }
    let mut rows: Vec<&Value> = body["data"].as_array().into_iter().flatten().collect();
    rows.sort_by_key(|r| r["index"].as_u64().unwrap_or(0));
    Ok(Embeddings {
        vectors: checked_vectors(rows.iter().map(|r| &r["embedding"]), req.inputs.len())?,
        usage: usage(&body["usage"], profile),
    })
}

/// The words of an error, wherever this family of servers puts them.
fn error_message(body: &Value) -> Option<&str> {
    let detail = &body["detail"];
    [
        &body["error"]["message"],
        &body["error"],
        &body["message"],
        detail,
        &detail["message"],
        &detail[0]["msg"],
    ]
    .into_iter()
    .find_map(|v| v.as_str().filter(|m| !m.is_empty()))
}

pub(super) fn normalize(status: u16, body: &Value, headers: &HeaderMap) -> ProviderError {
    use ErrorClass as E;
    let error = if body["error"].is_object() { &body["error"] } else { body };
    let (code, kind) = (error["code"].as_str().unwrap_or(""), error["type"].as_str().unwrap_or(""));
    let message = error_message(body)
        .map_or_else(|| format!("The provider returned HTTP {status}"), str::to_owned);
    // 429 codes that mean the account is out of money or quota: waiting will not help.
    let billing = matches!(
        code,
        "credit_balance_exhausted"
            | "organization_spend_limit_exceeded"
            | "project_spend_limit_exceeded"
            | "api_key_spend_limit_exceeded"
            | "organization_usage_limit_exceeded"
            | "insufficient_quota"
    ) || kind == "insufficient_quota"
        || status == 402;
    let metadata = &error["metadata"];
    let policy = ["misalignment_policy_violation", "content_policy_violation", "content_filter"]
        .contains(&code)
        || (status == 403
            && (metadata["reasons"].is_array() || metadata["flagged_input"].is_string()));
    let (class, message) = if policy {
        (E::ContentPolicy, message)
    } else if billing {
        (E::InvalidCredentials, "The provider account is out of credit or quota".to_owned())
    } else {
        let class = match status {
            401 | 403 => E::InvalidCredentials,
            // 498: Groq's flex capacity is used up.
            _ if status == 429 || status == 498 || kind == "rate_limit_error" => E::RateLimited,
            // 524 and 529: overloaded, at Together and OpenRouter.
            _ if (502..=504).contains(&status)
                || matches!(status, 524 | 529)
                || kind == "service_unavailable_error" =>
            {
                E::Unavailable
            }
            500.. => E::Internal,
            408 => E::Timeout,
            _ if code == "unsupported_parameter" || status == 404 => E::Unsupported,
            _ => E::InvalidRequest,
        };
        (class, message)
    };
    ProviderError::new(class, message).status(status).retry_after(retry_after(headers))
}
