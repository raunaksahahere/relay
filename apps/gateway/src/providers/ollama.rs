//! Ollama's native /api/chat (<https://docs.ollama.com/api/chat>).

use futures_util::StreamExt;
use reqwest::header::HeaderMap;
use serde_json::{Value, json};

use super::{
    CallContext, ChatMessage, Completion, EmbeddingCall, Embeddings, ErrorClass, Events, Part,
    ProviderError, ProviderRequest, StreamEvent, ToolCall, ToolDelta, Usage, checked_vectors,
    http::{Http, retry_after},
    truncated_stream,
};

const PATH: &str = "/api/chat";

fn message(req: &ProviderRequest, m: &ChatMessage) -> Result<Value, ProviderError> {
    let mut out = json!({"role": m.role, "content": m.content});
    let images = m.parts.iter().filter_map(|p| match p {
        Part::Image(image) => Some(json!(&*image.data)),
        Part::Text(_) => None,
    });
    let images: Vec<_> = images.collect();
    if !images.is_empty() {
        out["images"] = json!(images);
    }
    if !m.tool_calls.is_empty() {
        let calls = m.tool_calls.iter().map(|call| {
            let text = if call.arguments.is_empty() { "{}" } else { &call.arguments };
            let arguments: Value = serde_json::from_str(text).map_err(|_| {
                let id = &call.id;
                ProviderError::new(
                    ErrorClass::InvalidRequest,
                    format!("The arguments of tool call '{id}' are not JSON"),
                )
            })?;
            Ok(json!({"function": {"name": call.name, "arguments": arguments}}))
        });
        out["tool_calls"] = Value::Array(calls.collect::<Result<_, ProviderError>>()?);
    }
    if let Some(id) = &m.tool_call_id {
        out["tool_name"] = json!(req.tool_name(id));
    }
    Ok(out)
}

/// Ollama sends whole calls with object arguments, and older servers send no id.
fn calls(message: &Value) -> Vec<ToolCall> {
    let found = message["tool_calls"].as_array().into_iter().flatten();
    found
        .map(|c| ToolCall {
            id: c["id"]
                .as_str()
                .filter(|i| !i.is_empty())
                .map_or_else(super::new_call_id, str::to_owned),
            name: c["function"]["name"].as_str().unwrap_or("").to_owned(),
            arguments: match &c["function"]["arguments"] {
                Value::Null => "{}".to_owned(),
                arguments => arguments.to_string(),
            },
            signature: None,
            reasoning: vec![],
        })
        .collect()
}

fn payload(req: &ProviderRequest, stream: bool) -> Result<Value, ProviderError> {
    let mut options = json!({"num_predict": req.max_tokens});
    if let Some(temperature) = req.temperature {
        options["temperature"] = json!(temperature);
    }
    if !req.stop.is_empty() {
        options["stop"] = json!(req.stop);
    }
    let messages = req.messages.iter().map(|m| message(req, m)).collect::<Result<Vec<_>, _>>()?;
    let mut body = json!({
        "model": req.model,
        "messages": messages,
        "options": options,
        // Hidden reasoning would otherwise use up num_predict before any answer text.
        "think": false,
        "stream": stream,
    });
    // Ollama has no tool_choice. "none" is honoured by not offering the tools.
    if !req.tools.is_empty() && req.tool_choice.as_ref().is_none_or(|c| c != "none") {
        body["tools"] = json!(req.tools);
    }
    if let Some(format) = &req.response_format {
        body["format"] = if format["type"] == "json_object" {
            json!("json")
        } else {
            format["json_schema"]["schema"].clone()
        };
    }
    Ok(body)
}

fn finish(body: &Value, called: bool) -> &'static str {
    match () {
        () if body["done_reason"] == "length" => "length",
        () if called => "tool_calls",
        () => "stop",
    }
}

fn usage(raw: &Value) -> Option<Usage> {
    Some(Usage {
        output_tokens: raw.get("eval_count")?.as_i64()?,
        // Omitted when the whole prompt was served from Ollama's cache.
        input_tokens: raw["prompt_eval_count"].as_i64().unwrap_or(0),
        ..Usage::default()
    })
}

pub async fn chat(
    http: &Http,
    req: &ProviderRequest,
    ctx: &CallContext,
) -> Result<Completion, ProviderError> {
    let body = http.json(PATH, ctx, vec![], &payload(req, false)?, normalize).await?;
    let tool_calls = calls(&body["message"]);
    Ok(Completion {
        text: body["message"]["content"].as_str().unwrap_or("").to_owned(),
        finish_reason: finish(&body, !tool_calls.is_empty()),
        usage: usage(&body),
        tool_calls,
        upstream: None,
        refusal: false,
        items: vec![],
        raw: None,
    })
}

pub fn stream(http: Http, req: ProviderRequest, ctx: CallContext) -> Events {
    Box::pin(async_stream::try_stream! {
        let mut count = 0;
        let lines = http.lines(PATH.into(), ctx, vec![], payload(&req, true)?, normalize);
        tokio::pin!(lines);
        while let Some(line) = lines.next().await {
            let body: Value = serde_json::from_str(&line?).map_err(|_| {
                ProviderError::ambiguous(ErrorClass::Internal, "Provider sent an unreadable event")
            })?;
            if body.get("error").is_some() {
                Err(normalize(500, &body, &HeaderMap::new()))?;
            }
            // Some models reason although told not to. It is not passed on, and it is counted:
            // an answer that is cut off is charged by what arrived.
            if let Some(hidden) = body["message"]["thinking"].as_str().filter(|t| !t.is_empty()) {
                yield StreamEvent { hidden: hidden.len(), ..StreamEvent::default() };
            }
            if let Some(text) = body["message"]["content"].as_str().filter(|t| !t.is_empty()) {
                yield StreamEvent::text(text);
            }
            for call in calls(&body["message"]) {
                yield StreamEvent::tool(ToolDelta {
                    index: count,
                    arguments: call.arguments,
                    id: Some(call.id),
                    name: Some(call.name),
                    signature: None,
                    reasoning: vec![],
                });
                count += 1;
            }
            if body["done"] == true {
                yield StreamEvent::finish(finish(&body, count > 0), usage(&body));
                return;
            }
        }
        Err(truncated_stream())?;
    })
}

pub async fn embed(
    http: &Http,
    req: &EmbeddingCall,
    ctx: &CallContext,
) -> Result<Embeddings, ProviderError> {
    let mut payload = json!({"model": req.model, "input": req.inputs});
    if let Some(dimensions) = req.dimensions {
        payload["dimensions"] = json!(dimensions);
    }
    let body = http.json("/api/embed", ctx, vec![], &payload, normalize).await?;
    let rows = body["embeddings"].as_array().into_iter().flatten();
    Ok(Embeddings {
        vectors: checked_vectors(rows, req.inputs.len())?,
        usage: body["prompt_eval_count"]
            .as_i64()
            .map(|input_tokens| Usage { input_tokens, ..Usage::default() }),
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
