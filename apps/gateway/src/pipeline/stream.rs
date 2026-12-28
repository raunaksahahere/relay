//! Streamed answers. Once content reaches the client the provider can no longer change.

use std::time::Duration;

use bytes::Bytes;
use futures_util::StreamExt;
use serde_json::{Value, json};
use tokio::sync::mpsc;
use tokio_util::sync::CancellationToken;

use super::{
    Run,
    attempts::{cancelled, succeed},
    shapes,
};
use crate::{
    app::App,
    error::RelayError,
    metrics::{METRICS, provider_label},
    providers::{ErrorClass, Events, ProviderError, StreamEvent, Usage},
    routing::round,
    telemetry,
};

/// A provider stream that has produced its first event, so it can be committed to.
pub struct Started {
    first: StreamEvent,
    rest: Events,
}

pub struct Opened {
    pub attempt: usize,
    pub started: Started,
}

/// Waits for the first real event. Until then a fallback is invisible to the client.
pub async fn open(mut events: Events) -> Result<Started, ProviderError> {
    let mut upstream = None;
    while let Some(event) = events.next().await {
        let mut event = event?;
        upstream = event.upstream.take().or(upstream);
        if !event.text.is_empty() || event.finish_reason.is_some() || event.tool.is_some() {
            event.upstream = upstream;
            return Ok(Started { first: event, rest: events });
        }
    }
    Err(ProviderError::ambiguous(ErrorClass::Internal, "Provider sent an empty stream"))
}

enum End {
    Provider(ProviderError),
    ClientGone,
}

impl App {
    pub(super) async fn stream_body(
        &self,
        run: &mut Run,
        opened: Opened,
        client: &mpsc::Sender<Bytes>,
        gone: &CancellationToken,
    ) {
        let i = opened.attempt;
        let model = run.attempts[i].model.clone();
        let slug = model.provider.slug.as_str();
        run.provider = Some(slug.to_owned());
        run.model = Some(model.upstream_id.clone());
        let now = run.now_ms();
        run.attempts[i].ttft_ms = Some(now - run.attempts[i].started_ms);
        run.ttft_ms = Some(now);
        METRICS.ttft.with_label_values(&[provider_label(slug)]).observe(now / 1000.0);
        run.event(
            "first_token",
            format!("First token from {slug}"),
            "ok",
            json!({"provider": slug}),
        );
        let _span = telemetry::child(&run.span, "response.stream", vec![]);

        // Returns with the provider connection closed, whichever way the stream ended.
        match self.forward(run, i, opened.started, client, gone).await {
            Ok((finish, usage)) => {
                let calls = run.attempts[i].tool_calls();
                let text = std::mem::take(&mut run.attempts[i].text);
                succeed(run, i, text, finish, usage, calls);
                let took = round(run.attempts[i].latency_ms, 1);
                run.event(
                    "response",
                    "Stream completed",
                    "ok",
                    json!({"provider": slug, "took_ms": took}),
                );
                self.finish(run).await;
                for chunk in shapes::closing(run, run.tokens()) {
                    if self.deliver(run, client, chunk).await.is_err() {
                        break;
                    }
                }
            }
            Err(End::Provider(error)) => {
                run.status = "interrupted";
                run.http_status = Some(200);
                run.error_code = Some("stream_interrupted");
                run.error_message = Some(error.message.clone());
                run.text = run.attempts[i].text.clone();
                run.tool_calls = run.attempts[i].tool_calls();
                let message = format!(
                    "The provider stream was interrupted after partial output: {}",
                    error.message
                );
                self.attempt_failed(run, i, error).await;
                run.event(
                    "interrupted",
                    "Stream interrupted after content was sent; not switching provider",
                    "error",
                    json!({"provider": slug}),
                );
                self.finish(run).await;
                let error = RelayError::new(502, "stream_interrupted", message)
                    .kind("provider_error")
                    .details(json!({"relay": shapes::meta(run)}));
                let body = error.body(Some(&run.id.to_string()));
                let _ = self.deliver(run, client, shapes::sse(&body)).await;
            }
            Err(End::ClientGone) => {
                // Charge for what was produced.
                run.status = "cancelled";
                run.error_code = Some("client_disconnected");
                run.text = run.attempts[i].text.clone();
                run.tool_calls = run.attempts[i].tool_calls();
                run.event(
                    "cancelled",
                    "Client disconnected; upstream closed",
                    "error",
                    Value::Null,
                );
                cancelled(run, i);
                self.finish(run).await;
            }
        }
    }

    async fn forward(
        &self,
        run: &mut Run,
        i: usize,
        started: Started,
        client: &mpsc::Sender<Bytes>,
        gone: &CancellationToken,
    ) -> Result<(&'static str, Option<Usage>), End> {
        let Started { first: mut event, mut rest } = started;
        let (mut finish, mut usage) = (None, None);
        let hello = shapes::chunk(run, json!({"role": "assistant", "content": ""}), None);
        self.deliver(run, client, hello).await?;
        loop {
            if event.upstream.is_some() {
                run.attempts[i].upstream = event.upstream.take();
            }
            if !event.text.is_empty() {
                run.attempts[i].text.push_str(&event.text);
                let chunk = shapes::chunk(run, json!({"content": event.text}), None);
                self.deliver(run, client, chunk).await?;
            }
            if let Some(delta) = &event.tool {
                run.attempts[i].add(delta);
                let mut call =
                    json!({"index": delta.index, "function": {"arguments": delta.arguments}});
                if let Some(id) = &delta.id {
                    call["id"] = json!(id);
                    call["type"] = json!("function");
                    call["function"]["name"] = json!(delta.name);
                }
                if let Some(signature) = &delta.signature {
                    call["extra_content"] = json!({"google": {"thought_signature": signature}});
                }
                let chunk = shapes::chunk(run, json!({"tool_calls": [call]}), None);
                self.deliver(run, client, chunk).await?;
            }
            finish = event.finish_reason.or(finish);
            usage = event.usage.or(usage);
            let next = tokio::select! {
                next = tokio::time::timeout(self.patience(run), rest.next()) => next,
                () = gone.cancelled() => return Err(End::ClientGone),
            };
            match next {
                Ok(Some(Ok(next))) => event = next,
                Ok(Some(Err(error))) => return Err(End::Provider(error)),
                Ok(None) => return Ok((finish.unwrap_or("stop"), usage)),
                Err(_) => {
                    return Err(End::Provider(ProviderError::ambiguous(
                        ErrorClass::Timeout,
                        "Provider stream stalled",
                    )));
                }
            }
        }
    }

    /// The policy deadline governs time to first token. After that a stalled stream is bounded
    /// by the idle timeout and a long one by the gateway-wide maximum.
    fn patience(&self, run: &Run) -> Duration {
        let s = &self.settings;
        let left = s.stream_idle_timeout_ms.min(s.max_deadline_ms - run.now_ms());
        Duration::from_secs_f64(left.max(0.0) / 1000.0)
    }

    /// Hands a chunk to the client. The channel is short, so a slow reader slows the provider
    /// down instead of filling memory, and one that stops reading counts as gone.
    async fn deliver(
        &self,
        run: &Run,
        client: &mpsc::Sender<Bytes>,
        chunk: Bytes,
    ) -> Result<(), End> {
        match tokio::time::timeout(self.patience(run), client.send(chunk)).await {
            Ok(Ok(())) => Ok(()),
            _ => Err(End::ClientGone),
        }
    }
}
