//! OpenAI Chat Completions.
//!
//! Contract: <https://developers.openai.com/api/reference/resources/chat>, as implemented and
//! read for the Python adapter on 2026-12-25.

use futures_util::StreamExt;
use reqwest::header::HeaderMap;
use serde_json::{Value, json};

use super::{
    CallContext, Completion, ErrorClass, Events, ProviderError, ProviderRequest, StreamEvent,
    Usage,
    http::{Headers, Http, retry_after},
    truncated_stream,
};

const PATH: &str = "/v1/chat/completions";

fn headers(ctx: &CallContext) -> Headers {
    vec![("authorization", format!("Bearer {}", ctx.api_key.as_deref().unwrap_or("")))]
}

fn payload(req: &ProviderRequest, stream: bool) -> Value {
    let messages: Vec<_> =
        req.messages.iter().map(|m| json!({"role": m.role, "content": m.content})).collect();
    let mut body = json!({
        "model": req.model,
        "messages": messages,
        // max_tokens is deprecated upstream; this limit also covers reasoning tokens.
        "max_completion_tokens": req.max_tokens,
    });
    if let Some(temperature) = req.temperature {
        // A custom temperature is only accepted with reasoning off. Models that cannot turn it
        // off are marked supports_temperature=false in the catalog.
        body["temperature"] = json!(temperature);
        body["reasoning_effort"] = json!("none");
    }
    if !req.stop.is_empty() {
        body["stop"] = json!(req.stop);
    }
    if stream {
        body["stream"] = json!(true);
        body["stream_options"] = json!({"include_usage": true});
    }
    body
}

fn finish(reason: Option<&str>) -> &'static str {
    match reason {
        Some("length") => "length",
        Some("content_filter") => "content_filter",
        _ => "stop",
    }
}

fn usage(raw: &Value) -> Option<Usage> {
    // completion_tokens already includes reasoning tokens.
    Some(Usage {
        input_tokens: raw.get("prompt_tokens")?.as_i64()?,
        output_tokens: raw["completion_tokens"].as_i64().unwrap_or(0),
    })
}

/// The first non-empty of the answer and a refusal, both of which are shown to the caller.
fn words(message: &Value) -> Option<&str> {
    ["content", "refusal"].iter().find_map(|k| message[*k].as_str().filter(|s| !s.is_empty()))
}

pub async fn chat(
    http: &Http,
    req: &ProviderRequest,
    ctx: &CallContext,
) -> Result<Completion, ProviderError> {
    let body = http.json(PATH, ctx, headers(ctx), &payload(req, false), normalize).await?;
    let choice = &body["choices"][0];
    let message = &choice["message"];
    if !message.is_object() {
        return Err(ProviderError::ambiguous(
            ErrorClass::Internal,
            "Unexpected OpenAI response shape",
        ));
    }
    let refused = message["refusal"].as_str().is_some_and(|r| !r.is_empty());
    Ok(Completion {
        text: words(message).unwrap_or("").to_owned(),
        finish_reason: if refused {
            "content_filter"
        } else {
            finish(choice["finish_reason"].as_str())
        },
        usage: usage(&body["usage"]),
    })
}

pub fn stream(http: Http, req: ProviderRequest, ctx: CallContext) -> Events {
    Box::pin(async_stream::try_stream! {
        let mut finished = false;
        let chunks = http.sse(PATH, ctx.clone(), headers(&ctx), payload(&req, true), normalize);
        tokio::pin!(chunks);
        while let Some(chunk) = chunks.next().await {
            let chunk = chunk?;
            if chunk.get("error").is_some() {
                Err(normalize(500, &chunk, &HeaderMap::new()))?;
            }
            for choice in chunk["choices"].as_array().into_iter().flatten() {
                if let Some(text) = words(&choice["delta"]) {
                    yield StreamEvent::text(text);
                }
                if let Some(reason) = choice["finish_reason"].as_str() {
                    finished = true;
                    yield StreamEvent::finish(finish(Some(reason)), None);
                }
            }
            if chunk["usage"].is_object() {
                yield StreamEvent::usage(usage(&chunk["usage"]));
            }
        }
        if !finished {
            Err(truncated_stream())?;
        }
    })
}

fn normalize(status: u16, body: &Value, headers: &HeaderMap) -> ProviderError {
    use ErrorClass as E;
    let error = &body["error"];
    let (code, kind) = (error["code"].as_str().unwrap_or(""), error["type"].as_str().unwrap_or(""));
    let message = error["message"]
        .as_str()
        .filter(|m| !m.is_empty())
        .map_or_else(|| format!("OpenAI returned HTTP {status}"), str::to_owned);
    // 429 codes that mean the account is out of money or quota: waiting will not help.
    let billing = matches!(
        code,
        "credit_balance_exhausted"
            | "organization_spend_limit_exceeded"
            | "project_spend_limit_exceeded"
            | "api_key_spend_limit_exceeded"
            | "organization_usage_limit_exceeded"
            | "insufficient_quota"
    ) || kind == "insufficient_quota";
    let policy = ["misalignment_policy_violation", "content_policy_violation", "content_filter"]
        .contains(&code);
    let (class, message) = if policy {
        (E::ContentPolicy, message)
    } else if billing {
        (E::InvalidCredentials, "OpenAI account is out of quota".to_owned())
    } else {
        let class = match status {
            401 | 403 => E::InvalidCredentials,
            _ if status == 429 || kind == "rate_limit_error" => E::RateLimited,
            _ if (502..=504).contains(&status) || kind == "service_unavailable_error" => {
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
