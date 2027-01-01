//! Response bodies and headers.

use base64::{Engine, engine::general_purpose::STANDARD};
use bytes::Bytes;
use serde_json::{Value, json};

use super::{Headers, Run};
use crate::{
    money::usd,
    providers::Usage,
    routing::round,
    schema::{Endpoint, ToolCall},
};

/// Only facts known now: a streamed response has no final latency or cost yet.
pub fn headers(run: &Run) -> Headers {
    let mut out = vec![
        ("x-relay-request-id", run.id.to_string()),
        ("x-relay-cache", run.cache_status.to_owned()),
    ];
    if let Some(found) = &run.semantic {
        out.push(("x-relay-semantic-cache", found.status.to_owned()));
    }
    if let Some(prompt) = &run.body.prompt {
        out.push(("x-relay-prompt", format!("{}@{}", prompt.name, prompt.version)));
    }
    let last = run.attempts.last().map(|a| &a.model);
    if run.provider.is_some() || last.is_some() {
        let or = |known: &Option<String>, other: Option<&String>| {
            known.as_ref().or(other).cloned().unwrap_or_default()
        };
        out.push(("x-relay-provider", or(&run.provider, last.map(|m| &m.provider.slug))));
        out.push(("x-relay-model", or(&run.model, last.map(|m| &m.upstream_id))));
        // Says when the answer was translated from another API than the one that was called.
        if let Some(a) = run.attempts.last().filter(|_| run.embeddings.is_none())
            && (run.body.endpoint != Endpoint::Chat || a.wire != run.body.endpoint.wire())
        {
            out.push(("x-relay-upstream-api", a.wire.name().to_owned()));
        }
        out.push(("x-relay-fallback-count", run.fallback_count().to_string()));
    }
    if run.body.endpoint == Endpoint::Messages {
        out.push(("request-id", run.id.to_string())); // where Anthropic's SDKs look for it
    }
    if let Some(ms) = run.latency_ms {
        out.push(("x-relay-latency-ms", format!("{ms:.0}")));
    }
    if let Some(limit) = &run.limit {
        let requests =
            run.buckets.iter().zip(&limit.remaining).filter(|(b, _)| b.metric == "requests");
        if let Some((bucket, left)) = requests.min_by_key(|(_, left)| **left) {
            out.push(("x-ratelimit-limit", bucket.per_minute.to_string()));
            out.push(("x-ratelimit-remaining", left.to_string()));
        }
    }
    out
}

pub fn meta(run: &Run) -> Value {
    let mut out = json!({
        "request_id": run.id,
        "provider": run.provider,
        "model": run.model,
        "strategy": run.decision.as_ref().map(|d| &d.policy.strategy),
        "attempts": run.attempts.len(),
        "fallback_count": run.fallback_count(),
        "cache": run.cache_status,
        "cost_usd": usd(run.cost_micro()),
        "cost_status": run.cost_status(),
        "latency_ms": round(run.latency_ms.unwrap_or(0.0), 1),
        "ttft_ms": run.ttft_ms.map(|v| round(v, 1)),
        "trace_id": run.trace_id,
        "simulated": run.simulated,
    });
    if let Some(found) = &run.semantic {
        out["semantic_cache"] = json!({"status": found.status, "reason": found.reason});
    }
    if let Some(prompt) = &run.body.prompt {
        out["prompt"] = prompt.as_json();
    }
    out
}

fn usage_json(usage: Usage) -> Value {
    json!({
        "prompt_tokens": usage.input_tokens,
        "completion_tokens": usage.output_tokens,
        "total_tokens": usage.input_tokens + usage.output_tokens,
    })
}

fn envelope(run: &Run, object: &str) -> Value {
    json!({
        "id": format!("chatcmpl-{}", run.id.simple()),
        "object": object,
        "created": run.created_at.timestamp(),
        "model": run.model,
    })
}

pub fn completion(run: &Run, usage: Usage) -> Value {
    let mut body = envelope(run, "chat.completion");
    let mut message = json!({"role": "assistant", "content": run.text});
    if !run.tool_calls.is_empty() {
        if run.text.is_empty() {
            message["content"] = Value::Null;
        }
        message["tool_calls"] = run.tool_calls.iter().map(ToolCall::to_openai).collect();
    }
    body["choices"] = json!([{
        "index": 0,
        "message": message,
        "finish_reason": run.finish_reason,
        "logprobs": null,
    }]);
    body["usage"] = usage_json(usage);
    body["relay"] = meta(run);
    body
}

