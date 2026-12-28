//! Anthropic Messages API, version 2026-10-21.
//!
//! Contract: <https://platform.claude.com/docs/en/api/errors> and the streaming guide, as
//! implemented and read for the Python adapter on 2026-12-25. This API version rejects
//! temperature, so the catalog marks these models supports_temperature=false.

use std::collections::HashMap;

use futures_util::StreamExt;
use reqwest::header::HeaderMap;
use serde_json::{Map, Value, json};

use super::{
    CallContext, ChatMessage, Completion, ErrorClass, Events, Item, Part, ProviderError,
    ProviderRequest, StreamEvent, ToolCall, ToolDelta, Usage,
    http::{Headers, Http, retry_after},
    truncated_stream,
};
use crate::messages::Native;

const PATH: &str = "/v1/messages";
const COUNT_PATH: &str = "/v1/messages/count_tokens";
const API_VERSION: &str = "2026-10-21";

/// A native request keeps the version and beta features that its client chose.
fn headers(req: &ProviderRequest) -> Headers {
    match &req.native {
        Some(native) => chosen(native),
        None => vec![("anthropic-version", API_VERSION.to_owned())],
    }
}

fn chosen(native: &Native) -> Headers {
    let beta = native.beta.clone().map(|b| ("anthropic-beta", b));
    std::iter::once(("anthropic-version", native.version.to_owned())).chain(beta).collect()
}

fn input(call: &ToolCall) -> Result<Value, ProviderError> {
    let text = if call.arguments.is_empty() { "{}" } else { &call.arguments };
    serde_json::from_str(text).ok().filter(Value::is_object).ok_or_else(|| {
        let id = &call.id;
        ProviderError::new(
            ErrorClass::InvalidRequest,
            format!("The arguments of tool call '{id}' are not a JSON object"),
        )
    })
}

fn content(m: &ChatMessage) -> Value {
    if m.parts.is_empty() {
        return json!(m.content);
    }
    // An empty text block is refused.
    let parts = m.parts.iter().filter(|p| !matches!(p, Part::Text(t) if t.is_empty()));
    let blocks = parts.map(|part| match part {
        Part::Text(text) => json!({"type": "text", "text": text}),
        Part::Image(image) => json!({"type": "image", "source": {
            "type": "base64", "media_type": image.facts.media_type, "data": &*image.data,
        }}),
    });
    blocks.collect()
}

/// Calls become `tool_use` blocks; consecutive results share one user message.
fn turns(messages: &[ChatMessage]) -> Result<Vec<Value>, ProviderError> {
    let mut out: Vec<Value> = Vec::new();
    let mut results = false;
    for m in messages.iter().filter(|m| m.role != "system") {
        if m.role == "tool" {
            let block = json!({
                "type": "tool_result", "tool_use_id": m.tool_call_id, "content": m.content,
            });
            match out.last_mut().and_then(|t| t["content"].as_array_mut()).filter(|_| results) {
                Some(blocks) => blocks.push(block),
                None => out.push(json!({"role": "user", "content": [block]})),
            }
            results = true;
            continue;
        }
        results = false;
        if m.tool_calls.is_empty() {
            out.push(json!({"role": m.role, "content": content(m)}));
            continue;
        }
        let mut blocks = Vec::new();
        if !m.content.is_empty() {
            blocks.push(json!({"type": "text", "text": m.content}));
        }
        for c in &m.tool_calls {
            blocks
                .push(json!({"type": "tool_use", "id": c.id, "name": c.name, "input": input(c)?}));
        }
        out.push(json!({"role": m.role, "content": blocks}));
    }
    Ok(out)
}

fn tool(definition: &Value) -> Value {
    let function = &definition["function"];
    let schema = match &function["parameters"] {
        Value::Object(o) if !o.is_empty() => function["parameters"].clone(),
        _ => json!({"type": "object", "properties": {}}),
    };
    let mut out = json!({"name": function["name"], "input_schema": schema});
    for key in ["description", "strict"] {
        if let Some(value) = function.get(key) {
            out[key] = value.clone();
        }
    }
    out
}

fn tool_choice(req: &ProviderRequest) -> Option<Value> {
    let single = req.parallel_tool_calls == Some(false);
    if req.tool_choice.is_none() && !single {
        return None;
    }
    let mut choice = match &req.tool_choice {
        Some(Value::Object(named)) => json!({"type": "tool", "name": named["function"]["name"]}),
        Some(Value::String(s)) if s == "required" => json!({"type": "any"}),
        Some(Value::String(s)) if s == "none" => json!({"type": "none"}),
        _ => json!({"type": "auto"}),
    };
    if single && choice["type"] != "none" {
        choice["disable_parallel_tool_use"] = json!(true);
    }
    Some(choice)
}

