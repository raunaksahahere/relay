//! Deterministic simulated providers for development, demos, tests and benchmarks.
//!
//! They run in process and never touch the network, but fail in the same ways real providers
//! do, so the gateway around them is exercised for real. Faults are read from Redis on every
//! call, so all replicas see the same simulated outage.

use std::time::Duration;

use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use tokio::time::{Instant, sleep, sleep_until};

use super::{
    CallContext, Completion, EmbeddingCall, Embeddings, ErrorClass, Events, Item, Part,
    ProviderError, ProviderRequest, StreamEvent, ToolCall, ToolDelta, Usage, Wire,
};
use crate::{
    schema::Sealed,
    state::{Fault, Store},
};

/// The simulated embedding model in which similar sentences are close.
const WORDS: &str = "sim-embed-words";

const OPENERS: [&str; 3] = [
    "Here is a short, direct answer.",
    "In plain terms, it works like this.",
    "The key idea is simple.",
];
const BODY: [&str; 4] = [
    "A distributed system is a group of independent computers that cooperate over a network and \
     appear to their users as one system.",
    "Because any machine or link can fail, the design has to assume partial failure and keep \
     working around it.",
    "Coordination has a cost: the more strictly nodes must agree, the more latency each operation \
     pays.",
    "Good systems make that trade-off explicit, retry only what is safe to repeat, and expose \
     enough signals to explain what happened.",
];

/// The smallest value of a JSON schema's declared type, the same in both engines.
fn sample(schema: &Value, depth: usize) -> Value {
    let Some(object) = schema.as_object().filter(|_| depth <= 8) else {
        return json!("example");
    };
    if let Some(value) = object.get("const") {
        return value.clone();
    }
    if let Some(first) = object.get("enum").and_then(|e| e.as_array()?.first()) {
        return first.clone();
    }
    let mut kind = object.get("type");
    if let Some(Value::Array(kinds)) = kind {
        kind = kinds.iter().find(|k| *k != "null");
    }
    let kind = kind.and_then(Value::as_str).unwrap_or("");
    let properties = object.get("properties").and_then(Value::as_object);
    if kind == "object" || properties.is_some() {
        let wanted = object.get("required").and_then(Value::as_array);
        let keys = properties.into_iter().flatten();
        let found: Map<String, Value> = keys
            .filter(|(k, _)| wanted.is_none_or(|w| w.iter().any(|x| x == k.as_str())))
            .map(|(k, v)| (k.clone(), sample(v, depth + 1)))
            .collect();
        return Value::Object(found);
    }
    match kind {
        "array" => object.get("items").map_or_else(|| json!([]), |i| json!([sample(i, depth + 1)])),
        "integer" | "number" => json!(1),
        "boolean" => json!(true),
        "null" => Value::Null,
        _ => json!("example"),
    }
}

/// Which tools the simulated model calls: forced ones, else whenever a user just spoke.
///
/// Every tool named in the message is called, so parallel calls can be tried by asking.
fn tool_calls(req: &ProviderRequest, seed: &[u8]) -> Vec<ToolCall> {
    let Some(last) = req.messages.last() else { return vec![] };
    let choice = req.tool_choice.as_ref();
    if req.tools.is_empty() || choice.is_some_and(|c| c == "none") {
        return vec![];
    }
    let functions = req.tools.iter().map(|t| &t["function"]);
    let name = |f: &Value| f["name"].as_str().unwrap_or("").to_owned();
    let mut chosen: Vec<&Value> = match choice {
        Some(named @ Value::Object(_)) => {
            functions.clone().filter(|f| f["name"] == named["function"]["name"]).collect()
        }
        _ if choice.is_some_and(|c| c == "required") || last.role == "user" => {
            let named: Vec<_> =
                functions.clone().filter(|f| last.content.contains(&name(f))).collect();
            if named.is_empty() { functions.clone().take(1).collect() } else { named }
        }
        _ => return vec![],
    };
    if req.parallel_tool_calls == Some(false) {
        chosen.truncate(1);
    }
    let prefix = &hex::encode(seed)[..20];
    let arguments = |f: &Value| match &f["parameters"] {
        Value::Object(o) if !o.is_empty() => sample(&f["parameters"], 0).to_string(),
        _ => sample(&json!({"type": "object"}), 0).to_string(),
    };
    chosen
        .into_iter()
        .enumerate()
        .map(|(i, f)| ToolCall {
            id: format!("call_{prefix}{i}"),
            name: name(f),
            arguments: arguments(f),
            signature: None,
            reasoning: vec![],
        })
        .collect()
}

