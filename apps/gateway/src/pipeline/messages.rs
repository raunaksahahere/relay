//! Answers in the shape of the Messages API.
//!
//! A deployment that speaks this API answers for itself: its events go to the client as they
//! came. For any other this builder writes the same events from the normalized steps. As in
//! `responses`, the whole answer is made from what was streamed, so the two cannot disagree.

use bytes::Bytes;
use serde_json::{Value, json};

use super::Run;
use crate::{
    error::RelayError,
    messages,
    providers::{StreamEvent, Usage},
};

enum Block {
    Text(String),
    Call { index: usize, id: String, name: String, input: String },
}

impl Block {
    fn started(&self) -> Value {
        match self {
            Self::Text(_) => json!({"type": "text", "text": ""}),
            Self::Call { id, name, .. } => {
                json!({"type": "tool_use", "id": id, "name": name, "input": {}})
            }
        }
    }

    fn finished(&self) -> Value {
        match self {
            Self::Text(text) => json!({"type": "text", "text": text}),
            Self::Call { id, name, input, .. } => {
                let input = arguments(input).unwrap_or_else(|| json!({}));
                json!({"type": "tool_use", "id": id, "name": name, "input": input})
            }
        }
    }

    fn delta(&self, piece: &str) -> Value {
        match self {
            Self::Text(_) => json!({"type": "text_delta", "text": piece}),
            Self::Call { .. } => json!({"type": "input_json_delta", "partial_json": piece}),
        }
    }

    fn content(&mut self) -> &mut String {
        match self {
            Self::Text(text) => text,
            Self::Call { input, .. } => input,
        }
    }
}

fn arguments(text: &str) -> Option<Value> {
    let text = if text.trim().is_empty() { "{}" } else { text };
    serde_json::from_str(text).ok().filter(Value::is_object)
}

pub fn event(data: &Value) -> Bytes {
    let name = data["type"].as_str().unwrap_or("message");
    Bytes::from(format!("event: {name}\ndata: {data}\n\n"))
}

pub fn error_event(run: &Run, error: &RelayError) -> Bytes {
    event(&messages::error_body(error, Some(&run.id.to_string())))
}

/// This API writes one block at a time. A block that begins while another is open waits, with
/// everything that arrives for it, until the first is known to be complete: for a text when
/// anything follows, for a call only when the answer ends.
#[derive(Default)]
pub struct Output {
    blocks: Vec<Block>,
    live: usize,
}

type Events = Vec<Bytes>;

impl Output {
    fn message(run: &Run, content: Value, stop: Option<&str>, usage: Value) -> Value {
        json!({
            "id": format!("msg_{}", run.id.simple()),
            "type": "message",
            "role": "assistant",
            "model": run.model,
            "content": content,
            "stop_reason": stop,
            "stop_sequence": null,
            "usage": usage,
        })
    }

    /// The counts are not known yet. They come with the last event, as this API allows.
    pub fn hello(run: &Run) -> Events {
        let usage = json!({"input_tokens": 0, "output_tokens": 0});
        vec![event(&json!({
            "type": "message_start", "message": Self::message(run, json!([]), None, usage),
        }))]
    }

    fn open(&self, out: &mut Events) {
        let block = &self.blocks[self.live];
        out.push(event(&json!({
            "type": "content_block_start", "index": self.live, "content_block": block.started(),
        })));
        if let Block::Text(held) | Block::Call { input: held, .. } = block
            && !held.is_empty()
        {
            self.delta(out, held);
        }
    }

    fn delta(&self, out: &mut Events, piece: &str) {
        let delta = self.blocks[self.live].delta(piece);
        out.push(event(&json!({
            "type": "content_block_delta", "index": self.live, "delta": delta,
        })));
    }

    fn close(&self, out: &mut Events) {
        out.push(event(&json!({"type": "content_block_stop", "index": self.live})));
    }

    fn add(&mut self, out: &mut Events, block: Block) {
        self.blocks.push(block);
        let last = self.blocks.len() - 1;
        if last == 0 {
            self.open(out);
        } else if self.live + 1 == last && matches!(self.blocks[self.live], Block::Text(_)) {
            self.close(out);
            self.live = last;
            self.open(out);
        }
    }

    fn write(&mut self, out: &mut Events, at: usize, piece: &str) {
        if piece.is_empty() {
            return;
        }
        self.blocks[at].content().push_str(piece);
        if at == self.live {
            self.delta(out, piece);
        }
    }

