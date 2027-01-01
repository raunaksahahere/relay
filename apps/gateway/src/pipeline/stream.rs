//! Streamed answers. Once content reaches the client the provider can no longer change.

use std::time::{Duration, Instant};

use bytes::Bytes;
use futures_util::StreamExt;
use serde_json::{Value, json};
use tokio::sync::mpsc;
use tokio_util::sync::CancellationToken;

use super::{
    Run,
    attempts::{cancelled, succeed},
    messages,
    responses::{self, Output},
    shapes,
};
use crate::{
    app::App,
    error::RelayError,
    guardrails,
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
    let mut held = vec![];
    // Reasoning that came before the first word, so that a stream cut off later is charged for it.
    let mut hidden = 0;
    while let Some(event) = events.next().await {
        let mut event = event?;
        hidden += std::mem::take(&mut event.hidden);
        upstream = event.upstream.take().or(upstream);
        // An item that was begun commits as well: the provider is working on, and billing for,
        // an answer that could take minutes to show its first word.
        if !event.text.is_empty()
            || event.finish_reason.is_some()
            || event.tool.is_some()
            || event.item.is_some()
        {
            event.upstream = upstream;
            held.push(event);
            let mut first = held.remove(0);
            first.hidden = hidden;
            let rest = futures_util::stream::iter(held.into_iter().map(Ok)).chain(events);
            return Ok(Started { first, rest: Box::pin(rest) });
        }
        if event.raw.as_ref().is_some_and(|raw| raw["type"] != "ping") {
            held.push(event);
        }
    }
    Err(ProviderError::ambiguous(ErrorClass::Internal, "Provider sent an empty stream"))
}

/// Writes the stream in the shape of the endpoint that was called.
enum Writer {
    /// How text is written, once the first of it came.
    Chat(Option<shapes::TextChunk>),
    Responses(Box<Output>),
    Messages(messages::Output),
    /// The provider's own events. The last one waits until the request is settled.
    Native(Option<Bytes>),
}

impl Writer {
    fn new(endpoint: Endpoint, first: &StreamEvent) -> Self {
        match endpoint {
            Endpoint::Chat => Self::Chat(None),
            Endpoint::Responses => Self::Responses(Box::default()),
            Endpoint::Messages if first.raw.is_some() => Self::Native(None),
            Endpoint::Messages => Self::Messages(messages::Output::default()),
        }
    }

    fn hello(&mut self, run: &Run) -> Vec<Bytes> {
        match self {
            Self::Chat(_) => {
                vec![shapes::chunk(run, json!({"role": "assistant", "content": ""}), None)]
            }
            Self::Responses(output) => output.hello(run),
            Self::Messages(_) => messages::Output::hello(run),
            Self::Native(_) => vec![],
        }
    }

    fn step(&mut self, run: &Run, event: &StreamEvent) -> Vec<Bytes> {
        match self {
            Self::Chat(text) => chat_step(run, event, text),
            Self::Responses(output) => output.step(event),
            Self::Messages(output) => output.step(event),
            Self::Native(last) => {
                let Some(raw) = &event.raw else { return vec![] };
                let written = messages::event(raw);
                if raw["type"] == "message_stop" {
                    *last = Some(written);
                    return vec![];
                }
                vec![written]
            }
        }
    }

    /// Why a finished answer must not be passed off as a good one.
    fn problem(&self, run: &Run) -> Option<RelayError> {
        match self {
            Self::Chat(_) | Self::Native(_) => None,
            Self::Responses(output) => output.breaks_format(run).then(responses::broken_format),
            Self::Messages(output) => output.problem(run),
        }
    }

    fn end(self, run: &Run, error: Option<&RelayError>) -> Vec<Bytes> {
        match (self, error) {
            (Self::Responses(mut output), _) => output.end(run, run.tokens(), error).1,
            (Self::Messages(_) | Self::Native(_), Some(error)) => {
                vec![messages::error_event(run, error)]
            }
            (Self::Messages(mut output), None) => output.end(run, run.tokens()).1,
            (Self::Native(last), None) => last.into_iter().collect(),
            (Self::Chat(_), Some(error)) => {
                let error = error.clone().details(json!({"relay": shapes::meta(run)}));
                vec![shapes::sse(&error.body(Some(&run.id.to_string())))]
            }
            (Self::Chat(_), None) => shapes::closing(run, run.tokens()),
        }
    }
}

fn chat_step(run: &Run, event: &StreamEvent, text: &mut Option<shapes::TextChunk>) -> Vec<Bytes> {
    let mut out = vec![];
    if !event.text.is_empty() {
        let text = text.get_or_insert_with(|| shapes::TextChunk::of(run));
        out.push(text.with(&event.text));
    }
    if let Some(delta) = &event.tool {
        let mut call = json!({"index": delta.index, "function": {"arguments": delta.arguments}});
        if let Some(id) = &delta.id {
            call["id"] = json!(id);
            call["type"] = json!("function");
            call["function"]["name"] = json!(delta.name);
        }
        if let Some(extra) = extra_content(delta.signature.as_ref(), &delta.reasoning) {
            call["extra_content"] = extra;
        }
        out.push(shapes::chunk(run, json!({"tool_calls": [call]}), None));
    }
    out
}