fn payload(req: &ProviderRequest, stream: bool) -> Result<Value, ProviderError> {
    if let Some(native) = &req.native {
        let images = req.messages.iter().flat_map(|m| &m.parts).filter_map(|p| match p {
            Part::Image(image) => Some(&*image.data),
            Part::Text(_) => None,
        });
        return Ok(native.payload(&req.model, images));
    }
    let system = req.messages.iter().filter(|m| m.role == "system");
    let messages = turns(&req.messages)?;
    let mut body = json!({"model": req.model, "max_tokens": req.max_tokens, "messages": messages});
    let system = system.map(|m| m.content.as_str()).collect::<Vec<_>>().join("\n\n");
    if !system.is_empty() {
        body["system"] = json!(system);
    }
    if !req.stop.is_empty() {
        body["stop_sequences"] = json!(req.stop);
    }
    if !req.tools.is_empty() {
        body["tools"] = req.tools.iter().map(tool).collect();
    }
    if let Some(choice) = tool_choice(req) {
        body["tool_choice"] = choice;
    }
    // json_object has no equivalent here, so those models are marked without it.
    if let Some(format) = req.response_format.as_ref().filter(|f| f["type"] == "json_schema") {
        let schema = &format["json_schema"]["schema"];
        body["output_config"] = json!({"format": {"type": "json_schema", "schema": schema}});
    }
    if stream {
        body["stream"] = json!(true);
    }
    Ok(body)
}

fn finish(reason: Option<&str>) -> &'static str {
    match reason {
        // A schema failure leaves an answer that must not read as a complete one.
        Some("max_tokens" | "model_context_window_exceeded" | "schema_enforcement_failed") => {
            "length"
        }
        Some("refusal") => "content_filter",
        Some("tool_use") => "tool_calls",
        _ => "stop",
    }
}

fn usage(raw: &Map<String, Value>) -> Option<Usage> {
    raw.get("input_tokens")?;
    let count = |k| raw.get(k).and_then(Value::as_i64).unwrap_or(0);
    // The three counts do not overlap. Only a native request can turn caching on.
    let (written, read) = (count("cache_creation_input_tokens"), count("cache_read_input_tokens"));
    let part = |group: &str, k: &str| raw.get(group).and_then(|g| g[k].as_i64()).unwrap_or(0);
    Some(Usage {
        input_tokens: count("input_tokens") + written + read,
        output_tokens: count("output_tokens"),
        cached_tokens: read,
        cache_write_tokens: written,
        cache_write_long_tokens: part("cache_creation", "ephemeral_1h_input_tokens"),
        reasoning_tokens: part("output_tokens_details", "thinking_tokens"),
        ..Usage::default()
    })
}

/// Counting is free of charge and has limits of its own at the provider.
pub async fn count(
    http: &Http,
    native: &Native,
    payload: &Value,
    ctx: &CallContext,
) -> Result<i64, ProviderError> {
    let body = http.json(COUNT_PATH, ctx, chosen(native), payload, normalize).await?;
    body["input_tokens"]
        .as_i64()
        .ok_or_else(|| ProviderError::new(ErrorClass::Internal, "Provider returned no count"))
}

pub async fn chat(
    http: &Http,
    req: &ProviderRequest,
    ctx: &CallContext,
) -> Result<Completion, ProviderError> {
    let body = http.json(PATH, ctx, headers(req), &payload(req, false)?, normalize).await?;
    let blocks = || body["content"].as_array().into_iter().flatten();
    let called = |b: &Value| ToolCall {
        id: b["id"].as_str().unwrap_or("").to_owned(),
        name: b["name"].as_str().unwrap_or("").to_owned(),
        arguments: match &b["input"] {
            Value::Null => "{}".to_owned(),
            input => input.to_string(),
        },
        signature: None,
        reasoning: vec![],
    };
    Ok(Completion {
        tool_calls: blocks().filter(|b| b["type"] == "tool_use").map(called).collect(),
        text: blocks().filter(|b| b["type"] == "text").filter_map(|b| b["text"].as_str()).collect(),
        finish_reason: finish(body["stop_reason"].as_str()),
        usage: body["usage"].as_object().and_then(usage),
        upstream: None,
        refusal: false,
        items: vec![],
        raw: req.native.is_some().then_some(body),
    })
}

