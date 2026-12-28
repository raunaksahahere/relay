//! Answers in the shape of the Responses API: one builder for the event stream and for the
//! final object, so the two cannot disagree.
//!
//! The builder reads the normalized steps every adapter produces. IDs are Relay's own, because
//! nothing is stored under the provider's.

use bytes::Bytes;
use serde_json::{Value, json};
use uuid::Uuid;

use super::Run;
use crate::{
    error::RelayError,
    providers::{Item, StreamEvent, Usage, Wire},
};

struct Text {
    refusal: bool,
    text: String,
}

impl Text {
    fn json(&self) -> Value {
        if self.refusal {
            json!({"type": "refusal", "refusal": self.text})
        } else {
            json!({"type": "output_text", "text": self.text, "annotations": [], "logprobs": []})
        }
    }
}

enum Kind {
    Message { phase: Option<&'static str>, parts: Vec<Text> },
    Reasoning { sealed: Option<String> },
    Call { index: usize, call_id: String, name: String, arguments: String },
}

struct Entry {
    id: String,
    kind: Kind,
    /// None while the item is still being written.
    status: Option<&'static str>,
}

impl Entry {
    fn json(&self) -> Value {
        let status = self.status.unwrap_or("in_progress");
        match &self.kind {
            Kind::Message { phase, parts } => {
                let content: Vec<_> = parts.iter().map(Text::json).collect();
                let mut out = json!({
                    "id": self.id, "type": "message", "role": "assistant", "status": status,
                    "content": content,
                });
                if let Some(phase) = phase {
                    out["phase"] = json!(phase);
                }
                out
            }
            Kind::Reasoning { sealed } => {
                let mut out = json!({"id": self.id, "type": "reasoning", "summary": []});
                if let Some(sealed) = sealed {
                    out["encrypted_content"] = json!(sealed);
                }
                out
            }
            Kind::Call { call_id, name, arguments, .. } => json!({
                "id": self.id, "type": "function_call", "status": status, "call_id": call_id,
                "name": name, "arguments": arguments,
            }),
        }
    }
}

#[derive(Default)]
pub struct Output {
    entries: Vec<Entry>,
    sequence: u64,
}

fn id(prefix: &str) -> String {
    format!("{prefix}_{}", Uuid::new_v4().simple())
}

type Events = Vec<Bytes>;

impl Output {
    /// Writes one named event. Every event has the next sequence number.
    fn event(&mut self, out: &mut Events, kind: &str, mut data: Value) {
        data["type"] = json!(kind);
        data["sequence_number"] = json!(self.sequence);
        self.sequence += 1;
        out.push(Bytes::from(format!("event: {kind}\ndata: {data}\n\n")));
    }

    fn open(&mut self, out: &mut Events, prefix: &str, kind: Kind) -> usize {
        self.entries.push(Entry { id: id(prefix), kind, status: None });
        let index = self.entries.len() - 1;
        let item = self.entries[index].json();
        self.event(out, "response.output_item.added", json!({"output_index": index, "item": item}));
        index
    }

    fn close_part(&mut self, out: &mut Events, index: usize) {
        let Kind::Message { parts, .. } = &self.entries[index].kind else { return };
        let Some(part) = parts.last() else { return };
        let mut at = json!({
            "item_id": self.entries[index].id, "output_index": index,
            "content_index": parts.len() - 1,
        });
        let (whole, mut done) = (part.json(), at.clone());
        let kind = if part.refusal {
            done["refusal"] = json!(part.text);
            "response.refusal.done"
        } else {
            done["text"] = json!(part.text);
            done["logprobs"] = json!([]);
            "response.output_text.done"
        };
        self.event(out, kind, done);
        at["part"] = whole;
        self.event(out, "response.content_part.done", at);
    }

    fn close(&mut self, out: &mut Events, index: usize, status: &'static str) {
        if self.entries[index].status.is_some() {
            return;
        }
        self.close_part(out, index);
        if let Kind::Call { arguments, .. } = &self.entries[index].kind {
            let done = json!({
                "item_id": self.entries[index].id, "output_index": index, "arguments": arguments,
            });
            self.event(out, "response.function_call_arguments.done", done);
        }
        self.entries[index].status = Some(status);
        let item = self.entries[index].json();
        self.event(out, "response.output_item.done", json!({"output_index": index, "item": item}));
    }

