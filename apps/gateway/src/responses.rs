//! The supported, stateless part of `POST /v1/responses`.
//!
//! Anything else is refused by name. The result is the same `ChatRequest` that Chat Completions
//! produces, with tools, choices and formats in that shape; what only Responses can express is
//! marked, and routing sends it only where it can be kept.
//!
//! Contract: <https://developers.openai.com/api/reference/resources/responses/methods/create>
//! and the types of openai-python 3.76.1, read on 2026-12-28.

use serde_json::{Map, Value, json};

use crate::{
    error::RelayError,
    images::{Budget, Limits},
    schema::{
        ChatRequest, EFFORTS, Endpoint, Message, Part, Problems, STRATEGIES, Sealed, ToolCall,
        boolean, check_tools, count, image, is_name, list, model_name, name, object, one_of,
        optional, string, temperature,
    },
};

/// OpenAI's documented minimum.
pub const MIN_OUTPUT_TOKENS: i64 = 16;
const PHASES: [&str; 2] = ["commentary", "final_answer"];
const ENCRYPTED: &str = "reasoning.encrypted_content";

/// Like `Problems::unknown`, except that null means "not set", as it does at OpenAI.
fn unknown(p: &mut Problems, prefix: &str, object: &Map<String, Value>, known: &[&str]) {
    let extra = object.iter().find(|(k, v)| !v.is_null() && !known.contains(&k.as_str()));
    if let Some((name, _)) = extra {
        p.unsupported.get_or_insert_with(|| format!("{prefix}{name}"));
    }
}

fn given<'a>(object: &'a Map<String, Value>, key: &str) -> Option<&'a Value> {
    object.get(key).filter(|v| !v.is_null())
}

/// Requests for state that Relay does not keep, answered with what to do instead.
fn stateful(body: &Map<String, Value>) -> Option<RelayError> {
    let refuse = |param: &str, message: &str| {
        Some(RelayError::new(400, "unsupported_parameter", message).param(param))
    };
    if given(body, "store").is_some_and(|v| v != false) {
        return refuse(
            "store",
            "Relay does not store responses. Send store=false, or leave it out, and send earlier \
             items again in 'input' to continue a conversation.",
        );
    }
    for key in ["previous_response_id", "conversation"] {
        if given(body, key).is_some() {
            let message = format!(
                "'{key}' is not supported: Relay keeps no conversations. Send the earlier input \
                 and output items again in 'input'."
            );
            return refuse(key, &message);
        }
    }
    if given(body, "background").is_some_and(|v| v != false) {
        return refuse("background", "Relay does not run responses in the background.");
    }
    None
}

fn unsupported_kind(p: &mut Problems, at: &str, what: &str, kind: &str, supported: &str) {
    let kind: String = kind.chars().take(40).collect();
    let message = format!("{at}: {what} '{kind}' is not supported. Supported: {supported}.");
    p.other(RelayError::new(400, "unsupported_parameter", message).param(at));
}

fn kind_of(item: &Map<String, Value>) -> &str {
    item.get("type").and_then(Value::as_str).unwrap_or("")
}