    pub fn step(&mut self, step: &StreamEvent) -> Events {
        let mut out = vec![];
        if !step.text.is_empty() {
            if !matches!(self.blocks.last(), Some(Block::Text(_))) {
                self.add(&mut out, Block::Text(String::new()));
            }
            self.write(&mut out, self.blocks.len() - 1, &step.text);
        }
        if let Some(delta) = &step.tool {
            let same = |b: &Block| matches!(b, Block::Call { index, .. } if *index == delta.index);
            let at = self.blocks.iter().position(same).unwrap_or_else(|| {
                let block = Block::Call {
                    index: delta.index,
                    id: delta.id.clone().unwrap_or_default(),
                    name: delta.name.clone().unwrap_or_default(),
                    input: String::new(),
                };
                self.add(&mut out, block);
                self.blocks.len() - 1
            });
            self.write(&mut out, at, &delta.arguments);
        }
        out
    }

    /// Whether a finished answer holds a call that this API cannot express, or breaks the
    /// format that was asked for.
    pub fn problem(&self, run: &Run) -> Option<RelayError> {
        let finish = run.finish_reason.as_deref();
        let unreadable =
            |b: &Block| matches!(b, Block::Call { input, .. } if arguments(input).is_none());
        if finish == Some("tool_calls") && self.blocks.iter().any(unreadable) {
            let message = "The provider's tool call does not hold a JSON object";
            return Some(RelayError::new(502, "invalid_tool_call", message).kind("provider_error"));
        }
        let text = || {
            self.blocks.iter().rev().find_map(|b| match b {
                Block::Text(text) => Some(text.as_str()),
                Block::Call { .. } => None,
            })
        };
        (run.body.response_format.is_some()
            && finish == Some("stop")
            && text().is_none_or(|t| !super::is_json(t)))
        .then(super::responses::broken_format)
    }

    pub fn end(&mut self, run: &Run, usage: Usage) -> (Value, Events) {
        let mut out = vec![];
        if !self.blocks.is_empty() {
            self.close(&mut out);
            while self.live + 1 < self.blocks.len() {
                self.live += 1;
                self.open(&mut out);
                self.close(&mut out);
            }
        }
        let stop = match run.finish_reason.as_deref() {
            Some("length") => "max_tokens",
            Some("tool_calls") => "tool_use",
            Some("content_filter") => "refusal",
            _ => "end_turn",
        };
        let plain = usage.input_tokens - usage.cached_tokens - usage.cache_write_tokens;
        let usage = json!({
            "input_tokens": plain.max(0),
            "cache_creation_input_tokens": usage.cache_write_tokens,
            "cache_read_input_tokens": usage.cached_tokens,
            "output_tokens": usage.output_tokens,
        });
        out.push(event(&json!({
            "type": "message_delta",
            "delta": {"stop_reason": stop, "stop_sequence": null},
            "usage": usage,
        })));
        out.push(event(&json!({"type": "message_stop"})));
        let content = self.blocks.iter().map(Block::finished).collect();
        (Self::message(run, content, Some(stop), usage), out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::providers::ToolDelta;

    fn kinds(events: &[Bytes]) -> Vec<String> {
        let data = |e: &Bytes| -> Value {
            let text = std::str::from_utf8(e).unwrap();
            serde_json::from_str(text.split_once("data: ").unwrap().1).unwrap()
        };
        events
            .iter()
            .map(data)
            .map(|d| format!("{}:{}", d["type"].as_str().unwrap(), d["index"]))
            .collect()
    }

    fn call(index: usize, arguments: &str, first: bool) -> StreamEvent {
        let named = |s: String| first.then_some(s);
        StreamEvent {
            tool: Some(ToolDelta {
                index,
                arguments: arguments.into(),
                id: named(format!("id{index}")),
                name: named("f".into()),
                ..ToolDelta::default()
            }),
            ..StreamEvent::default()
        }
    }

    #[test]
    fn blocks_never_overlap_even_if_calls_do() {
        let mut output = Output::default();
        let text = StreamEvent { text: "Hi".into(), ..StreamEvent::default() };
        let mut seen = vec![];
        for step in [
            text,
            call(0, "", true),
            call(1, "", true),
            call(1, r#"{"b":1}"#, false),
            call(0, r#"{"a":1}"#, false),
        ] {
            seen.extend(kinds(&output.step(&step)));
        }
        assert_eq!(
            seen,
            [
                "content_block_start:0",
                "content_block_delta:0",
                "content_block_stop:0",
                "content_block_start:1",
                "content_block_delta:1",
            ]
        );
        assert_eq!(output.blocks[1].finished()["input"], json!({"a": 1}));
        assert_eq!(output.blocks[2].finished()["input"], json!({"b": 1}));
    }
}