/// How long a client hears nothing while an answer is held.
const QUIET: Duration = Duration::from_secs(10);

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
        let mut writer = Writer::new(run.body.endpoint, &opened.started.first);
        // With a rule that can stop or change an answer, none of it leaves before all of it has
        // been checked: what was sent cannot be taken back.
        let hold = guardrails::holds_answers(&run.config.guardrails);
        let mut held = vec![];
        run.withheld = hold;
        if hold {
            run.event(
                "guardrail",
                "Answer held until it is complete and checked",
                "ok",
                Value::Null,
            );
        }
        let _span = telemetry::child(&run.span, "response.stream", vec![]);

        // Returns with the provider connection closed, whichever way the stream ended.
        let hold = hold.then_some(&mut held);
        match self.forward(run, i, opened.started, &mut writer, client, gone, hold).await {
            Ok((finish, usage)) => {
                let calls = run.attempts[i].tool_calls();
                let text = std::mem::take(&mut run.attempts[i].text);
                succeed(run, i, text, finish, usage, calls);
                run.withheld = false;
                let checked = super::guard_answer(run, &mut held);
                if checked.is_ok() && !self.release(run, &mut writer, client, held).await {
                    run.status = "cancelled";
                    run.error_code = Some("client_disconnected");
                    run.event("cancelled", "Client disconnected", "error", Value::Null);
                    self.finish(run).await;
                    return;
                }
                if let Some(error) = checked.err().or_else(|| writer.problem(run)) {
                    run.status = "error";
                    run.error_code = Some(error.code);
                    run.error_message = Some(error.message.clone());
                    run.event("rejected", &*error.message, "error", json!({"code": error.code}));
                    self.finish(run).await;
                    self.close(run, writer, client, Some(&error)).await;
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
                self.close(run, writer, client, None).await;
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
                self.close(run, writer, client, Some(&error)).await;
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

    /// Sends what was held. False if the client is gone.
    async fn release(
        &self,
        run: &Run,
        writer: &mut Writer,
        client: &mpsc::Sender<Bytes>,
        held: Vec<StreamEvent>,
    ) -> bool {
        for event in &held {
            for chunk in writer.step(run, event) {
                if self.deliver(run, client, chunk).await.is_err() {
                    return false;
                }
            }
        }
        true
    }

    /// The last events. A client that is gone by now changes nothing: the request is settled.
    async fn close(
        &self,
        run: &Run,
        writer: Writer,
        client: &mpsc::Sender<Bytes>,
        error: Option<&RelayError>,
    ) {
        for chunk in writer.end(run, error) {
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

    #[allow(clippy::too_many_arguments)]
    async fn forward(
        &self,
        run: &mut Run,
        i: usize,
        started: Started,
        writer: &mut Writer,
        client: &mpsc::Sender<Bytes>,
        gone: &CancellationToken,
        mut hold: Option<&mut Vec<StreamEvent>>,
    ) -> Result<(&'static str, Option<Usage>), End> {
        let Started { first: mut event, mut rest } = started;
        let (mut finish, mut usage) = (None, None);
        for chunk in writer.hello(run) {
            self.deliver(run, client, chunk).await?;
        }
        let mut thinking = false;
        let mut quiet_since = Instant::now();
        loop {
            if let Some(item) = &event.item {
                thinking = *item == Item::ReasoningStarted;
            }
            if run.ttft_ms.is_none()
                && (!event.text.is_empty() || event.tool.is_some() || event.finish_reason.is_some())
            {
                Self::first_token(run, i);
            }
            if event.upstream.is_some() {
                run.attempts[i].upstream = event.upstream.take();
            }
            // Counted before it is delivered: the provider has made it either way.
            let attempt = &mut run.attempts[i];
            attempt.text.push_str(&event.text);
            attempt.hidden += event.hidden;
            if let Some(delta) = &event.tool {
                attempt.add(delta);
            }
            if event.raw.is_some() && event.usage.is_some() {
                attempt.usage = event.usage; // should the stream break off
            }
            finish = event.finish_reason.or(finish);
            usage = event.usage.or(usage);
            if let Some(held) = hold.as_deref_mut() {
                held.push(event);
                if quiet_since.elapsed() > QUIET {
                    // A comment, which clients skip, so that no proxy takes the stream for dead.
                    self.deliver(run, client, Bytes::from_static(b": checking\n\n")).await?;
                    quiet_since = Instant::now();
                }
            } else {
                for chunk in writer.step(run, &event) {
                    self.deliver(run, client, chunk).await?;
                }
            }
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