/// The content of a message: text and, from users, images.
fn content(
    p: &mut Problems,
    images: &mut Budget,
    at: &str,
    value: Option<&Value>,
    role: &str,
) -> (String, Vec<Part>) {
    let items = match value {
        Some(Value::String(s)) => return (s.clone(), vec![]),
        Some(value @ Value::Array(_)) => list(p, at, value, 1000).unwrap_or_default(),
        None => {
            p.missing(at);
            return Default::default();
        }
        Some(_) => {
            p.invalid(at, "Input should be a string or a list of content parts");
            return Default::default();
        }
    };
    let (mut text, mut ordered, mut pictures) = (String::new(), vec![], false);
    for (i, part) in items.iter().enumerate() {
        let at = format!("{at}.{i}");
        let Some(part) = object(p, &at, Some(part), "ContentPart") else { continue };
        let words = match (kind_of(part), role) {
            ("input_text", "user" | "system" | "developer") => {
                unknown(p, &format!("{at}."), part, &["type", "text"]);
                string(p, &format!("{at}.text"), part.get("text"))
            }
            ("output_text", "assistant") => {
                let known = ["type", "text", "annotations", "logprobs", "parsed"];
                unknown(p, &format!("{at}."), part, &known);
                for key in ["annotations", "logprobs"] {
                    if given(part, key).is_some_and(|v| v != &json!([])) {
                        p.unsupported.get_or_insert_with(|| format!("{at}.{key}"));
                    }
                }
                string(p, &format!("{at}.text"), part.get("text"))
            }
            ("refusal", "assistant") => {
                unknown(p, &format!("{at}."), part, &["type", "refusal"]);
                string(p, &format!("{at}.refusal"), part.get("refusal"))
            }
            ("input_image", "user") => {
                unknown(p, &format!("{at}."), part, &["type", "image_url", "detail"]);
                pictures = true;
                let (url, detail) = (given(part, "image_url"), part.get("detail"));
                let (at, detail_at) = (format!("{at}.image_url"), format!("{at}.detail"));
                if let Some(found) = image(p, images, &at, url, detail, &detail_at) {
                    ordered.push(Part::Image(found));
                }
                continue;
            }
            ("input_image", _) => {
                p.invalid(&at, "images are supported only in user messages");
                continue;
            }
            (kind, "assistant") => {
                unsupported_kind(p, &at, "content", kind, "output_text and refusal");
                continue;
            }
            (kind, _) => {
                unsupported_kind(p, &at, "content", kind, "input_text and input_image");
                continue;
            }
        };
        text.push_str(&words);
        ordered.push(Part::Text(words));
    }
    if !pictures {
        ordered.clear();
    }
    (text, ordered)
}

fn call_id(p: &mut Problems, at: &str, item: &Map<String, Value>) -> String {
    let at = format!("{at}.call_id");
    let id = string(p, &at, item.get("call_id"));
    if item.get("call_id").is_some_and(Value::is_string) && !(1..=128).contains(&id.len()) {
        p.invalid(&at, "String should have 1 to 128 characters");
    }
    id
}

/// One input item. Items the client got from Relay carry IDs and statuses that mean nothing
/// without stored state; they are accepted and left out. So are `parsed` and `parsed_arguments`,
/// copies of the text and the arguments that OpenAI's clients add and send back.
fn item(p: &mut Problems, images: &mut Budget, at: &str, value: &Value) -> Option<Message> {
    let item = object(p, at, Some(value), "InputItem")?;
    let prefix = format!("{at}.");
    let blank = Message::default();
    match item.get("type").map_or("message", |t| t.as_str().unwrap_or("")) {
        "message" => {
            unknown(p, &prefix, item, &["type", "role", "content", "id", "status", "phase"]);
            let at_role = format!("{at}.role");
            let Some(role) = item.get("role") else {
                p.missing(&at_role);
                return None;
            };
            let role = one_of(p, &at_role, role, &["user", "assistant", "system", "developer"])?;
            let phase =
                given(item, "phase").and_then(|v| one_of(p, &format!("{at}.phase"), v, &PHASES));
            if phase.is_some() && role != "assistant" {
                p.invalid(&format!("{at}.phase"), "only assistant messages have a phase");
            }
            let content_at = format!("{at}.content");
            let (text, parts) = content(p, images, &content_at, given(item, "content"), role);
            Some(Message { role, text, parts, phase, ..blank })
        }
        "function_call" => {
            let known =
                ["type", "id", "status", "call_id", "name", "arguments", "parsed_arguments"];
            unknown(p, &prefix, item, &known);
            let call = ToolCall {
                id: call_id(p, at, item),
                name: name(p, &format!("{at}.name"), item.get("name")),
                arguments: string(p, &format!("{at}.arguments"), item.get("arguments")),
                signature: None,
                reasoning: vec![],
            };
            Some(Message { role: "assistant", tool_calls: vec![call], ..blank })
        }
        "function_call_output" => {
            unknown(p, &prefix, item, &["type", "id", "status", "call_id", "output"]);
            let id = call_id(p, at, item);
            let output_at = format!("{at}.output");
            if let Some(Value::Array(parts)) = item.get("output")
                && let Some(i) = parts.iter().position(|v| v["type"] != "input_text")
            {
                let kind = parts[i]["type"].as_str().unwrap_or("");
                let at = format!("{output_at}.{i}");
                unsupported_kind(p, &at, "function output", kind, "text");
                return None;
            }
            let (text, _) = content(p, images, &output_at, given(item, "output"), "user");
            Some(Message { role: "tool", text, tool_call_id: Some(id), ..blank })
        }
        "reasoning" => {
            let known = ["type", "id", "status", "summary", "content", "encrypted_content"];
            unknown(p, &prefix, item, &known);
            for key in ["summary", "content"] {
                if given(item, key).is_some_and(|v| v != &json!([])) {
                    p.unsupported.get_or_insert_with(|| format!("{at}.{key}"));
                }
            }
            let at = format!("{at}.encrypted_content");
            let sealed = given(item, "encrypted_content").and_then(Value::as_str);
            let Some(sealed) = sealed.filter(|s| Sealed::open(s).is_some()) else {
                let message = "Reasoning can be continued only with the item exactly as Relay \
                               returned it. Remove this item to start without it.";
                p.other(RelayError::new(400, "invalid_encrypted_content", message).param(at));
                return None;
            };
            Some(Message { role: "assistant", reasoning: Some(sealed.to_owned()), ..blank })
        }
        kind => {
            let supported = "message, function_call, function_call_output and reasoning";
            unsupported_kind(p, &format!("{at}.type"), "input item", kind, supported);
            None
        }
    }
}