fn extras_length(req: &ProviderRequest) -> usize {
    let mut parts = Vec::new();
    if !req.tools.is_empty() {
        parts.push(json!(req.tools).to_string());
    }
    parts.extend(req.messages.iter().flat_map(|m| &m.tool_calls).map(|c| c.arguments.clone()));
    parts.extend(req.response_format.iter().map(Value::to_string));
    parts.iter().map(|p| p.chars().count()).sum()
}

fn pieces(text: &str) -> Vec<String> {
    let chars: Vec<char> = text.chars().collect();
    chars.chunks(8).map(|c| c.iter().collect()).collect()
}

struct Answer {
    words: Vec<String>,
    usage: Usage,
    finish: &'static str,
    calls: Vec<ToolCall>,
}

/// Images as this simulation counts them: 32-pixel patches, as in the seeded catalogue.
fn image_tokens(req: &ProviderRequest) -> (usize, i64) {
    let images = req.messages.iter().flat_map(|m| &m.parts).filter_map(|p| match p {
        Part::Image(image) => Some(&image.facts),
        Part::Text(_) => None,
    });
    images.fold((0, 0), |(count, sum), i| {
        let patches = i64::from(i.width.div_ceil(32)) * i64::from(i.height.div_ceil(32));
        (count + 1, sum + patches.min(1536))
    })
}

/// Tokens "spent thinking", which a real model also takes out of the output limit.
fn reasoning_tokens(req: &ProviderRequest) -> i64 {
    let wanted = match req.effort {
        Some("low") => 8,
        Some("medium") => 16,
        Some("high") => 32,
        Some("xhigh" | "max") => 64,
        _ => 0,
    };
    wanted.min(req.max_tokens / 2)
}

/// The item a Responses deployment would send before its answer. Its content is a fixed marker,
/// because there was no reasoning.
fn reasoning(req: &ProviderRequest, ctx: &CallContext) -> Vec<StreamEvent> {
    if req.wire != Wire::Responses || reasoning_tokens(req) == 0 {
        return vec![];
    }
    let origin = Sealed::origin_of(ctx.provider_id, &req.model);
    let sealed = Sealed::close(&origin, "rs_simulated", "simulated");
    vec![StreamEvent::item(Item::ReasoningStarted), StreamEvent::item(Item::Reasoning { sealed })]
}

fn quote(text: &str) -> String {
    let joined = text.split_whitespace().collect::<Vec<_>>().join(" ");
    joined.chars().take(80).collect()
}

fn answer(req: &ProviderRequest, slug: &str) -> Answer {
    let prompt = req.messages.iter().map(|m| m.content.as_str()).collect::<Vec<_>>().join("\n");
    let seed = Sha256::digest(format!("{slug}:{}:{prompt}", req.model));
    let last = req.messages.iter().rev().find(|m| m.role == "user").map_or("", |m| &m.content);
    let quoted = quote(last);
    let (images, image_tokens) = image_tokens(req);
    let text_tokens = ((prompt.chars().count() + extras_length(req)) / 4).max(1) as i64;
    let input_tokens = text_tokens + image_tokens;
    let reasoning_tokens = reasoning_tokens(req);
    let limit = usize::try_from(req.max_tokens - reasoning_tokens).unwrap_or(usize::MAX);
    let used = |words: usize| Usage {
        input_tokens,
        output_tokens: words as i64 + reasoning_tokens,
        reasoning_tokens,
        ..Usage::default()
    };
    let calls = tool_calls(req, &seed);
    let called: usize = calls.iter().map(|c| pieces(&c.arguments).len()).sum();
    if !calls.is_empty() && called <= limit {
        return Answer { words: vec![], usage: used(called), finish: "tool_calls", calls };
    }
    let mut words: Vec<String> = if let Some(format) = &req.response_format {
        let value = if format["type"] == "json_schema" {
            sample(&format["json_schema"]["schema"], 0)
        } else {
            json!({"simulated": true, "answer": quoted})
        };
        pieces(&value.to_string())
    } else {
        let said = match req.messages.last() {
            Some(result) if result.role == "tool" => {
                format!("The tool returned: \"{}\".", quote(&result.content))
            }
            _ if images > 0 => format!(
                "You asked: \"{quoted}\", with {images} image(s) that a simulation cannot see."
            ),
            _ => format!("You asked: \"{quoted}\"."),
        };
        let text = format!(
            "[Simulated response from {slug}] {} {said} {}",
            OPENERS[usize::from(seed[0]) % 3],
            BODY[..2 + usize::from(seed[1]) % 3].join(" "),
        );
        text.split(' ').map(|w| format!("{w} ")).collect()
    };
    let mut finish = "stop";
    if words.len() > limit {
        words.truncate(limit);
        finish = "length";
    }
    if let Some(last) = words.last_mut().filter(|_| req.response_format.is_none()) {
        last.truncate(last.trim_end().len());
    }
    let usage = used(words.len());
    Answer { words, usage, finish, calls: vec![] }
}

