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
    responses::{self, Output},
    shapes,
};
use crate::{
    app::App,
    error::RelayError,
    metrics::{METRICS, provider_label},
    providers::{ErrorClass, Events, Item, ProviderError, StreamEvent, Usage},
    routing::round,
    schema::{Endpoint, extra_content},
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
        // An item that was begun commits as well: the provider is working on, and billing for,
        // an answer that could take minutes to show its first word.
        if !event.text.is_empty()
            || event.finish_reason.is_some()
            || event.tool.is_some()
            || event.item.is_some()
        {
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
        let mut output = (run.body.endpoint == Endpoint::Responses).then(Output::default);
        let _span = telemetry::child(&run.span, "response.stream", vec![]);

        // Returns with the provider connection closed, whichever way the stream ended.
        match self.forward(run, i, opened.started, &mut output, client, gone).await {
            Ok((finish, usage)) => {
                let calls = run.attempts[i].tool_calls();
                let text = std::mem::take(&mut run.attempts[i].text);
                succeed(run, i, text, finish, usage, calls);
                if output.as_ref().is_some_and(|o| o.breaks_format(run)) {
                    let error = responses::broken_format();
                    run.status = "error";
                    run.error_code = Some(error.code);
                    run.error_message = Some(error.message.clone());
                    run.event("rejected", &*error.message, "error", json!({"code": error.code}));
                    self.finish(run).await;
                    self.close(run, output, client, Some(&error)).await;
                    return;
                }
                let took = round(run.attempts[i].latency_ms, 1);
                run.event(
                    "response",
                    "Stream completed",
                    "ok",
                    json!({"provider": slug, "took_ms": took}),
                );
                self.finish(run).await;
                self.close(run, output, client, None).await;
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
                let error =
                    RelayError::new(502, "stream_interrupted", message).kind("provider_error");
                if output.is_some() {
                    self.close(run, output, client, Some(&error)).await;
                    return;
                }
                let error = error.details(json!({"relay": shapes::meta(run)}));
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

    /// The last events. A client that is gone by now changes nothing: the request is settled.
    async fn close(
        &self,
        run: &Run,
        output: Option<Output>,
        client: &mpsc::Sender<Bytes>,
        error: Option<&RelayError>,
    ) {
        let last = match output {
            Some(mut output) => output.end(run, run.tokens(), error).1,
            None => shapes::closing(run, run.tokens()),
        };
        for chunk in last {
            if self.deliver(run, client, chunk).await.is_err() {
                break;
            }
        }
    }

    fn first_token(run: &mut Run, i: usize) {
        let slug = run.attempts[i].model.provider.slug.clone();
        let now = run.now_ms();
        run.attempts[i].ttft_ms = Some(now - run.attempts[i].started_ms);
        run.ttft_ms = Some(now);
        METRICS.ttft.with_label_values(&[provider_label(&slug)]).observe(now / 1000.0);
        let message = format!("First token from {slug}");
        run.event("first_token", message, "ok", json!({"provider": slug}));
    }

    async fn forward(
        &self,
        run: &mut Run,
        i: usize,
        started: Started,
        output: &mut Option<Output>,
        client: &mpsc::Sender<Bytes>,
        gone: &CancellationToken,
    ) -> Result<(&'static str, Option<Usage>), End> {
        let Started { first: mut event, mut rest } = started;
        let (mut finish, mut usage) = (None, None);
        let hello = match output {
            Some(output) => output.hello(run),
            None => {
                vec![shapes::chunk(run, json!({"role": "assistant", "content": ""}), None)]
            }
        };
        for chunk in hello {
            self.deliver(run, client, chunk).await?;
        }
        let mut thinking = false;
        loop {
            if let Some(item) = &event.item {
                thinking = *item == Item::ReasoningStarted;
            }
            if run.ttft_ms.is_none()
                && (!event.text.is_empty() || event.tool.is_some() || event.finish_reason.is_some())
            {
                Self::first_token(run, i);
            }
            if let Some(output) = output {
                for chunk in output.step(&event) {
                    self.deliver(run, client, chunk).await?;
                }
            }
            if event.upstream.is_some() {
                run.attempts[i].upstream = event.upstream.take();
            }
            if !event.text.is_empty() {
                run.attempts[i].text.push_str(&event.text);
                if output.is_none() {
                    let chunk = shapes::chunk(run, json!({"content": event.text}), None);
                    self.deliver(run, client, chunk).await?;
                }
            }
            if let Some(delta) = &event.tool {
                run.attempts[i].add(delta);
            }
            if let Some(delta) = event.tool.as_ref().filter(|_| output.is_none()) {
                let mut call =
                    json!({"index": delta.index, "function": {"arguments": delta.arguments}});
                if let Some(id) = &delta.id {
                    call["id"] = json!(id);
                    call["type"] = json!("function");
                    call["function"]["name"] = json!(delta.name);
                }
                if let Some(extra) = extra_content(delta.signature.as_ref(), &delta.reasoning) {
                    call["extra_content"] = extra;
                }
                let chunk = shapes::chunk(run, json!({"tool_calls": [call]}), None);
                self.deliver(run, client, chunk).await?;
            }
            finish = event.finish_reason.or(finish);
            usage = event.usage.or(usage);
            let next = tokio::select! {
                next = tokio::time::timeout(self.patience(run, thinking), rest.next()) => next,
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
    /// A model that thinks is silent for as long as it takes, so only the maximum applies.
    fn patience(&self, run: &Run, thinking: bool) -> Duration {
        let s = &self.settings;
        let left = s.max_deadline_ms - run.now_ms();
        let left = if thinking { left } else { left.min(s.stream_idle_timeout_ms) };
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
        match tokio::time::timeout(self.patience(run, false), client.send(chunk)).await {
            Ok(Ok(())) => Ok(()),
            _ => Err(End::ClientGone),
        }
    }
}