fn input(p: &mut Problems, images: &mut Budget, value: Option<&Value>) -> Vec<Message> {
    match value {
        None => p.missing("input"),
        Some(Value::String(text)) if text.is_empty() => p.invalid("input", "must not be empty"),
        Some(Value::String(text)) => {
            return vec![Message { role: "user", text: text.clone(), ..Message::default() }];
        }
        Some(value) => {
            let items = list(p, "input", value, 1000).unwrap_or_default().iter().enumerate();
            return items.filter_map(|(i, v)| item(p, images, &format!("input.{i}"), v)).collect();
        }
    }
    vec![]
}

fn tools(p: &mut Problems, value: Option<&Value>) -> Vec<Value> {
    let mut out = vec![];
    let Some(Value::Array(items)) = value else {
        if value.is_some() {
            p.invalid("tools", "Input should be a valid list");
        }
        return out;
    };
    if items.len() > 128 {
        p.invalid("tools", "List should have at most 128 items");
        return out;
    }
    for (i, tool) in items.iter().enumerate() {
        let at = format!("tools.{i}");
        let Some(tool) = object(p, &at, Some(tool), "Tool") else { continue };
        if kind_of(tool) != "function" {
            unsupported_kind(p, &format!("{at}.type"), "tool type", kind_of(tool), "function");
            continue;
        }
        let known = ["type", "name", "description", "parameters", "strict"];
        unknown(p, &format!("{at}."), tool, &known);
        let mut function = Map::new();
        let named = name(p, &format!("{at}.name"), tool.get("name"));
        function.insert("name".into(), json!(named));
        for key in ["description", "parameters", "strict"] {
            optional(p, &at, tool, &mut function, key);
        }
        out.push(json!({"type": "function", "function": function}));
    }
    out
}

fn tool_choice(p: &mut Problems, value: Option<&Value>, has_tools: bool) -> Option<Value> {
    let value = value?;
    let found = match value {
        Value::String(s) if ["none", "auto", "required"].contains(&s.as_str()) => value.clone(),
        Value::Object(o) if kind_of(o) == "function" && o.len() == 2 => {
            let wanted = o.get("name").and_then(Value::as_str).filter(|n| is_name(n));
            let Some(wanted) = wanted else {
                p.invalid("tool_choice.name", "Input should be the name of a function");
                return None;
            };
            json!({"type": "function", "function": {"name": wanted}})
        }
        _ => {
            let kind = value.as_str().or_else(|| value["type"].as_str()).unwrap_or("");
            let supported = "none, auto, required and {'type': 'function', 'name': ...}";
            unsupported_kind(p, "tool_choice", "choice", kind, supported);
            return None;
        }
    };
    // Without tools there is nothing to choose, so these two change nothing.
    if !has_tools && (found == "auto" || found == "none") {
        return None;
    }
    Some(found)
}

