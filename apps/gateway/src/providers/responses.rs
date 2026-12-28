//! OpenAI's Responses API as an upstream, always with `store: false`.
//!
//! Its answers are lists of items. They are normalized into the same steps every other adapter
//! produces, with marks for what only this API has: message phases and encrypted reasoning.
//! Reasoning text and summaries are never requested and never passed on.
//!
//! Contract: <https://developers.openai.com/api/reference/resources/responses/methods/create>,
//! its streaming events, and the types of openai-python 3.76.1, read on 2026-12-28.

use std::collections::HashMap;

use futures_util::StreamExt;
use reqwest::header::HeaderMap;
use serde_json::{Value, json};

use super::{
    CallContext, ChatMessage, Completion, ErrorClass, Events, Item, Part, ProviderError,
    ProviderRequest, StreamEvent, ToolCall, ToolDelta, Usage,
    http::Http,
    new_call_id,
    openai::{normalize, path},
    truncated_stream,
};
use crate::schema::Sealed;

fn content(m: &ChatMessage) -> Value {
    if m.parts.is_empty() {
        let kind = if m.role == "assistant" { "output_text" } else { "input_text" };
        return json!([{"type": kind, "text": m.content}]);
    }
    let parts = m.parts.iter().map(|part| match part {
        Part::Text(text) => json!({"type": "input_text", "text": text}),
        Part::Image(image) => json!({
            "type": "input_image",
            "image_url": image.data_url(),
            "detail": image.facts.detail.name(),
        }),
    });
    parts.collect()
}

fn reasoning(sealed: &str) -> Option<Value> {
    let open = Sealed::open(sealed)?;
    Some(json!({
        "type": "reasoning", "id": open.id, "summary": [], "encrypted_content": open.content,
    }))
}

/// One message becomes one or more items. Item IDs are left out: they name stored items, and
/// nothing is stored.
fn items(m: &ChatMessage, own: &str, out: &mut Vec<Value>) {
    if let Some(sealed) = &m.reasoning {
        out.extend(reasoning(sealed));
        return;
    }
    if let Some(id) = &m.tool_call_id {
        out.push(json!({"type": "function_call_output", "call_id": id, "output": m.content}));
        return;
    }
    if !m.content.is_empty() || !m.parts.is_empty() || m.tool_calls.is_empty() {
        let mut item = json!({"type": "message", "role": m.role, "content": content(m)});
        if let Some(phase) = m.phase {
            item["phase"] = json!(phase);
        }
        out.push(item);
    }
    for call in &m.tool_calls {
        // Reasoning of an earlier turn may come from elsewhere. Routing made sure that what the
        // current turn needs is this deployment's own.
        let written = call.reasoning.iter();
        let readable = written.filter(|s| Sealed::open(s).is_some_and(|o| o.origin == own));
        out.extend(readable.filter_map(|s| reasoning(s)));
        out.push(json!({
            "type": "function_call", "call_id": call.id, "name": call.name,
            "arguments": call.arguments,
        }));
    }
}

fn payload(req: &ProviderRequest, origin: &str, stream: bool) -> Value {
    let mut messages = req.messages.as_slice();
    let mut body = json!({
        "model": req.model, "store": false, "max_output_tokens": req.max_tokens,
    });
    if req.instructions
        && let Some((first, rest)) = messages.split_first()
    {
        body["instructions"] = json!(first.content);
        messages = rest;
    }
    let mut input = Vec::with_capacity(messages.len());
    messages.iter().for_each(|m| items(m, origin, &mut input));
    body["input"] = Value::Array(input);
    if let Some(temperature) = req.temperature {
        body["temperature"] = json!(temperature);
    }
    if let Some(effort) = req.effort {
        body["reasoning"] = json!({"effort": effort});
    }
    if !req.tools.is_empty() {
        let tools = req.tools.iter().map(|tool| {
            let mut out = tool["function"].clone();
            out["type"] = json!("function");
            if out.get("parameters").is_none() {
                out["parameters"] = json!({"type": "object", "properties": {}});
            }
            if out.get("strict").is_none() && req.loose_tools {
                // Left out, this API would try to make the schema strict.
                out["strict"] = json!(false);
            }
            out
        });
        body["tools"] = tools.collect();
    }
    if let Some(choice) = &req.tool_choice {
        body["tool_choice"] = match choice {
            Value::Object(_) => json!({"type": "function", "name": choice["function"]["name"]}),
            _ => choice.clone(),
        };
    }
    if let Some(parallel) = req.parallel_tool_calls {
        body["parallel_tool_calls"] = json!(parallel);
    }
    if let Some(format) = &req.response_format {
        let mut wanted = json!({"type": format["type"]});
        for (key, value) in format["json_schema"].as_object().into_iter().flatten() {
            wanted[key] = value.clone();
        }
        body["text"] = json!({"format": wanted});
    }
    if stream {
        body["stream"] = json!(true);
    }
    body
}