/// Counts are cumulative, so later values replace earlier ones.
fn merge(counts: &mut Map<String, Value>, new: &Value) {
    for (k, v) in new.as_object().into_iter().flatten().filter(|(_, v)| !v.is_null()) {
        counts.insert(k.clone(), v.clone());
    }
}

/// One event of a native stream: passed on whole, with what the pipeline has to know about it.
/// The second value says that it was the last.
fn native_step(
    event: Value,
    counts: &mut Map<String, Value>,
    calls: &mut HashMap<u64, (usize, bool)>,
) -> Result<(StreamEvent, bool), ProviderError> {
    let mut step = StreamEvent::default();
    let index = event["index"].as_u64().unwrap_or(0);
    let said = |v: &Value| v.as_str().unwrap_or("").to_owned();
    match event["type"].as_str().unwrap_or("") {
        "message_start" => {
            merge(counts, &event["message"]["usage"]);
            step.usage = usage(counts);
        }
        "content_block_start" => {
            let block = &event["content_block"];
            step.item = Some(match block["type"].as_str().unwrap_or("") {
                "thinking" | "redacted_thinking" => Item::ReasoningStarted,
                _ => Item::Message { phase: None },
            });
            step.hidden = block["data"].as_str().map_or(0, str::len);
            if block["type"] == "tool_use" {
                let at = calls.len();
                calls.insert(index, (at, false));
                step.tool = Some(ToolDelta {
                    index: at,
                    id: Some(said(&block["id"])),
                    name: Some(said(&block["name"])),
                    ..ToolDelta::default()
                });
            }
        }
        "content_block_delta" => {
            let delta = &event["delta"];
            match delta["type"].as_str().unwrap_or("") {
                "text_delta" => step.text = said(&delta["text"]),
                "input_json_delta" => {
                    if let Some((at, _)) = calls.get(&index) {
                        let arguments = said(&delta["partial_json"]);
                        step.tool =
                            Some(ToolDelta { index: *at, arguments, ..ToolDelta::default() });
                    }
                }
                _ => step.hidden = delta["thinking"].as_str().map_or(0, str::len),
            }
        }
        "message_delta" => {
            merge(counts, &event["usage"]);
            step.finish_reason = event["delta"]["stop_reason"].as_str().map(|r| finish(Some(r)));
            step.usage = usage(counts);
        }
        "error" => return Err(normalize(500, &event, &HeaderMap::new())),
        _ => {}
    }
    let last = event["type"] == "message_stop";
    step.raw = Some(event);
    Ok((step, last))
}

pub fn stream(http: Http, req: ProviderRequest, ctx: CallContext) -> Events {
    Box::pin(async_stream::try_stream! {
        let mut counts = Map::new();
        // Content block index to (tool call index, whether any argument text arrived).
        let mut calls: HashMap<u64, (usize, bool)> = HashMap::new();
        let body = payload(&req, true)?;
        let native = req.native.is_some();
        let events = http.sse(PATH.into(), ctx.clone(), headers(&req), body, normalize);
        tokio::pin!(events);
        while let Some(event) = events.next().await {
            let event = event?;
            if native {
                let (step, last) = native_step(event, &mut counts, &mut calls)?;
                yield step;
                if last {
                    return;
                }
                continue;
            }
            match event["type"].as_str().unwrap_or("") {
                "message_start" => merge(&mut counts, &event["message"]["usage"]),
                "content_block_start" if event["content_block"]["type"] == "tool_use" => {
                    let (block, index) = (&event["content_block"], calls.len());
                    calls.insert(event["index"].as_u64().unwrap_or(0), (index, false));
                    yield StreamEvent::tool(ToolDelta {
                        index,
                        arguments: String::new(),
                        id: block["id"].as_str().map(str::to_owned),
                        name: block["name"].as_str().map(str::to_owned),
                        signature: None,
                        reasoning: vec![],
                    });
                }
                // A call without arguments streams no JSON at all; clients expect an object.
                "content_block_stop" => {
                    if let Some((index, false)) = calls.get(&event["index"].as_u64().unwrap_or(0)) {
                        yield StreamEvent::tool(ToolDelta {
                            index: *index,
                            arguments: "{}".to_owned(),
                            ..ToolDelta::default()
                        });
                    }
                }
                "content_block_delta" => {
                    let json = event["delta"]["partial_json"].as_str().unwrap_or("");
                    let block = event["index"].as_u64().unwrap_or(0);
                    if let Some(call) = calls.get_mut(&block).filter(|_| !json.is_empty()) {
                        call.1 = true;
                        yield StreamEvent::tool(ToolDelta {
                            index: call.0,
                            arguments: json.to_owned(),
                            ..ToolDelta::default()
                        });
                    }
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