/// Response time in ms: typical for the simulated provider, with deterministic jitter.
fn latency(req: &ProviderRequest, slug: &str, fault: &Fault) -> f64 {
    if let Some(ms) = fault.latency_ms {
        return ms;
    }
    let mut hash = Sha256::new();
    req.messages.iter().for_each(|m| hash.update(&m.content));
    let spread = f64::from(hash.finalize()[2]) / 255.0;
    let base = match slug {
        "openai-sim" => 180.0,
        "anthropic-sim" => 240.0,
        "ollama-sim" => 90.0,
        _ => 150.0,
    };
    base * (0.8 + 0.4 * spread)
}

async fn pause(ms: f64) {
    sleep(Duration::from_secs_f64(ms.max(0.0) / 1000.0)).await;
}

async fn fault(store: &Store, ctx: &CallContext) -> Result<Fault, ProviderError> {
    if !ctx.faults {
        return Ok(Fault::default());
    }
    let fault = store.take_fault(ctx.provider_id).await.map_err(|_| {
        ProviderError::new(ErrorClass::Unavailable, "Simulation state is unavailable")
    })?;
    let fail = |kind, message: &str| Err(ProviderError::new(kind, message));
    let http =
        |kind, status: u16, message: &str| Err(ProviderError::new(kind, message).status(status));
    match fault.mode.as_deref() {
        Some("timeout") => {
            sleep(Duration::from_secs(3600)).await; // ended by the attempt timeout
            Ok(fault)
        }
        Some("http_500") => http(ErrorClass::Internal, 500, "Simulated HTTP 500"),
        Some("http_503") => http(ErrorClass::Unavailable, 503, "Simulated HTTP 503"),
        Some("rate_limit") => {
            let error = ProviderError::new(ErrorClass::RateLimited, "Simulated HTTP 429");
            Err(error.status(429).retry_after(Some(20.0)))
        }
        Some("connection") => fail(ErrorClass::Connection, "Simulated connection refused"),
        Some("invalid_credentials") => {
            http(ErrorClass::InvalidCredentials, 401, "Simulated HTTP 401")
        }
        Some("content_policy") => http(ErrorClass::ContentPolicy, 400, "Simulated policy refusal"),
        _ => Ok(fault),
    }
}

pub async fn chat(
    store: &Store,
    req: &ProviderRequest,
    ctx: &CallContext,
) -> Result<Completion, ProviderError> {
    let fault = fault(store, ctx).await?;
    let ms = latency(req, &ctx.slug, &fault);
    if fault.mode.as_deref() == Some("mid_stream") {
        pause(ms / 2.0).await;
        return Err(ProviderError::ambiguous(ErrorClass::Connection, "Simulated connection loss"));
    }
    pause(ms).await;
    let found = answer(req, &ctx.slug);
    let mut done = Completion {
        text: found.words.concat(),
        finish_reason: found.finish,
        usage: Some(found.usage),
        tool_calls: found.calls,
        upstream: None,
        refusal: false,
        items: vec![],
        raw: None,
    };
    let mut items = reasoning(req, ctx);
    if !items.is_empty() {
        items.extend(done.steps());
        done.items = items;
    }
    Ok(done)
}