fn usage(raw: &Value) -> Option<Usage> {
    Some(Usage {
        input_tokens: raw["input_tokens"].as_i64()?,
        // Already includes the reasoning tokens.
        output_tokens: raw["output_tokens"].as_i64().unwrap_or(0),
        cached_tokens: raw["input_tokens_details"]["cached_tokens"].as_i64().unwrap_or(0),
        cache_write_long_tokens: 0,
        cache_write_tokens: raw["input_tokens_details"]["cache_write_tokens"].as_i64().unwrap_or(0),
        reasoning_tokens: raw["output_tokens_details"]["reasoning_tokens"].as_i64().unwrap_or(0),
        reported_micro: None,
    })
}

fn unexpected() -> ProviderError {
    ProviderError::ambiguous(ErrorClass::Internal, "Unexpected response shape")
}

/// A failure the provider reported in an answer or an event. `started`: output had been produced.
fn failure(error: &Value, started: bool) -> ProviderError {
    let status = match error["code"].as_str().unwrap_or("") {
        "rate_limit_exceeded" => 429,
        "invalid_prompt" | "bio_policy" => 400,
        code if code.contains("image") => 400,
        _ => 500,
    };
    let mut out = normalize(status, &json!({"error": error}), &HeaderMap::new());
    if matches!(error["code"].as_str(), Some("bio_policy" | "image_content_policy_violation")) {
        out.kind = ErrorClass::ContentPolicy;
    }
    // A server error says nothing about whether tokens had been used.
    out.may_have_executed = started || status == 500;
    out
}

/// Turns output items into steps, one stream or one answer at a time.
struct Reader {
    origin: String,
    /// Output index of a function call to (its number among the calls, argument bytes seen).
    calls: HashMap<u64, (usize, usize)>,
    /// Reasoning since the last call, for clients that carry it with the call.
    pending: Vec<String>,
    refused: bool,
}

impl Reader {
    fn new(req: &ProviderRequest, ctx: &CallContext) -> Self {
        Self {
            origin: Sealed::origin_of(ctx.provider_id, &req.model),
            calls: HashMap::new(),
            pending: vec![],
            refused: false,
        }
    }

    fn added(&mut self, index: u64, item: &Value) -> Result<StreamEvent, ProviderError> {
        match item["type"].as_str().unwrap_or("") {
            "message" => {
                let phase = match item["phase"].as_str() {
                    Some("commentary") => Some("commentary"),
                    Some("final_answer") => Some("final_answer"),
                    _ => None,
                };
                Ok(StreamEvent::item(Item::Message { phase }))
            }
            "reasoning" => Ok(StreamEvent::item(Item::ReasoningStarted)),
            "function_call" => {
                let number = self.calls.len();
                self.calls.insert(index, (number, 0));
                let id = item["call_id"].as_str().filter(|i| !i.is_empty());
                Ok(StreamEvent::tool(ToolDelta {
                    index: number,
                    arguments: String::new(),
                    id: Some(id.map_or_else(new_call_id, str::to_owned)),
                    name: Some(item["name"].as_str().ok_or_else(unexpected)?.to_owned()),
                    signature: None,
                    reasoning: std::mem::take(&mut self.pending),
                }))
            }
            // Relay asks for no hosted tools, so nothing else belongs in an answer.
            _ => Err(unexpected()),
        }
    }

    fn arguments(&mut self, index: u64, delta: &str) -> Result<StreamEvent, ProviderError> {
        let call = self.calls.get_mut(&index).ok_or_else(unexpected)?;
        call.1 += delta.len();
        let index = call.0;
        Ok(StreamEvent::tool(ToolDelta { index, arguments: delta.into(), ..ToolDelta::default() }))
    }

    fn done(&mut self, index: u64, item: &Value) -> Result<Option<StreamEvent>, ProviderError> {
        match item["type"].as_str().unwrap_or("") {
            "reasoning" => {
                let id = item["id"].as_str().unwrap_or("");
                let content = item["encrypted_content"].as_str().unwrap_or("");
                let sealed = Sealed::close(&self.origin, id, content);
                if content.is_empty() || Sealed::open(&sealed).is_none() {
                    return Ok(None); // nothing that could be sent back
                }
                self.pending.push(sealed.clone());
                Ok(Some(StreamEvent::item(Item::Reasoning { sealed })))
            }
            "function_call" => {
                let whole = item["arguments"].as_str().unwrap_or("");
                let seen = self.calls.get(&index).ok_or_else(unexpected)?.1;
                match whole.get(seen..).filter(|rest| !rest.is_empty()) {
                    Some(rest) => self.arguments(index, rest).map(Some),
                    None => Ok(None),
                }
            }
            _ => Ok(None),
        }
    }