pub fn embeddings(run: &Run, usage: Usage) -> Value {
    let base64 = run.embeddings.as_ref().is_some_and(|e| e.base64);
    let data = run.vectors.iter().enumerate().map(|(index, vector)| {
        let embedding = if base64 {
            let bytes: Vec<u8> = vector.iter().flat_map(|x| (*x as f32).to_le_bytes()).collect();
            json!(STANDARD.encode(bytes))
        } else {
            json!(vector)
        };
        json!({"object": "embedding", "index": index, "embedding": embedding})
    });
    json!({
        "object": "list",
        "data": data.collect::<Vec<_>>(),
        "model": run.model,
        "usage": {"prompt_tokens": usage.input_tokens, "total_tokens": usage.input_tokens},
        "relay": meta(run),
    })
}

pub fn sse(body: &Value) -> Bytes {
    Bytes::from(format!("data: {body}\n\n"))
}

fn chunk_json(run: &Run, delta: Value, finish: Option<&str>) -> Value {
    let mut body = envelope(run, "chat.completion.chunk");
    body["choices"] =
        json!([{"index": 0, "delta": delta, "finish_reason": finish, "logprobs": null}]);
    body
}

pub fn chunk(run: &Run, delta: Value, finish: Option<&str>) -> Bytes {
    sse(&chunk_json(run, delta, finish))
}

/// A chunk of text, of which only the text differs from one to the next. Everything around it is
/// written once for the stream, not once for every word.
pub struct TextChunk {
    before: String,
    after: String,
}

/// Stands for the text. JSON escapes it, so what it becomes cannot be part of anything else.
const PLACE: &str = "\u{1}relay\u{1}";

impl TextChunk {
    pub fn of(run: &Run) -> Self {
        Self::from(&chunk_json(run, json!({"content": PLACE}), None))
    }

    fn from(chunk: &Value) -> Self {
        let (whole, place) = (format!("data: {chunk}\n\n"), json!(PLACE).to_string());
        // The model's name comes before the text and could hold anything.
        let (before, after) = whole.rsplit_once(&place).expect("the text is in the chunk");
        Self { before: before.into(), after: after.into() }
    }

    pub fn with(&self, text: &str) -> Bytes {
        let mut out = Vec::with_capacity(self.before.len() + text.len() + self.after.len() + 8);
        out.extend_from_slice(self.before.as_bytes());
        serde_json::to_writer(&mut out, text).expect("text is JSON");
        out.extend_from_slice(self.after.as_bytes());
        out.into()
    }
}

/// The finish chunk also carries Relay metadata, which is final only now.
pub fn closing(run: &Run, usage: Usage) -> Vec<Bytes> {
    let mut last = chunk_json(run, json!({}), run.finish_reason.as_deref());
    last["relay"] = meta(run);
    let mut parts = vec![sse(&last)];
    if run.body.include_usage {
        let mut body = envelope(run, "chat.completion.chunk");
        body["choices"] = json!([]);
        body["usage"] = usage_json(usage);
        parts.push(sse(&body));
    }
    parts.push(Bytes::from_static(b"data: [DONE]\n\n"));
    parts
}

pub fn attempt_summary(run: &Run) -> Vec<Value> {
    run.attempts
        .iter()
        .map(|a| {
            json!({
                "provider": a.model.provider.slug,
                "model": a.model.upstream_id,
                "error": a.error.as_ref().map(|e| e.kind.name()),
                "latency_ms": round(a.latency_ms, 1),
            })
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_chunk_written_in_parts_is_the_same_to_the_byte() {
        for model in ["openai/gpt", "odd \"name\" \u{1}relay\u{1}\n"] {
            let whole = |text: &str| {
                json!({
                    "id": "chatcmpl-1", "object": "chat.completion.chunk", "created": 7,
                    "model": model,
                    "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": null,
                                 "logprobs": null}],
                })
            };
            let parts = TextChunk::from(&whole(PLACE));
            for text in
                ["", "word ", "\"quoted\" \\ \n\t\u{8}\u{1}", "né 漢字 🦀", PLACE, "</script>"]
            {
                assert_eq!(parts.with(text), sse(&whole(text)), "{text:?}");
            }
        }
    }
}