fn format(p: &mut Problems, value: Option<&Value>) -> Option<Value> {
    let text = object(p, "text", Some(value?), "TextConfig")?;
    unknown(p, "text.", text, &["format"]);
    let at = "text.format";
    let format = object(p, at, Some(given(text, "format")?), "TextFormat")?;
    match kind_of(format) {
        "text" => {
            unknown(p, "text.format.", format, &["type"]);
            None
        }
        "json_object" => {
            unknown(p, "text.format.", format, &["type"]);
            Some(json!({"type": "json_object"}))
        }
        "json_schema" => {
            let known = ["type", "name", "description", "schema", "strict"];
            unknown(p, "text.format.", format, &known);
            let mut schema = Map::new();
            let named = name(p, "text.format.name", format.get("name"));
            schema.insert("name".into(), json!(named));
            optional(p, at, format, &mut schema, "description");
            if object(p, "text.format.schema", format.get("schema"), "JsonSchema").is_some() {
                schema.insert("schema".into(), format["schema"].clone());
            }
            optional(p, at, format, &mut schema, "strict");
            Some(json!({"type": "json_schema", "json_schema": schema}))
        }
        kind => {
            unsupported_kind(p, at, "format", kind, "text, json_object and json_schema");
            None
        }
    }
}

fn effort(p: &mut Problems, value: Option<&Value>) -> Option<&'static str> {
    let reasoning = object(p, "reasoning", Some(value?), "Reasoning")?;
    unknown(p, "reasoning.", reasoning, &["effort"]);
    one_of(p, "reasoning.effort", given(reasoning, "effort")?, &EFFORTS)
}

/// The conversation as Chat Completions writes it: the text and the calls of one answer in one
/// message. A client can send more than that can hold; `check_tools` refuses the rest.
pub fn merged(messages: Vec<Message>) -> Vec<Message> {
    let mut out: Vec<Message> = Vec::with_capacity(messages.len());
    for m in messages {
        if m.reasoning.is_some() {
            continue; // only sent to deployments that read items one by one
        }
        match out.last_mut() {
            Some(last) if last.role == "assistant" && !m.tool_calls.is_empty() => {
                last.tool_calls.extend(m.tool_calls);
            }
            _ => out.push(m),
        }
    }
    out
}

