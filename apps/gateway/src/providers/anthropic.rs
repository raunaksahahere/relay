//! Anthropic Messages API, version 2026-10-21.
//!
//! Contract: <https://platform.claude.com/docs/en/api/errors> and the streaming guide, as
//! implemented and read for the Python adapter on 2026-12-25. This API version rejects
//! temperature, so the catalog marks these models supports_temperature=false.

use futures_util::StreamExt;
use reqwest::header::HeaderMap;
use serde_json::{Map, Value, json};

use super::{
    CallContext, Completion, ErrorClass, Events, ProviderError, ProviderRequest, StreamEvent,
    Usage,
    http::{Headers, Http, retry_after},
    truncated_stream,
};

const PATH: &str = "/v1/messages";
const API_VERSION: &str = "2026-10-21";

fn headers(ctx: &CallContext) -> Headers {
    vec![
        ("x-api-key", ctx.api_key.clone().unwrap_or_default()),
        ("anthropic-version", API_VERSION.to_owned()),
    ]
}

fn payload(req: &ProviderRequest, stream: bool) -> Value {
    let (system, rest): (Vec<_>, Vec<_>) = req.messages.iter().partition(|m| m.role == "system");
    let messages: Vec<_> =
        rest.iter().map(|m| json!({"role": m.role, "content": m.content})).collect();
    let mut body = json!({"model": req.model, "max_tokens": req.max_tokens, "messages": messages});
    let system = system.iter().map(|m| m.content.as_str()).collect::<Vec<_>>().join("\n\n");
    if !system.is_empty() {
        body["system"] = json!(system);
    }
    if !req.stop.is_empty() {
        body["stop_sequences"] = json!(req.stop);
    }
    if stream {
        body["stream"] = json!(true);
    }
    body
}

fn finish(reason: Option<&str>) -> &'static str {
    match reason {
        Some("max_tokens" | "model_context_window_exceeded") => "length",
        Some("refusal") => "content_filter",
        _ => "stop",
    }
}

fn usage(raw: &Map<String, Value>) -> Option<Usage> {
    raw.get("input_tokens")?;
    let count = |k| raw.get(k).and_then(Value::as_i64).unwrap_or(0);
    // Relay never enables prompt caching; if cached counts appear they are billed at the full
    // input rate, which over-states rather than under-states the charge.
    let input = ["input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"];
    Some(Usage {
        input_tokens: input.into_iter().map(count).sum(),
        output_tokens: count("output_tokens"),
    })
}

pub async fn chat(
    http: &Http,
    req: &ProviderRequest,
    ctx: &CallContext,
) -> Result<Completion, ProviderError> {
    let body = http.json(PATH, ctx, headers(ctx), &payload(req, false), normalize).await?;
    let blocks = body["content"].as_array().into_iter().flatten();
    Ok(Completion {
        text: blocks.filter(|b| b["type"] == "text").filter_map(|b| b["text"].as_str()).collect(),
        finish_reason: finish(body["stop_reason"].as_str()),
        usage: body["usage"].as_object().and_then(usage),
    })
}

pub fn stream(http: Http, req: ProviderRequest, ctx: CallContext) -> Events {
    Box::pin(async_stream::try_stream! {
        let mut counts = Map::new();
        // Counts are cumulative, so later values replace earlier ones.
        let merge = |counts: &mut Map<String, Value>, new: &Value| {
            for (k, v) in new.as_object().into_iter().flatten().filter(|(_, v)| !v.is_null()) {
                counts.insert(k.clone(), v.clone());
            }
        };
        let events = http.sse(PATH, ctx.clone(), headers(&ctx), payload(&req, true), normalize);
        tokio::pin!(events);
        while let Some(event) = events.next().await {
            let event = event?;
            match event["type"].as_str().unwrap_or("") {
                "message_start" => merge(&mut counts, &event["message"]["usage"]),
                "content_block_delta" => {
                    // Thinking and signature deltas are not part of an OpenAI-compatible answer.
                    let delta = &event["delta"];
                    let text = delta["text"].as_str().unwrap_or("");
                    if delta["type"] == "text_delta" && !text.is_empty() {
                        yield StreamEvent::text(text);
                    }
                }
                "message_delta" => {
                    merge(&mut counts, &event["usage"]);
                    if let Some(reason) = event["delta"]["stop_reason"].as_str() {
                        yield StreamEvent::finish(finish(Some(reason)), None);
                    }
                }
                "message_stop" => {
                    yield StreamEvent::usage(usage(&counts));
                    return;
                }
                "error" => Err(normalize(500, &event, &HeaderMap::new()))?,
                _ => {}
            }
        }
        Err(truncated_stream())?;
    })
}

fn normalize(status: u16, body: &Value, headers: &HeaderMap) -> ProviderError {
    use ErrorClass as E;
    let error = &body["error"];
    let mut message = error["message"]
        .as_str()
        .filter(|m| !m.is_empty())
        .map_or_else(|| format!("Anthropic returned HTTP {status}"), str::to_owned);
    let mut class = match error["type"].as_str().unwrap_or("") {
        "authentication_error" | "permission_error" | "billing_error" => E::InvalidCredentials,
        "rate_limit_error" => E::RateLimited,
        "overloaded_error" => E::Unavailable,
        "api_error" => E::Internal,
        "timeout_error" => E::Timeout,
        "not_found_error" => E::Unsupported,
        "invalid_request_error" | "request_too_large" => E::InvalidRequest,
        _ => match status {
            401..=403 => E::InvalidCredentials,
            429 => E::RateLimited,
            503 | 529 => E::Unavailable,
            504 => E::Timeout,
            500.. => E::Internal,
            _ => E::InvalidRequest,
        },
    };
    if error["details"]["error_code"] == "enforced_spend_limit_reached" {
        class = E::InvalidCredentials;
        message = "Anthropic spend limit reached".to_owned();
    }
    let mut out =
        ProviderError::new(class, message).status(status).retry_after(retry_after(headers));
    out.may_have_executed = class == E::Timeout;
    out
}
