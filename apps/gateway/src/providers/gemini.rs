//! Google Gemini, native `generateContent`.
//!
//! The native API is used because only it documents thought signatures, safety outcomes and
//! thinking tokens. Contract: <https://aistudio.google.com/api-reference>, read on 2026-12-28.
//!
//! Gemini signs its function calls and refuses a conversation whose calls come back unsigned.
//! Relay stores no prompts, so the signature travels with the tool call, in the field Google's
//! own OpenAI-compatible endpoint uses.

use futures_util::StreamExt;
use reqwest::header::HeaderMap;
use serde_json::{Value, json};

use super::{
    CallContext, ChatMessage, Completion, EmbeddingCall, Embeddings, ErrorClass, Events,
    Part as Piece, ProviderError, ProviderRequest, StreamEvent, ToolCall, ToolDelta, Usage,
    checked_vectors,
    http::{Http, retry_after},
    truncated_stream,
};

/// Marks calls that Gemini made: the rest is its own ID. Models that do not sign their calls
/// can then still be told apart from other providers.
const OWN_ID: &str = "gemini-";
/// Used when Gemini sent no ID; not returned to it.
const MADE_ID: &str = "gemini_";

pub fn made_by_gemini(call: &ToolCall) -> bool {
    call.signature.is_some() || call.id.starts_with(OWN_ID) || call.id.starts_with(MADE_ID)
}

fn path(model: &str, method: &str) -> Result<String, ProviderError> {
    let name = model.strip_prefix("models/").unwrap_or(model);
    // The name becomes part of the URL, so nothing in it may start another segment or method.
    if name.is_empty() || !name.bytes().all(|b| b.is_ascii_alphanumeric() || b"-._".contains(&b)) {
        return Err(ProviderError::new(ErrorClass::Unsupported, "Not a Gemini model name"));
    }
    Ok(format!("/v1beta/models/{name}:{method}"))
}

fn arguments(call: &ToolCall) -> Result<Value, ProviderError> {
    let text = if call.arguments.is_empty() { "{}" } else { &call.arguments };
    serde_json::from_str(text).ok().filter(Value::is_object).ok_or_else(|| {
        let id = &call.id;
        ProviderError::new(
            ErrorClass::InvalidRequest,
            format!("The arguments of tool call '{id}' are not a JSON object"),
        )
    })
}

fn parts(req: &ProviderRequest, m: &ChatMessage) -> Result<Vec<Value>, ProviderError> {
    if let Some(id) = &m.tool_call_id {
        // The result has to be an object; anything else is wrapped.
        let result = serde_json::from_str(&m.content).ok().filter(Value::is_object);
        let mut response = json!({
            "name": req.tool_name(id),
            "response": result.unwrap_or_else(|| json!({"result": m.content})),
        });
        if let Some(own) = id.strip_prefix(OWN_ID) {
            response["id"] = json!(own);
        }
        return Ok(vec![json!({"functionResponse": response})]);
    }
    let mut out = Vec::new();
    for part in &m.parts {
        out.push(match part {
            Piece::Text(text) => json!({"text": text}),
            Piece::Image(image) => json!({"inlineData": {
                "mimeType": image.facts.media_type, "data": &*image.data,
            }}),
        });
    }
    if !m.parts.is_empty() {
        return Ok(out); // images come from users, who call no tools
    }
    if !m.content.is_empty() || m.tool_calls.is_empty() {
        out.push(json!({"text": m.content}));
    }
    for call in &m.tool_calls {
        let mut function = json!({"name": call.name, "args": arguments(call)?});
        if let Some(own) = call.id.strip_prefix(OWN_ID) {
            function["id"] = json!(own);
        }
        let mut part = json!({"functionCall": function});
        if let Some(signature) = &call.signature {
            part["thoughtSignature"] = json!(signature);
        }
        out.push(part);
    }
    Ok(out)
}

/// Neighbours with the same role are one turn. Parallel calls need that: all calls first, then
/// all results together.
fn contents(req: &ProviderRequest) -> Result<Vec<Value>, ProviderError> {
    let mut out: Vec<(&str, Vec<Value>)> = Vec::new();
    for m in req.messages.iter().filter(|m| m.role != "system") {
        let role = if m.role == "assistant" { "model" } else { "user" };
        let parts = parts(req, m)?;
        match out.last_mut().filter(|(last, _)| *last == role) {
            Some((_, found)) => found.extend(parts),
            None => out.push((role, parts)),
        }
    }
    Ok(out.into_iter().map(|(role, parts)| json!({"role": role, "parts": parts})).collect())
}

fn declaration(tool: &Value) -> Value {
    let function = &tool["function"];
    let mut out = json!({"name": function["name"]});
    if let Some(description) = function.get("description") {
        out["description"] = description.clone();
    }
    if function["parameters"].as_object().is_some_and(|p| !p.is_empty()) {
        out["parametersJsonSchema"] = function["parameters"].clone();
    }
    out
}