pub fn parse(raw: &Value, limits: &Limits) -> Result<ChatRequest, RelayError> {
    let Value::Object(body) = raw else {
        return Err(RelayError::bad_request("The request body should be a JSON object"));
    };
    if let Some(error) = stateful(body) {
        return Err(error);
    }
    let mut problems = Problems::default();
    let p = &mut problems;
    let model = model_name(p, body.get("model"));
    let mut messages = input(p, &mut Budget::new(*limits), given(body, "input"));
    let instructions = given(body, "instructions").map(|v| string(p, "instructions", Some(v)));
    let temperature = temperature(p, body.get("temperature"));
    let output_limit = count(p, "max_output_tokens", body.get("max_output_tokens"));
    if output_limit.is_some_and(|n| n < MIN_OUTPUT_TOKENS) {
        p.invalid("max_output_tokens", "Input should be greater than or equal to 16");
    }
    let stream = given(body, "stream").is_some_and(|v| boolean(p, "stream", v));
    let tools = tools(p, given(body, "tools"));
    let choice = tool_choice(p, given(body, "tool_choice"), !tools.is_empty());
    let parallel = given(body, "parallel_tool_calls").map(|v| boolean(p, "parallel_tool_calls", v));
    let parallel = parallel.filter(|_| !tools.is_empty());
    let response_format = format(p, given(body, "text"));
    let effort = effort(p, given(body, "reasoning"));
    if given(body, "truncation").is_some_and(|v| v != "disabled") {
        let supported = "disabled";
        unsupported_kind(p, "truncation", "value", "auto", supported);
    }
    if let Some(include) = given(body, "include") {
        // Accepted because it is already what happens: nothing is stored, so continuation
        // material is always returned.
        let known = include.as_array().is_some_and(|all| all.iter().all(|v| v == ENCRYPTED));
        if !known {
            unsupported_kind(p, "include", "value", "", ENCRYPTED);
        }
    }
    let mut strategy = None;
    if let Some(relay) = given(body, "relay")
        && let Some(relay) = object(p, "relay", Some(relay), "RelayOptions")
    {
        unknown(p, "relay.", relay, &["strategy"]);
        strategy =
            given(relay, "strategy").and_then(|v| one_of(p, "relay.strategy", v, &STRATEGIES));
    }
    unknown(
        p,
        "",
        body,
        &[
            "model",
            "input",
            "instructions",
            "stream",
            "max_output_tokens",
            "store",
            "background",
            "temperature",
            "tools",
            "tool_choice",
            "parallel_tool_calls",
            "text",
            "reasoning",
            "truncation",
            "include",
            // Codex always sends these two. They name the caller's own conversation and do not change
            // an answer, and Relay neither keeps nor forwards them.
            "prompt_cache_key",
            "client_metadata",
            "relay",
        ],
    );
    if problems.none() {
        let p = &mut problems;
        if !messages.iter().any(|m| m.role == "user" || m.role == "assistant") {
            p.invalid("input", "must contain at least one user message");
        }
        check_tools(p, &merged(messages.clone()), &tools, choice.as_ref(), parallel);
    }
    if let Some(error) = problems.into_error() {
        return Err(error);
    }
    if let Some(text) = &instructions {
        let first = Message { role: "system", text: text.clone(), ..Message::default() };
        messages.insert(0, first);
    }
    Ok(ChatRequest {
        prompt: None,
        native: None,
        endpoint: Endpoint::Responses,
        instructions: instructions.is_some(),
        effort,
        model,
        messages,
        temperature,
        output_limit,
        stream,
        include_usage: true,
        stop: vec![],
        strategy,
        cache: "default",
        semantic_cache: false,
        tools,
        tool_choice: choice,
        parallel_tool_calls: parallel,
        response_format,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::images::tests::{JPEG, png, url};

    fn read(change: Value) -> Result<ChatRequest, RelayError> {
        let mut body = json!({"model": "relay/auto", "input": "Hi"});
        for (k, v) in change.as_object().unwrap() {
            body[k] = v.clone();
        }
        parse(&body, &Limits::default())
    }

    #[test]
    fn text_and_instructions() {
        let r = read(json!({"instructions": "Be brief", "max_output_tokens": 64, "store": false,
            "previous_response_id": null, "background": false, "truncation": "disabled",
            "include": ["reasoning.encrypted_content"], "tool_choice": "auto", "tools": [],
            "text": {"format": {"type": "text"}}, "top_p": null}))
        .unwrap();
        assert_eq!(
            (r.endpoint, r.instructions, r.output_limit),
            (Endpoint::Responses, true, Some(64))
        );
        let roles: Vec<_> = r.messages.iter().map(|m| (m.role, m.text.as_str())).collect();
        assert_eq!(roles, [("system", "Be brief"), ("user", "Hi")]);
        assert_eq!((r.tool_choice, r.response_format), (None, None));
    }

    #[test]
    fn what_is_not_supported_is_named() {
        let cases = [
            (json!({"store": true}), "store"),
            (json!({"previous_response_id": "resp_1"}), "previous_response_id"),
            (json!({"conversation": "conv_1"}), "conversation"),
            (json!({"background": true}), "background"),
            (json!({"metadata": {"a": "b"}}), "metadata"),
            (json!({"top_p": 0.5}), "top_p"),
            (json!({"truncation": "auto"}), "truncation"),
            (json!({"include": ["message.output_text.logprobs"]}), "include"),
            (json!({"tools": [{"type": "web_search"}]}), "tools.0.type"),
            (
                json!({"tools": [{"type": "function", "name": "f", "defer_loading": true}]}),
                "tools.0.defer_loading",
            ),
            (json!({"tool_choice": {"type": "mcp", "server_label": "x"}}), "tool_choice"),
            (json!({"text": {"verbosity": "low"}}), "text.verbosity"),
            (json!({"reasoning": {"summary": "auto"}}), "reasoning.summary"),
            (json!({"input": [{"type": "item_reference", "id": "x"}]}), "input.0.type"),
            (
                json!({"input": [{"role": "user", "content": [{"type": "input_file", "file_id": "f"}]}]}),
                "input.0.content.0",
            ),
            (
                json!({"input": [{"role": "user", "content": [{"type": "input_image", "file_id": "f"}]}]}),
                "input.0.content.0.file_id",
            ),
            (json!({"relay": {"cache": "use"}}), "relay.cache"),
        ];
        for (change, param) in cases {
            let e = read(change.clone()).unwrap_err();
            assert_eq!(
                (e.code, e.param.as_deref()),
                ("unsupported_parameter", Some(param)),
                "{change}"
            );
        }
    }

    #[test]
    fn wrong_values_are_refused() {
        let user = |content: Value| json!({"input": [{"role": "user", "content": content}]});
        for change in [
            json!({"input": null}),
            json!({"input": []}),
            json!({"input": ""}),
            json!({"max_output_tokens": 15}),
            json!({"reasoning": {"effort": "extreme"}}),
            json!({"temperature": 3}),
            json!({"input": [{"role": "tool", "content": "x"}]}),
            json!({"input": [{"content": "x"}]}),
            json!({"input": [{"role": "system", "content": "x"}]}),
            json!({"input": [{"role": "user", "content": "x", "phase": "commentary"}]}),
            json!({"input": [{"type": "function_call_output", "call_id": "c", "output": "x"}]}),
            json!({"input": [{"type": "function_call", "call_id": "c", "name": "f", "arguments": "{}"}]}),
            json!({"tool_choice": "required"}),
            user(json!([{"type": "input_text"}])),
            json!({"input": [{"role": "assistant",
                "content": [{"type": "input_image", "image_url": url("image/jpeg", JPEG)}]}]}),
        ] {
            assert_eq!(read(change.clone()).unwrap_err().code, "invalid_request", "{change}");
        }
        let mixed = user(json!([{"type": "output_text", "text": "x"}]));
        assert_eq!(read(mixed).unwrap_err().code, "unsupported_parameter");
        let foreign = json!({"input": ["x", {"type": "reasoning", "id": "rs_1", "summary": [],
            "encrypted_content": "gAAAA"}]});
        let foreign = json!({"input": foreign["input"].as_array().unwrap()[1..].to_vec()});
        assert_eq!(read(foreign).unwrap_err().code, "invalid_encrypted_content");
    }

    #[test]
    fn images_keep_their_place_and_detail() {
        let r = read(json!({"input": [{"role": "user", "content": [
            {"type": "input_text", "text": "a"},
            {"type": "input_image", "image_url": url("image/png", &png(3, 2)), "detail": "high"},
            {"type": "input_text", "text": "b"},
            {"type": "input_image", "image_url": url("image/jpeg", JPEG)},
        ]}]}))
        .unwrap();
        let m = &r.messages[0];
        assert_eq!(m.text, "ab");
        let seen: Vec<_> = m
            .parts
            .iter()
            .map(|p| match p {
                Part::Text(t) => t.clone(),
                Part::Image(i) => {
                    format!("{}x{} {}", i.facts.width, i.facts.height, i.facts.detail.name())
                }
            })
            .collect();
        assert_eq!(seen, ["a", "3x2 high", "b", "8x8 auto"]);
        assert!(!format!("{r:?}").contains("base64"));
    }

    #[test]
    fn a_tool_conversation_keeps_its_items_and_merges_for_chat() {
        let sealed = Sealed::close("0123456789abcdef", "rs_1", "secret.with.dots");
        let r = read(json!({
            "tools": [{"type": "function", "name": "f", "parameters": {"type": "object"}, "strict": null}],
            "tool_choice": {"type": "function", "name": "f"},
            "input": [
                {"role": "user", "content": "go"},
                {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": sealed},
                {"type": "message", "role": "assistant", "id": "msg_1", "status": "completed",
                 "phase": "commentary",
                 "content": [{"type": "output_text", "text": "Looking", "annotations": [], "parsed": null}]},
                {"type": "function_call", "id": "fc_1", "call_id": "a", "name": "f", "arguments": "{}",
                 "parsed_arguments": {}}, // added by OpenAI's clients
                {"type": "function_call", "id": "fc_2", "call_id": "b", "name": "f", "arguments": "{}"},
                {"type": "function_call_output", "call_id": "b", "output": "2"},
                {"type": "function_call_output", "call_id": "a",
                 "output": [{"type": "input_text", "text": "1"}]},
            ]}))
        .unwrap();
        assert_eq!(r.messages.len(), 7);
        assert_eq!(r.messages[2].phase, Some("commentary"));
        assert_eq!(
            r.tools[0],
            json!({"type": "function", "function":
            {"name": "f", "parameters": {"type": "object"}}})
        );
        assert_eq!(r.tool_choice, Some(json!({"type": "function", "function": {"name": "f"}})));
        let chat = merged(r.messages);
        let shape: Vec<_> = chat.iter().map(|m| (m.role, m.tool_calls.len())).collect();
        assert_eq!(shape, [("user", 0), ("assistant", 2), ("tool", 0), ("tool", 0)]);
        let open = Sealed::open(&sealed).unwrap();
        assert_eq!((open.id, open.content), ("rs_1", "secret.with.dots"));
    }
}
