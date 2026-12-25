//! Ollama's native /api/chat (<https://docs.ollama.com/api/chat>).

use futures_util::StreamExt;
use reqwest::header::HeaderMap;
use serde_json::{Value, json};

use super::{
    CallContext, Completion, ErrorClass, Events, ProviderError, ProviderRequest, StreamEvent,
    Usage,
    http::{Http, retry_after},
    truncated_stream,
};

const PATH: &str = "/api/chat";

fn payload(req: &ProviderRequest, stream: bool) -> Value {
    let mut options = json!({"num_predict": req.max_tokens});
    if let Some(temperature) = req.temperature {
        options["temperature"] = json!(temperature);
    }
    if !req.stop.is_empty() {
        options["stop"] = json!(req.stop);
    }
    let messages: Vec<_> =
        req.messages.iter().map(|m| json!({"role": m.role, "content": m.content})).collect();
    json!({
        "model": req.model,
        "messages": messages,
        "options": options,
        // Hidden reasoning would otherwise use up num_predict before any answer text.
        "think": false,
        "stream": stream,
    })
}

fn finish(body: &Value) -> &'static str {
    if body["done_reason"] == "length" { "length" } else { "stop" }
}

fn usage(raw: &Value) -> Option<Usage> {
    Some(Usage {
        output_tokens: raw.get("eval_count")?.as_i64()?,
        // Omitted when the whole prompt was served from Ollama's cache.
        input_tokens: raw["prompt_eval_count"].as_i64().unwrap_or(0),
    })
}

pub async fn chat(
    http: &Http,
    req: &ProviderRequest,
    ctx: &CallContext,
) -> Result<Completion, ProviderError> {
    let body = http.json(PATH, ctx, vec![], &payload(req, false), normalize).await?;
    Ok(Completion {
        text: body["message"]["content"].as_str().unwrap_or("").to_owned(),
        finish_reason: finish(&body),
        usage: usage(&body),
    })
}

pub fn stream(http: Http, req: ProviderRequest, ctx: CallContext) -> Events {
    Box::pin(async_stream::try_stream! {
        let lines = http.lines(PATH, ctx, vec![], payload(&req, true), normalize);
        tokio::pin!(lines);
        while let Some(line) = lines.next().await {
            let body: Value = serde_json::from_str(&line?).map_err(|_| {
                ProviderError::ambiguous(ErrorClass::Internal, "Provider sent an unreadable event")
            })?;
            if body.get("error").is_some() {
                Err(normalize(500, &body, &HeaderMap::new()))?;
            }
            if let Some(text) = body["message"]["content"].as_str().filter(|t| !t.is_empty()) {
                yield StreamEvent::text(text);
            }
            if body["done"] == true {
                yield StreamEvent::finish(finish(&body), usage(&body));
                return;
            }
        }
        Err(truncated_stream())?;
    })
}

fn normalize(status: u16, body: &Value, headers: &HeaderMap) -> ProviderError {
    use ErrorClass as E;
    let class = match status {
        404 => E::Unsupported,
        429 => E::RateLimited,
        502..=504 => E::Unavailable,
        500.. => E::Internal,
        _ => E::InvalidRequest,
    };
    let message = body["error"]
        .as_str()
        .filter(|m| !m.is_empty())
        .map_or_else(|| format!("Ollama returned HTTP {status}"), str::to_owned);
    ProviderError::new(class, message).status(status).retry_after(retry_after(headers))
}