fn payload(req: &ProviderRequest) -> Result<Value, ProviderError> {
    // Thinking tokens count toward this limit too, so it bounds the bill.
    let mut config = json!({"maxOutputTokens": req.max_tokens});
    if let Some(temperature) = req.temperature {
        config["temperature"] = json!(temperature);
    }
    if !req.stop.is_empty() {
        config["stopSequences"] = json!(req.stop);
    }
    if let Some(format) = &req.response_format {
        config["responseMimeType"] = json!("application/json");
        if format["type"] == "json_schema" {
            config["responseJsonSchema"] = format["json_schema"]["schema"].clone();
        }
    }
    let mut body = json!({"contents": contents(req)?, "generationConfig": config});
    let system = req.messages.iter().filter(|m| m.role == "system");
    let system = system.map(|m| m.content.as_str()).collect::<Vec<_>>().join("\n\n");
    if !system.is_empty() {
        body["systemInstruction"] = json!({"parts": [{"text": system}]});
    }
    if !req.tools.is_empty() {
        let declarations: Vec<_> = req.tools.iter().map(declaration).collect();
        body["tools"] = json!([{"functionDeclarations": declarations}]);
    }
    if let Some(choice) = &req.tool_choice {
        body["toolConfig"] = json!({"functionCallingConfig": match choice {
            Value::Object(named) => json!({
                "mode": "ANY", "allowedFunctionNames": [named["function"]["name"]],
            }),
            _ if choice == "required" => json!({"mode": "ANY"}),
            _ if choice == "none" => json!({"mode": "NONE"}),
            _ => json!({"mode": "AUTO"}),
        }});
    }
    Ok(body)
}

fn usage(body: &Value) -> Option<Usage> {
    let raw = &body["usageMetadata"];
    let count = |name: &str| raw[name].as_i64().unwrap_or(0);
    raw["promptTokenCount"].as_i64()?;
    Some(Usage {
        input_tokens: count("promptTokenCount") + count("toolUsePromptTokenCount"),
        // Thinking is billed as output but counted apart.
        output_tokens: count("candidatesTokenCount") + count("thoughtsTokenCount"),
        cached_tokens: count("cachedContentTokenCount"),
        reasoning_tokens: count("thoughtsTokenCount"),
        ..Usage::default()
    })
}

/// The prompt itself was refused, so there is no candidate.
fn blocked(body: &Value) -> Option<ProviderError> {
    let reason = body["promptFeedback"]["blockReason"].as_str()?;
    let message = format!("Gemini blocked the prompt ({})", reason.to_lowercase());
    Some(ProviderError::new(ErrorClass::ContentPolicy, message))
}

fn finish(reason: &str, called: bool) -> Result<&'static str, ProviderError> {
    let failed = |class, message: &str| Err(ProviderError::ambiguous(class, message));
    match reason {
        "MAX_TOKENS" => Ok("length"),
        "STOP" if called => Ok("tool_calls"),
        "STOP" => Ok("stop"),
        "SAFETY" | "RECITATION" | "LANGUAGE" | "BLOCKLIST" | "PROHIBITED_CONTENT" | "SPII" => {
            Ok("content_filter")
        }
        "MISSING_THOUGHT_SIGNATURE" => failed(
            ErrorClass::InvalidRequest,
            "Gemini needs the thought signature it sent with each tool call",
        ),
        "MALFORMED_FUNCTION_CALL"
        | "UNEXPECTED_TOOL_CALL"
        | "TOO_MANY_TOOL_CALLS"
        | "MALFORMED_RESPONSE" => {
            failed(ErrorClass::Internal, "Gemini produced a tool call that cannot be used")
        }
        _ => failed(ErrorClass::Internal, "Gemini stopped without a usable answer"),
    }
}

/// One part of an answer. Thought summaries are private to Gemini and are skipped.
enum Part {
    Text(String),
    Call(ToolCall),
    Skip,
}

fn read(part: &Value) -> Part {
    let call = &part["functionCall"];
    if let Some(name) = call["name"].as_str() {
        let id = call["id"].as_str().filter(|i| !i.is_empty());
        return Part::Call(ToolCall {
            id: id.map_or_else(
                || super::new_call_id().replacen("call_", MADE_ID, 1),
                |own| format!("{OWN_ID}{own}"),
            ),
            name: name.to_owned(),
            arguments: match &call["args"] {
                Value::Null => "{}".to_owned(),
                args => args.to_string(),
            },
            signature: part["thoughtSignature"].as_str().map(str::to_owned),
            reasoning: vec![],
        });
    }
    match part["text"].as_str() {
        Some(text) if part["thought"] != json!(true) && !text.is_empty() => {
            Part::Text(text.to_owned())
        }
        _ => Part::Skip,
    }
}