/// Deterministic and meaningless: equal inputs match, and nothing else is promised.
/// Says nothing about how a sentence is built.
const FILLER: &[&str] = &[
    "a", "an", "the", "is", "are", "was", "were", "be", "do", "does", "did", "can", "could",
    "will", "would", "should", "i", "you", "your", "we", "it", "of", "for", "to", "in", "on", "at",
    "by", "with", "and", "or", "how", "what", "which", "who", "please", "tell", "explain",
    "describe", "about", "there", "have", "has", "get", "way", "process", "possible", "that", "if",
    "any",
];
/// The few words this toy knows to mean the same. The first stands for all.
const SAME: &[&[&str]] = &[
    &["ship", "shipping", "shipped", "deliver", "delivery", "delivered"],
    &["refund", "refunded", "reimburse", "reimbursement"],
    &["take", "duration", "long"],
    &["reset", "resetting", "change", "changing"],
    &["cost", "price", "pricing", "much"],
    &["cancel", "cancelling", "cancellation"],
    &["accept", "accepted", "accepting"],
    &["store", "shop"],
    &["buy", "purchase", "purchasing"],
    &["open", "opening"],
];

/// Counts words, whatever their order: enough to try the semantic cache without a model, and
/// no evidence of how it does with a real one.
pub(crate) fn counted(text: &str, size: usize) -> Vec<f64> {
    let mut out = vec![0.0; size];
    let lower = text.to_ascii_lowercase();
    for word in lower.split(|c: char| !c.is_ascii_alphanumeric()) {
        if word.is_empty() || FILLER.contains(&word) {
            continue;
        }
        let known = |w: &str| SAME.iter().find(|line| line.contains(&w)).map(|line| line[0]);
        let single = if word.len() > 3 { word.strip_suffix('s').unwrap_or(word) } else { word };
        let word = known(word).or_else(|| known(single)).unwrap_or(single);
        let hash = Sha256::digest(word);
        let place = u32::from_be_bytes([hash[0], hash[1], hash[2], hash[3]]) as usize % size;
        out[place] += if hash[4] % 2 == 0 { 1.0 } else { -1.0 };
    }
    out
}

fn vector(model: &str, text: &str, size: usize) -> Vec<f64> {
    if model == WORDS {
        return counted(text, size);
    }
    let seed = Sha256::digest(format!("{model}:{text}"));
    let blocks = (0..size.div_ceil(32)).flat_map(|i| {
        let mut hash = Sha256::new();
        hash.update(seed);
        hash.update([(i % 256) as u8, (i >> 8) as u8]);
        hash.finalize()
    });
    blocks.take(size).map(|b| (f64::from(b) - 128.0) / 128.0).collect()
}

pub async fn embed(
    store: &Store,
    req: &EmbeddingCall,
    ctx: &CallContext,
) -> Result<Embeddings, ProviderError> {
    let fault = fault(store, ctx).await?;
    if fault.mode.as_deref() == Some("mid_stream") {
        return Err(ProviderError::ambiguous(ErrorClass::Connection, "Simulated connection loss"));
    }
    pause(fault.latency_ms.unwrap_or(30.0)).await;
    let usual = if req.model == WORDS { 256 } else { 16 };
    let size = req.dimensions.and_then(|d| usize::try_from(d).ok()).unwrap_or(usual);
    let input_tokens = req.inputs.iter().map(|t| (t.chars().count() / 4).max(1) as i64).sum();
    Ok(Embeddings {
        vectors: req.inputs.iter().map(|t| vector(&req.model, t, size)).collect(),
        usage: Some(Usage { input_tokens, ..Usage::default() }),
    })
}