    /// Ends text and reasoning before another item starts. Calls stay open: providers may write
    /// several at once.
    fn close_text(&mut self, out: &mut Events) {
        if let Some(last) = self.entries.len().checked_sub(1)
            && !matches!(self.entries[last].kind, Kind::Call { .. })
        {
            self.close(out, last, "completed");
        }
    }

    fn text(&mut self, out: &mut Events, text: &str, refusal: bool) {
        let open = self
            .entries
            .last()
            .is_some_and(|e| e.status.is_none() && matches!(e.kind, Kind::Message { .. }));
        let index = if open {
            self.entries.len() - 1
        } else {
            self.close_text(out);
            self.open(out, "msg", Kind::Message { phase: None, parts: vec![] })
        };
        let same = matches!(&self.entries[index].kind,
            Kind::Message { parts, .. } if parts.last().is_some_and(|p| p.refusal == refusal));
        if !same {
            self.close_part(out, index);
        }
        let Entry { id, kind: Kind::Message { parts, .. }, .. } = &mut self.entries[index] else {
            return;
        };
        if !same {
            parts.push(Text { refusal, text: String::new() });
        }
        let content_index = parts.len() - 1;
        let at = json!({"item_id": id, "output_index": index, "content_index": content_index});
        let empty = parts[content_index].json();
        parts[content_index].text.push_str(text);
        if !same {
            let mut added = at.clone();
            added["part"] = empty;
            self.event(out, "response.content_part.added", added);
        }
        let mut delta = at;
        delta["delta"] = json!(text);
        if refusal {
            self.event(out, "response.refusal.delta", delta);
        } else {
            delta["logprobs"] = json!([]);
            self.event(out, "response.output_text.delta", delta);
        }
    }

    pub fn step(&mut self, step: &StreamEvent) -> Events {
        let out = &mut vec![];
        match &step.item {
            Some(Item::Message { phase }) => {
                self.close_text(out);
                self.open(out, "msg", Kind::Message { phase: *phase, parts: vec![] });
            }
            Some(Item::ReasoningStarted) => {
                self.close_text(out);
                self.open(out, "rs", Kind::Reasoning { sealed: None });
            }
            Some(Item::Reasoning { sealed: found }) => {
                if let Some(index) = self.entries.len().checked_sub(1)
                    && self.entries[index].status.is_none()
                    && let Kind::Reasoning { sealed } = &mut self.entries[index].kind
                {
                    *sealed = Some(found.clone());
                    self.close(out, index, "completed");
                }
            }
            None => {}
        }
        if !step.text.is_empty() {
            self.text(out, &step.text, step.refusal);
        }
        if let Some(delta) = &step.tool {
            let known = self
                .entries
                .iter()
                .position(|e| matches!(&e.kind, Kind::Call { index, .. } if *index == delta.index));
            let at = known.unwrap_or_else(|| {
                self.close_text(out);
                let kind = Kind::Call {
                    index: delta.index,
                    call_id: delta.id.clone().unwrap_or_default(),
                    name: delta.name.clone().unwrap_or_default(),
                    arguments: String::new(),
                };
                self.open(out, "fc", kind)
            });
            if !delta.arguments.is_empty()
                && let Kind::Call { arguments, .. } = &mut self.entries[at].kind
            {
                arguments.push_str(&delta.arguments);
                let data = json!({
                    "item_id": self.entries[at].id, "output_index": at, "delta": delta.arguments,
                });
                self.event(out, "response.function_call_arguments.delta", data);
            }
        }
        std::mem::take(out)
    }

    /// The first two events. From here on the client knows this answer by its ID, so no other
    /// provider can take over.
    pub fn hello(&mut self, run: &Run) -> Events {
        let mut out = vec![];
        let response = self.response(run, "in_progress", None, None);
        for kind in ["response.created", "response.in_progress"] {
            self.event(&mut out, kind, json!({"response": response}));
        }
        out
    }

    /// The answer's own text, without commentary: what a requested format applies to.
    fn formatted(&self) -> Option<&str> {
        let last = self.entries.iter().rev().find_map(|e| match &e.kind {
            Kind::Message { parts, .. } => parts.last(),
            _ => None,
        })?;
        (!last.refusal).then_some(last.text.as_str())
    }