pub async fn chat(
    http: &Http,
    req: &ProviderRequest,
    ctx: &CallContext,
) -> Result<Completion, ProviderError> {
    let path = path(&req.model, "generateContent")?;
    let body = http.json(&path, ctx, vec![], &payload(req)?, normalize).await?;
    let candidate = &body["candidates"][0];
    let Some(reason) = candidate["finishReason"].as_str() else {
        return Err(blocked(&body).unwrap_or_else(|| {
            ProviderError::ambiguous(ErrorClass::Internal, "Unexpected response shape")
        }));
    };
    let (mut text, mut tool_calls) = (String::new(), vec![]);
    for part in candidate["content"]["parts"].as_array().into_iter().flatten() {
        match read(part) {
            Part::Text(found) => text.push_str(&found),
            Part::Call(call) => tool_calls.push(call),
            Part::Skip => {}
        }
    }
    Ok(Completion {
        finish_reason: finish(reason, !tool_calls.is_empty())?,
        text,
        tool_calls,
        usage: usage(&body),
        upstream: None,
        refusal: false,
        items: vec![],
        raw: None,
    })
}

pub fn stream(http: Http, req: ProviderRequest, ctx: CallContext) -> Events {
    Box::pin(async_stream::try_stream! {
        let path = path(&req.model, "streamGenerateContent")? + "?alt=sse";
        let chunks = http.sse(path, ctx, vec![], payload(&req)?, normalize);
        tokio::pin!(chunks);
        let (mut index, mut finished, mut started) = (0, false, false);
        while let Some(chunk) = chunks.next().await {
            let chunk = chunk?;
            if chunk["error"].is_object() {
                let mut error = normalize(500, &chunk, &HeaderMap::new());
                error.may_have_executed |= started;
                Err(error)?;
            }
            if let Some(error) = blocked(&chunk) {
                Err(error)?;
            }
            started = true;
            let candidate = &chunk["candidates"][0];
            for part in candidate["content"]["parts"].as_array().into_iter().flatten() {
                match read(part) {
                    Part::Text(text) => yield StreamEvent::text(text),
                    Part::Call(call) => {
                        // Gemini sends each call whole.
                        yield StreamEvent::tool(ToolDelta {
                            index,
                            arguments: call.arguments,
                            id: Some(call.id),
                            name: Some(call.name),
                            signature: call.signature,
                            reasoning: vec![],
                        });
                        index += 1;
                    }
                    Part::Skip => {}
                }
            }
            // Counts are running totals, so the last ones are the ones to keep.
            if let Some(found) = usage(&chunk) {
                yield StreamEvent::usage(Some(found));
            }
            if let Some(reason) = candidate["finishReason"].as_str().filter(|_| !finished) {
                finished = true;
                yield StreamEvent::finish(finish(reason, index > 0)?, None);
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
    let path = path(&req.model, "batchEmbedContents")?;
    let model = format!("models/{}", req.model.strip_prefix("models/").unwrap_or(&req.model));
    let requests = req.inputs.iter().map(|input| {
        let mut one = json!({"model": model, "content": {"parts": [{"text": input}]}});
        if let Some(dimensions) = req.dimensions {
            one["outputDimensionality"] = json!(dimensions);
        }
        one
    });
    let payload = json!({"requests": requests.collect::<Vec<_>>()});
    let body = http.json(&path, ctx, vec![], &payload, normalize).await?;
    let rows = body["embeddings"].as_array().into_iter().flatten().map(|r| &r["values"]);
    Ok(Embeddings { vectors: checked_vectors(rows, req.inputs.len())?, usage: usage(&body) })
}

fn normalize(status: u16, body: &Value, headers: &HeaderMap) -> ProviderError {
    use ErrorClass as E;
    // A failure before a stream starts may arrive as a one-element list.
    let error = if body.is_array() { &body[0]["error"] } else { &body["error"] };
    let message = error["message"]
        .as_str()
        .filter(|m| !m.is_empty())
        .map_or_else(|| format!("Gemini returned HTTP {status}"), str::to_owned);
    let details = || error["details"].as_array().into_iter().flatten();
    let bad_key = details().any(|d| d["reason"] == "API_KEY_INVALID");
    let class = match status {
        _ if bad_key => E::InvalidCredentials,
        401..=403 => E::InvalidCredentials,
        404 => E::Unsupported,
        429 => E::RateLimited,
        502..=504 => E::Unavailable,
        500.. => E::Internal,
        _ => E::InvalidRequest,
    };
    // google.rpc.RetryInfo: "13s"
    let delay = details().find_map(|d| d["retryDelay"].as_str()?.strip_suffix('s')?.parse().ok());
    ProviderError::new(class, message).status(status).retry_after(retry_after(headers).or(delay))
}