pub fn stream(store: Store, req: ProviderRequest, ctx: CallContext) -> Events {
    Box::pin(async_stream::try_stream! {
        let fault = fault(&store, &ctx).await?;
        let ms = latency(&req, &ctx.slug, &fault);
        let Answer { words, usage, finish, calls } = answer(&req, &ctx.slug);
        let short = !calls.is_empty() || req.response_format.is_some();
        let mut events = reasoning(&req, &ctx);
        events.extend(words.into_iter().map(StreamEvent::text));
        for (index, call) in calls.into_iter().enumerate() {
            events.push(StreamEvent::tool(ToolDelta {
                index,
                arguments: String::new(),
                id: Some(call.id),
                name: Some(call.name),
                signature: None,
                reasoning: vec![],
            }));
            events.extend(pieces(&call.arguments).into_iter().map(|arguments| {
                StreamEvent::tool(ToolDelta { index, arguments, ..ToolDelta::default() })
            }));
        }
        // A simulated disconnect lands mid-answer even when the answer is a short call.
        let break_at = if short { events.len().saturating_sub(1).min(12) } else { 12 };
        let gap = Duration::from_secs_f64((ms / events.len() as f64).clamp(0.0, 20.0) / 1000.0);
        pause(ms * 0.6).await;
        // Timers round up to a millisecond. Due times keep that from adding up over the words.
        let mut due = Instant::now();
        for (i, event) in events.into_iter().enumerate() {
            if i == break_at && fault.mode.as_deref() == Some("mid_stream") {
                Err(ProviderError::ambiguous(ErrorClass::Connection, "Simulated mid-stream disconnect"))?;
            }
            yield event;
            due += gap;
            sleep_until(due).await;
        }
        yield StreamEvent::finish(finish, Some(usage));
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::providers::ChatMessage;

    #[test]
    fn simulates_exactly_what_python_does() {
        let cases: Vec<serde_json::Value> =
            serde_json::from_str(include_str!("../../tests/fixtures/mock.json")).unwrap();
        for c in cases {
            let messages = c["messages"].as_array().unwrap().iter().map(|m| ChatMessage {
                role: if m[0] == "user" { "user" } else { "system" },
                content: m[1].as_str().unwrap().into(),
                ..ChatMessage::default()
            });
            let req = ProviderRequest {
                model: c["model"].as_str().unwrap().into(),
                messages: messages.collect(),
                max_tokens: c["max_tokens"].as_i64().unwrap(),
                ..ProviderRequest::default()
            };
            let slug = c["slug"].as_str().unwrap();
            let Answer { words, usage, finish, .. } = answer(&req, slug);
            assert_eq!(serde_json::json!(words), c["words"]);
            assert_eq!(serde_json::json!([usage.input_tokens, usage.output_tokens]), c["usage"]);
            assert_eq!(finish, c["finish"]);
            let ms = latency(&req, slug, &Fault::default());
            assert!((ms - c["latency_ms"].as_f64().unwrap()).abs() < 1e-6);
        }
    }

    #[test]
    fn simulates_tools_and_formats_as_python_does() {
        let files: Vec<Value> =
            serde_json::from_str(include_str!("../../tests/fixtures/mock_tools.json")).unwrap();
        for c in files[0]["chat"].as_array().unwrap() {
            let text = |v: &Value| v.as_str().unwrap_or("").to_owned();
            let messages = c["messages"].as_array().unwrap().iter().map(|m| ChatMessage {
                role: match m["role"].as_str().unwrap() {
                    "user" => "user",
                    "assistant" => "assistant",
                    _ => "tool",
                },
                content: text(&m["content"]),
                tool_calls: m["tool_calls"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .map(|t| ToolCall {
                        id: text(&t["id"]),
                        name: text(&t["name"]),
                        arguments: text(&t["arguments"]),
                        signature: None,
                        reasoning: vec![],
                    })
                    .collect(),
                tool_call_id: m["tool_call_id"].as_str().map(str::to_owned),
                ..ChatMessage::default()
            });
            let given = |key: &str| Some(c[key].clone()).filter(|v| !v.is_null());
            let req = ProviderRequest {
                model: "sim-gpt-small".into(),
                messages: messages.collect(),
                max_tokens: c["max_tokens"].as_i64().unwrap(),
                tools: c["tools"].as_array().unwrap().clone(),
                tool_choice: given("tool_choice"),
                parallel_tool_calls: c["parallel_tool_calls"].as_bool(),
                response_format: given("response_format"),
                ..ProviderRequest::default()
            };
            let found = answer(&req, "openai-sim");
            assert_eq!(json!(found.words), c["words"], "{c}");
            assert_eq!(
                json!([found.usage.input_tokens, found.usage.output_tokens]),
                c["usage"],
                "{c}"
            );
            assert_eq!(found.finish, c["finish"], "{c}");
            let calls: Vec<_> = found
                .calls
                .iter()
                .map(|t| json!({"id": t.id, "name": t.name, "arguments": t.arguments}))
                .collect();
            assert_eq!(json!(calls), c["calls"], "{c}");
        }
        for v in files[0]["vectors"].as_array().unwrap() {
            let size = v[2].as_u64().unwrap() as usize;
            assert_eq!(json!(vector("sim-embed", v[1].as_str().unwrap(), size)), v[0]);
        }
    }
}