    /// Whether a finished answer broke the format it was asked for. Only the JSON syntax is
    /// checked; whether it follows the schema is the provider's promise.
    pub fn breaks_format(&self, run: &Run) -> bool {
        run.body.response_format.is_some()
            && run.finish_reason.as_deref() == Some("stop")
            && self.formatted().is_none_or(|t| !super::is_json(t))
    }

    /// Ends every open item and the response itself.
    pub fn end(&mut self, run: &Run, usage: Usage, error: Option<&RelayError>) -> (Value, Events) {
        let mut out = vec![];
        let (status, item) = match (error, run.finish_reason.as_deref()) {
            (Some(_), _) => ("failed", "incomplete"),
            (None, Some("length")) => ("incomplete", "incomplete"),
            // A refusal is a complete answer; a filter that cut the text is not.
            (None, Some("content_filter")) if !self.refused() => ("incomplete", "incomplete"),
            _ => ("completed", "completed"),
        };
        for index in 0..self.entries.len() {
            self.close(&mut out, index, item);
        }
        let response = self.response(run, status, Some(usage), error);
        self.event(&mut out, &format!("response.{status}"), json!({"response": response}));
        (response, out)
    }

    fn refused(&self) -> bool {
        self.entries.iter().any(
            |e| matches!(&e.kind, Kind::Message { parts, .. } if parts.iter().any(|p| p.refusal)),
        )
    }

    fn response(
        &self,
        run: &Run,
        status: &str,
        usage: Option<Usage>,
        error: Option<&RelayError>,
    ) -> Value {
        let body = &run.body;
        let tools = body.tools.iter().map(|tool| {
            let mut out = tool["function"].clone();
            out["type"] = json!("function");
            for key in ["description", "parameters", "strict"] {
                if out.get(key).is_none() {
                    out[key] = Value::Null;
                }
            }
            out
        });
        let choice = match &body.tool_choice {
            Some(Value::Object(o)) => json!({"type": "function", "name": o["function"]["name"]}),
            Some(choice) => choice.clone(),
            None => json!("auto"),
        };
        let format = body.response_format.as_ref().map_or_else(
            || json!({"type": "text"}),
            |f| {
                let mut out = json!({"type": f["type"]});
                for (key, value) in f["json_schema"].as_object().into_iter().flatten() {
                    out[key] = value.clone();
                }
                out
            },
        );
        let reason = (status == "incomplete").then_some(match run.finish_reason.as_deref() {
            Some("content_filter") => "content_filter",
            _ => "max_output_tokens",
        });
        let effort = run.attempts.last().filter(|a| a.wire == Wire::Responses);
        let effort = effort.and_then(|a| a.model.effort(body.effort, body.temperature.is_some()));
        let completed_at = (status == "completed").then(|| chrono::Utc::now().timestamp());
        json!({
            "id": format!("resp_{}", run.id.simple()),
            "object": "response",
            "created_at": run.created_at.timestamp(),
            "completed_at": completed_at,
            "status": status,
            "background": false,
            "error": error.map(|e| json!({"code": "server_error", "message": e.message})),
            "incomplete_details": reason.map(|r| json!({"reason": r})),
            "instructions": body.instructions.then(|| &body.messages[0].text),
            "max_output_tokens": run.max_tokens,
            "metadata": {},
            "model": run.model,
            "output": self.entries.iter().map(Entry::json).collect::<Vec<_>>(),
            "parallel_tool_calls": body.parallel_tool_calls.unwrap_or(true),
            "previous_response_id": null,
            "reasoning": {"effort": effort, "summary": null},
            "store": false,
            "temperature": body.temperature,
            "text": {"format": format},
            "tool_choice": choice,
            "tools": tools.collect::<Vec<_>>(),
            "top_p": null,
            "truncation": "disabled",
            "usage": usage.map(|u| json!({
                "input_tokens": u.input_tokens,
                "input_tokens_details": {
                    "cached_tokens": u.cached_tokens,
                    "cache_write_tokens": u.cache_write_tokens,
                },
                "output_tokens": u.output_tokens,
                "output_tokens_details": {"reasoning_tokens": u.reasoning_tokens},
                "total_tokens": u.input_tokens + u.output_tokens,
            })),
        })
    }
}

pub fn broken_format() -> RelayError {
    RelayError::new(
        502,
        "invalid_structured_output",
        "The provider's answer is not the JSON that was asked for",
    )
    .kind("provider_error")
}
