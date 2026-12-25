//! Deterministic simulated providers for development, demos, tests and benchmarks.
//!
//! They run in process and never touch the network, but fail in the same ways real providers
//! do, so the gateway around them is exercised for real. Faults are read from Redis on every
//! call, so all replicas see the same simulated outage.

use std::time::Duration;

use sha2::{Digest, Sha256};
use tokio::time::{Instant, sleep, sleep_until};

use super::{
    CallContext, Completion, ErrorClass, Events, ProviderError, ProviderRequest, StreamEvent, Usage,
};
use crate::state::{Fault, Store};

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

fn answer(req: &ProviderRequest, slug: &str) -> (Vec<String>, Usage, &'static str) {
    let prompt = req.messages.iter().map(|m| m.content.as_str()).collect::<Vec<_>>().join("\n");
    let seed = Sha256::digest(format!("{slug}:{}:{prompt}", req.model));
    let last = req.messages.iter().rev().find(|m| m.role == "user").map_or("", |m| &m.content);
    let quoted = last.split_whitespace().collect::<Vec<_>>().join(" ");
    let quoted: String = quoted.chars().take(80).collect();
    let text = format!(
        "[Simulated response from {slug}] {} You asked: \"{quoted}\". {}",
        OPENERS[usize::from(seed[0]) % 3],
        BODY[..2 + usize::from(seed[1]) % 3].join(" "),
    );
    let mut words: Vec<String> = text.split(' ').map(|w| format!("{w} ")).collect();
    let limit = usize::try_from(req.max_tokens).unwrap_or(usize::MAX);
    let mut finish = "stop";
    if words.len() > limit {
        words.truncate(limit);
        finish = "length";
    }
    if let Some(last) = words.last_mut() {
        last.truncate(last.trim_end().len());
    }
    let input = (prompt.chars().count() / 4).max(1);
    let usage = Usage { input_tokens: input as i64, output_tokens: words.len() as i64 };
    (words, usage, finish)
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
    let (words, usage, finish_reason) = answer(req, &ctx.slug);
    Ok(Completion { text: words.concat(), finish_reason, usage: Some(usage) })
}

pub fn stream(store: Store, req: ProviderRequest, ctx: CallContext) -> Events {
    Box::pin(async_stream::try_stream! {
        let fault = fault(&store, &ctx).await?;
        let ms = latency(&req, &ctx.slug, &fault);
        let (words, usage, finish) = answer(&req, &ctx.slug);
        let gap = Duration::from_secs_f64((ms / words.len() as f64).clamp(0.0, 20.0) / 1000.0);
        pause(ms * 0.6).await;
        // Timers round up to a millisecond. Due times keep that from adding up over the words.
        let mut due = Instant::now();
        for (i, word) in words.into_iter().enumerate() {
            if i == 12 && fault.mode.as_deref() == Some("mid_stream") {
                Err(ProviderError::ambiguous(ErrorClass::Connection, "Simulated mid-stream disconnect"))?;
            }
            yield StreamEvent::text(word);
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
            });
            let req = ProviderRequest {
                model: c["model"].as_str().unwrap().into(),
                messages: messages.collect(),
                max_tokens: c["max_tokens"].as_i64().unwrap(),
                temperature: None,
                stop: vec![],
            };
            let slug = c["slug"].as_str().unwrap();
            let (words, usage, finish) = answer(&req, slug);
            assert_eq!(serde_json::json!(words), c["words"]);
            assert_eq!(serde_json::json!([usage.input_tokens, usage.output_tokens]), c["usage"]);
            assert_eq!(finish, c["finish"]);
            let ms = latency(&req, slug, &Fault::default());
            assert!((ms - c["latency_ms"].as_f64().unwrap()).abs() < 1e-6);
        }
    }
}