    /// Why the answer ended, from the final response object.
    fn finish(&self, response: &Value) -> Result<&'static str, ProviderError> {
        match response["status"].as_str() {
            Some("completed") if self.refused => Ok("content_filter"),
            Some("completed") if !self.calls.is_empty() => Ok("tool_calls"),
            Some("completed") => Ok("stop"),
            Some("incomplete") => match response["incomplete_details"]["reason"].as_str() {
                Some("max_output_tokens") => Ok("length"),
                Some("content_filter") => Ok("content_filter"),
                _ => Err(ProviderError::ambiguous(
                    ErrorClass::Unavailable,
                    "The provider stopped before the answer was complete",
                )),
            },
            Some("failed") => Err(failure(&response["error"], usage(&response["usage"]).is_some())),
            _ => Err(unexpected()),
        }
    }
}

pub async fn create(
    http: &Http,
    req: &ProviderRequest,
    ctx: &CallContext,
) -> Result<Completion, ProviderError> {
    let mut reader = Reader::new(req, ctx);
    let sent = payload(req, &reader.origin, false);
    let body = http.json(&path(ctx, "/responses"), ctx, vec![], &sent, normalize).await?;
    let output = body["output"].as_array().ok_or_else(unexpected)?;
    let (mut steps, mut text, mut calls) = (vec![], String::new(), Vec::<ToolCall>::new());
    if body["status"] == "failed" {
        reader.finish(&body)?;
    }
    for (index, item) in (0..).zip(output) {
        let first = reader.added(index, item)?;
        if let Some(call) = &first.tool {
            calls.push(ToolCall {
                id: call.id.clone().unwrap_or_default(),
                name: call.name.clone().unwrap_or_default(),
                arguments: item["arguments"].as_str().ok_or_else(unexpected)?.to_owned(),
                signature: None,
                reasoning: call.reasoning.clone(),
            });
        }
        steps.push(first);
        for part in item["content"].as_array().into_iter().flatten() {
            let refusal = part["type"] == "refusal";
            let words = &part[if refusal { "refusal" } else { "text" }];
            if (refusal || part["type"] == "output_text")
                && let Some(words) = words.as_str().filter(|w| !w.is_empty())
            {
                reader.refused |= refusal;
                text.push_str(words);
                steps.push(StreamEvent { refusal, ..StreamEvent::text(words) });
            }
        }
        steps.extend(reader.done(index, item)?);
    }
    Ok(Completion {
        raw: None,
        finish_reason: reader.finish(&body)?,
        text,
        usage: usage(&body["usage"]),
        tool_calls: calls,
        upstream: None,
        refusal: reader.refused,
        items: steps,
    })
}

pub fn stream(http: Http, req: ProviderRequest, ctx: CallContext) -> Events {
    Box::pin(async_stream::try_stream! {
        let mut reader = Reader::new(&req, &ctx);
        let sent = payload(&req, &reader.origin, true);
        drop(req); // images may be large, and the stream long
        let events = http.sse(path(&ctx, "/responses"), ctx, vec![], sent, normalize);
        tokio::pin!(events);
        let mut started = false;
        while let Some(event) = events.next().await {
            let event = event?;
            let index = event["output_index"].as_u64().unwrap_or(0);
            let delta = event["delta"].as_str().unwrap_or("");
            match event["type"].as_str().unwrap_or("") {
                "response.output_item.added" => {
                    started = true;
                    yield reader.added(index, &event["item"])?;
                }
                "response.output_text.delta" if !delta.is_empty() => {
                    yield StreamEvent::text(delta);
                }
                "response.refusal.delta" if !delta.is_empty() => {
                    reader.refused = true;
                    yield StreamEvent { refusal: true, ..StreamEvent::text(delta) };
                }
                "response.function_call_arguments.delta" if !delta.is_empty() => {
                    yield reader.arguments(index, delta)?;
                }
                "response.output_item.done" => {
                    if let Some(step) = reader.done(index, &event["item"])? {
                        yield step;
                    }
                }
                "response.completed" | "response.incomplete" => {
                    let response = &event["response"];
                    let finish = reader.finish(response)?;
                    yield StreamEvent::finish(finish, usage(&response["usage"]));
                    return;
                }
                "response.failed" => {
                    let response = &event["response"];
                    let started = started || usage(&response["usage"]).is_some();
                    Err(failure(&response["error"], started))?;
                }
                "error" => {
                    // The fields are in the event itself, or in an object as in an HTTP error.
                    let inner = &event["error"];
                    Err(failure(if inner.is_object() { inner } else { &event }, started))?;
                }
                _ => {} // created, in progress, and the ends of parts that were read already
            }
        }
        Err(truncated_stream())?;
    })
}
