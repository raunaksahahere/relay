//! The supported subset of Anthropic's Messages API.
//!
//! A request is read twice over: into the normalized form that every adapter can translate, and
//! as the original body, which goes to a deployment that speaks this API with nothing changed
//! but the model. `Native::needs` names the first thing that a translation would lose, and
//! routing then keeps the request on such deployments.
//!
//! Fields that could change the price, start work Relay cannot bound, or make the provider fetch
//! something are refused by name. The wording is Anthropic's own, because clients match on it.
//!
//! Contract: <https://platform.claude.com/docs/en/api/messages/create>, read on 2026-12-29.

use axum::http::HeaderMap;
use serde_json::{Map, Value, json};

use crate::{
    error::RelayError,
    images::{Budget, Detail, Limits},
    schema::{
        CACHE_MODES, ChatRequest, Endpoint, Message, Part, Problems, STRATEGIES, ToolCall, boolean,
        check_tools, count, is_name, list, model_name, one_of, string, temperature,
    },
};

/// The API versions this gateway has been written against.
pub const VERSIONS: [&str; 2] = ["2026-10-21", "2023-06-01"];
const EXTRA: &str = "Extra inputs are not permitted";
/// Tools that Anthropic defines and the client runs. They cost only their tokens.
const CLIENT_TOOLS: [&str; 3] = ["bash_", "text_editor_", "memory_"];

/// What a request asks of the provider's prompt cache, which decides what writing to it costs.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, PartialOrd, Ord)]
pub enum CacheUse {
    #[default]
    None,
    Short,
    /// Kept for an hour, at a higher price.
    Long,
}

/// The request as it arrived, for deployments that speak this API themselves.
#[derive(Clone, Debug, PartialEq)]
pub struct Native {
    /// Image data is taken out, so that it is held only once.
    body: Value,
    pub version: &'static str,
    pub beta: Option<String>,
    pub cache: CacheUse,
    /// top_p or top_k, which the models that refuse a temperature refuse as well.
    pub sampling: bool,
    /// Why no other API can serve this request.
    pub needs: Option<&'static str>,
}

/// Calls `f` for the source of every image, in the order they were read.
fn each_image(body: &mut Value, f: &mut dyn FnMut(&mut Value)) {
    fn blocks(content: &mut Value, f: &mut dyn FnMut(&mut Value)) {
        for block in content.as_array_mut().into_iter().flatten() {
            if block["type"] == "image" {
                f(&mut block["source"]["data"]);
            } else if block["type"] == "tool_result" && block.get("content").is_some() {
                blocks(&mut block["content"], f);
            }
        }
    }
    for message in body["messages"].as_array_mut().into_iter().flatten() {
        if message.get("content").is_some() {
            blocks(&mut message["content"], f);
        }
    }
}

impl Native {
    /// What to send: the client's body with this deployment's name for the model.
    pub fn payload<'a>(&self, model: &str, images: impl Iterator<Item = &'a str>) -> Value {
        let (mut body, mut images) = (self.body.clone(), images);
        body["model"] = json!(model);
        each_image(&mut body, &mut |data| *data = json!(images.next().unwrap_or_default()));
        body
    }

    pub fn fields_mut(&mut self) -> impl Iterator<Item = (&String, &mut Value)> {
        self.body.as_object_mut().into_iter().flatten()
    }

    /// Everything but the images, for an estimate. JSON syntax makes it err on the high side.
    pub fn text(&self) -> String {
        self.body.to_string()
    }
}

/// Reads one request, remembering the first thing only Anthropic's API can express.
struct Reader<'a> {
    p: Problems,
    images: Budget,
    needs: Option<&'static str>,
    cache: CacheUse,
    headers: &'a HeaderMap,
}

impl Reader<'_> {
    fn need(&mut self, reason: &'static str) {
        self.needs.get_or_insert(reason);
    }

    fn refuse(&mut self, at: &str, message: &str) {
        self.p.invalid(at, message);
    }

    fn known(&mut self, prefix: &str, object: &Map<String, Value>, known: &[&str]) {
        if let Some(name) = object.keys().find(|k| !known.contains(&k.as_str())) {
            self.p.invalid(&format!("{prefix}{name}"), EXTRA);
        }
    }

    fn cache_control(&mut self, at: &str, block: &Map<String, Value>) {
        let Some(value) = block.get("cache_control").filter(|v| !v.is_null()) else { return };
        let at = format!("{at}cache_control");
        let Value::Object(control) = value else {
            return self.refuse(&at, "Input should be a valid dictionary");
        };
        self.known(&format!("{at}."), control, &["type", "ttl"]);
        if value["type"] != "ephemeral" {
            self.refuse(&format!("{at}.type"), "Input should be 'ephemeral'");
        }
        let asked = match value.get("ttl").and_then(Value::as_str) {
            Some("1h") => CacheUse::Long,
            Some("5m") => CacheUse::Short,
            None if value.get("ttl").is_none_or(Value::is_null) => CacheUse::Short,
            _ => return self.refuse(&format!("{at}.ttl"), "Input should be '5m' or '1h'"),
        };
        self.cache = self.cache.max(asked);
    }

    /// The text of a text block.
    fn text(&mut self, at: &str, block: &Map<String, Value>) -> String {
        self.known(&format!("{at}."), block, &["type", "text", "cache_control", "citations"]);
        self.cache_control(&format!("{at}."), block);
        if block.get("citations").is_some_and(|v| v.as_array().is_some_and(|a| !a.is_empty())) {
            self.need("Citations need Anthropic's API");
        }
        string(&mut self.p, &format!("{at}.text"), block.get("text"))
    }

    fn image(&mut self, at: &str, block: &Map<String, Value>) -> Option<Part> {
        self.known(&format!("{at}."), block, &["type", "source", "cache_control"]);
        self.cache_control(&format!("{at}."), block);
        let at = format!("{at}.source");
        let Some(Value::Object(source)) = block.get("source") else {
            self.refuse(&at, "Input should be a valid dictionary");
            return None;
        };
        if source.get("type").is_none_or(|t| t != "base64") {
            let supported = json!({"supported": ["image/jpeg", "image/png"]});
            let message = format!(
                "{at}: only inline images are supported: send a source of type 'base64'. Relay \
                 never downloads an address and does not keep files"
            );
            let error = RelayError::new(400, "invalid_image", message).param(&at);
            self.p.other(error.details(supported));
            return None;
        }
        self.known(&format!("{at}."), source, &["type", "media_type", "data"]);
        let kind = string(&mut self.p, &format!("{at}.media_type"), source.get("media_type"));
        let Some(Value::String(data)) = source.get("data") else {
            self.refuse(&format!("{at}.data"), "Input should be a valid string");
            return None;
        };
        let url = format!("data:{kind};base64,{data}");
        self.images.take(&at, &url, Detail::Auto).map_err(|e| self.p.other(e)).ok().map(Part::Image)
    }

    /// A string, or blocks of text.
    fn system(&mut self, at: &str, value: &Value) -> String {
        match value {
            Value::String(text) => text.clone(),
            Value::Array(blocks) => {
                let mut texts = vec![];
                for (i, block) in blocks.iter().enumerate() {
                    let at = format!("{at}.{i}");
                    match block.as_object().filter(|_| block["type"] == "text") {
                        Some(block) => texts.push(self.text(&at, block)),
                        None => self.refuse(&at, "Input should be a text block"),
                    }
                }
                texts.join("\n")
            }
            _ => {
                self.refuse(at, "Input should be a valid string or list");
                String::new()
            }
        }
    }

    fn tool_result(&mut self, at: &str, block: &Map<String, Value>) -> Message {
        self.known(
            &format!("{at}."),
            block,
            &["type", "tool_use_id", "content", "is_error", "cache_control"],
        );
        self.cache_control(&format!("{at}."), block);
        let id = string(&mut self.p, &format!("{at}.tool_use_id"), block.get("tool_use_id"));
        let failed = block
            .get("is_error")
            .filter(|v| !v.is_null())
            .is_some_and(|flag| boolean(&mut self.p, &format!("{at}.is_error"), flag));
        let (mut texts, mut parts) = (vec![], vec![]);
        match block.get("content") {
            None | Some(Value::Null) => {}
            Some(Value::String(text)) => texts.push(text.clone()),
            Some(Value::Array(found)) => {
                for (i, item) in found.iter().enumerate() {
                    let at = format!("{at}.content.{i}");
                    let Value::Object(item) = item else {
                        self.refuse(&at, "Input should be a valid dictionary");
                        continue;
                    };
                    match item.get("type").and_then(Value::as_str).unwrap_or("") {
                        "text" => texts.push(self.text(&at, item)),
                        "image" => {
                            self.need("Images in tool results need Anthropic's API");
                            parts.extend(self.image(&at, item));
                        }
                        "tool_reference" => {
                            self.known(
                                &format!("{at}."),
                                item,
                                &["type", "tool_name", "cache_control"],
                            );
                            self.cache_control(&format!("{at}."), item);
                            self.need("Tool references need Anthropic's API");
                        }
                        kind => self.unsupported_block(&at, kind),
                    }
                }
            }
            Some(_) => {
                self.refuse(&format!("{at}.content"), "Input should be a valid string or list");
            }
        }
        Message {
            role: "tool",
            // Chat Completions has no flag for a tool that failed, so the text says it. A request
            // to Anthropic's API goes as it was written, with its flag.
            text: match (failed, texts.join("\n")) {
                (true, text) => format!("Error: {text}"),
                (false, text) => text,
            },
            parts,
            tool_call_id: Some(id),
            ..Message::default()
        }
    }

    fn unsupported_block(&mut self, at: &str, kind: &str) {
        let message = format!(
            "{at}: Input tag '{kind}' found using 'type' is not supported by Relay. Supported: \
             text, image, tool_use, tool_result, tool_reference, thinking, redacted_thinking"
        );
        self.p.other(RelayError::new(400, "unsupported_parameter", message).param(at));
    }

    fn user(&mut self, at: &str, content: &[Value], out: &mut Vec<Message>) {
        let (mut parts, mut pictures) = (vec![], false);
        for (i, block) in content.iter().enumerate() {
            let at = format!("{at}.{i}");
            let Value::Object(block) = block else {
                self.refuse(&at, "Input should be a valid dictionary");
                continue;
            };
            match block.get("type").and_then(Value::as_str).unwrap_or("") {
                "text" => parts.push(Part::Text(self.text(&at, block))),
                "image" => {
                    pictures = true;
                    parts.extend(self.image(&at, block));
                }
                "tool_result" => {
                    if !parts.is_empty() {
                        self.refuse(&at, "tool_result blocks must come first in a message");
                    }
                    out.push(self.tool_result(&at, block));
                }
                kind => self.unsupported_block(&at, kind),
            }
        }
        if parts.is_empty() {
            return;
        }
        let texts = parts.iter().filter_map(|p| match p {
            Part::Text(text) => Some(text.as_str()),
            Part::Image(_) => None,
        });
        let text = texts.collect::<Vec<_>>().join("\n");
        if !pictures {
            parts.clear();
        }
        out.push(Message { role: "user", text, parts, ..Message::default() });
    }

    fn assistant(&mut self, at: &str, content: &[Value]) -> Message {
        let (mut texts, mut tool_calls) = (vec![], vec![]);
        for (i, block) in content.iter().enumerate() {
            let at = format!("{at}.{i}");
            let Value::Object(block) = block else {
                self.refuse(&at, "Input should be a valid dictionary");
                continue;
            };
            let prefix = format!("{at}.");
            match block.get("type").and_then(Value::as_str).unwrap_or("") {
                "text" => {
                    if !tool_calls.is_empty() {
                        self.need("Text after a tool call needs Anthropic's API");
                    }
                    texts.push(self.text(&at, block));
                }
                "tool_use" => {
                    self.known(
                        &prefix,
                        block,
                        &["type", "id", "name", "input", "cache_control", "caller"],
                    );
                    self.cache_control(&prefix, block);
                    if block.get("caller").is_some_and(|c| !c.is_null() && c["type"] != "direct") {
                        self.refuse(&format!("{prefix}caller"), EXTRA);
                    }
                    let input = block.get("input").filter(|v| v.is_object());
                    if input.is_none() {
                        self.refuse(
                            &format!("{prefix}input"),
                            "Input should be a valid dictionary",
                        );
                    }
                    let name = string(&mut self.p, &format!("{prefix}name"), block.get("name"));
                    if !is_name(&name) {
                        self.need("A tool name this long needs Anthropic's API");
                    }
                    tool_calls.push(ToolCall {
                        id: string(&mut self.p, &format!("{prefix}id"), block.get("id")),
                        name,
                        arguments: input.map(Value::to_string).unwrap_or_default(),
                        signature: None,
                        reasoning: vec![],
                    });
                }
                "thinking" => {
                    self.known(&prefix, block, &["type", "thinking", "signature"]);
                    self.need("Thinking blocks need Anthropic's API");
                }
                "redacted_thinking" => {
                    self.known(&prefix, block, &["type", "data"]);
                    self.need("Thinking blocks need Anthropic's API");
                }
                kind => self.unsupported_block(&at, kind),
            }
        }
        Message { role: "assistant", text: texts.join("\n"), tool_calls, ..Message::default() }
    }

    fn messages(&mut self, value: Option<&Value>, out: &mut Vec<Message>) {
        let Some(value) = value else { return self.p.missing("messages") };
        // Coding agents send long conversations.
        let Some(items) = list(&mut self.p, "messages", value, 10_000) else { return };
        for (i, item) in items.iter().enumerate() {
            let at = format!("messages.{i}");
            let Value::Object(item) = item else {
                self.refuse(&at, "Input should be a valid dictionary");
                continue;
            };
            let role = item.get("role").and_then(Value::as_str).unwrap_or("");
            // Effort can be set per turn, on system messages only.
            let turn = role == "system";
            let known: &[&str] =
                if turn { &["role", "content", "output_config"] } else { &["role", "content"] };
            self.known(&format!("{at}."), item, known);
            let at = format!("{at}.content");
            let content = item.get("content");
            match (role, content) {
                ("system", _) => {
                    // Claude Code looks for these words, and then sends the text another way.
                    self.need(
                        "Unexpected role \"system\": system messages within the conversation need \
                         Anthropic's API",
                    );
                    let text = content.map(|c| self.system(&at, c)).unwrap_or_default();
                    out.push(Message { role: "system", text, ..Message::default() });
                }
                ("user" | "assistant", None) => self.p.missing(&at),
                ("user", Some(Value::String(text))) => {
                    out.push(Message { role: "user", text: text.clone(), ..Message::default() });
                }
                ("assistant", Some(Value::String(text))) => {
                    let text = text.clone();
                    out.push(Message { role: "assistant", text, ..Message::default() });
                }
                ("user", Some(Value::Array(blocks))) => self.user(&at, blocks, out),
                ("assistant", Some(Value::Array(blocks))) => {
                    let message = self.assistant(&at, blocks);
                    out.push(message);
                }
                ("user" | "assistant", Some(_)) => {
                    self.refuse(&at, "Input should be a valid string or list");
                }
                _ => {
                    let at = format!("messages.{i}.role");
                    self.refuse(&at, "Input should be 'user', 'assistant' or 'system'");
                }
            }
        }
        if out.last().is_some_and(|m| m.role == "assistant") {
            self.need("Continuing an answer that was begun needs Anthropic's API");
        }
    }

    fn tools(&mut self, value: Option<&Value>) -> Vec<Value> {
        let items = match value.filter(|v| !v.is_null()) {
            None => return vec![],
            Some(Value::Array(items)) if items.is_empty() => return vec![],
            Some(value) => list(&mut self.p, "tools", value, 1000).unwrap_or_default(),
        };
        let mut out = vec![];
        for (i, item) in items.iter().enumerate() {
            let at = format!("tools.{i}.");
            let Value::Object(tool) = item else {
                self.refuse(&format!("tools.{i}"), "Input should be a valid dictionary");
                continue;
            };
            self.cache_control(&at, tool);
            let kind = tool.get("type").and_then(Value::as_str).unwrap_or("custom");
            let name = string(&mut self.p, &format!("{at}name"), tool.get("name"));
            if kind != "custom" {
                if CLIENT_TOOLS.iter().any(|known| kind.starts_with(known)) {
                    self.need("Tools that Anthropic defines need its API");
                    out.push(json!({"type": "function", "function": {"name": name}}));
                    continue;
                }
                let message = format!(
                    "tools.{i}: Input tag '{kind}' found using 'type' is not supported by Relay: \
                     tools that run at the provider can add charges Relay cannot bound"
                );
                let error = RelayError::new(400, "unsupported_parameter", message);
                self.p.other(error.param(format!("tools.{i}.type")));
                continue;
            }
            self.known(
                &at,
                tool,
                &[
                    "type",
                    "name",
                    "description",
                    "input_schema",
                    "cache_control",
                    "strict",
                    "eager_input_streaming",
                    "input_examples",
                    "defer_loading",
                    "allowed_callers",
                ],
            );
            if tool.get("allowed_callers").is_some_and(|v| *v != json!(["direct"])) {
                self.refuse(&format!("{at}allowed_callers"), "Input should be ['direct']");
            }
            if tool.get("defer_loading").is_some_and(|v| *v == true) {
                self.need("Deferred tools need Anthropic's API");
            }
            if tool.contains_key("input_examples") {
                self.need("Tool input examples need Anthropic's API");
            }
            if !is_name(&name) {
                self.need("A tool name this long needs Anthropic's API");
            }
            let mut function = Map::from_iter([("name".to_owned(), json!(name))]);
            match tool.get("input_schema") {
                Some(schema @ Value::Object(_)) => {
                    function.insert("parameters".into(), schema.clone());
                }
                _ => {
                    self.refuse(&format!("{at}input_schema"), "Input should be a valid dictionary")
                }
            }
            if let Some(text) = tool.get("description").filter(|v| !v.is_null()) {
                let text = string(&mut self.p, &format!("{at}description"), Some(text));
                function.insert("description".into(), json!(text));
            }
            if let Some(strict) = tool.get("strict").filter(|v| !v.is_null()) {
                let strict = boolean(&mut self.p, &format!("{at}strict"), strict);
                function.insert("strict".into(), json!(strict));
            }
            out.push(json!({"type": "function", "function": function}));
        }
        out
    }

    fn tool_choice(&mut self, value: Option<&Value>) -> (Option<Value>, Option<bool>) {
        const AT: &str = "tool_choice";
        let Some(value) = value.filter(|v| !v.is_null()) else { return (None, None) };
        let Value::Object(choice) = value else {
            self.refuse(AT, "Input should be a valid dictionary");
            return (None, None);
        };
        self.known(&format!("{AT}."), choice, &["type", "name", "disable_parallel_tool_use"]);
        let single = choice
            .get("disable_parallel_tool_use")
            .filter(|v| !v.is_null())
            .is_some_and(|v| boolean(&mut self.p, "tool_choice.disable_parallel_tool_use", v));
        let found = match choice.get("type").and_then(Value::as_str) {
            Some("auto") => json!("auto"),
            Some("any") => json!("required"),
            Some("none") => json!("none"),
            Some("tool") => {
                let name = string(&mut self.p, "tool_choice.name", choice.get("name"));
                json!({"type": "function", "function": {"name": name}})
            }
            _ => {
                self.refuse("tool_choice.type", "Input should be 'auto', 'any', 'tool' or 'none'");
                return (None, None);
            }
        };
        (Some(found), single.then_some(false))
    }

    fn output_config(&mut self, value: Option<&Value>) -> Option<Value> {
        let value = value.filter(|v| !v.is_null())?;
        let Value::Object(config) = value else {
            self.refuse("output_config", "Input should be a valid dictionary");
            return None;
        };
        self.known("output_config.", config, &["effort", "format", "task_budget"]);
        if config.get("effort").is_some_and(|v| !v.is_null()) {
            self.need("output_config.effort needs Anthropic's API");
        }
        if config.get("task_budget").is_some_and(|v| !v.is_null()) {
            self.need("output_config.task_budget needs Anthropic's API");
        }
        let format = config.get("format").filter(|v| !v.is_null())?;
        if format["type"] != "json_schema" || !format["schema"].is_object() {
            self.refuse(
                "output_config.format",
                "Input should be {'type': 'json_schema', 'schema': {...}}",
            );
            return None;
        }
        // Anthropic always enforces the schema, so another provider has to promise the same.
        Some(json!({"type": "json_schema", "json_schema": {
            "name": "output", "schema": format["schema"], "strict": true,
        }}))
    }

    /// Fields that only Anthropic understands and that cannot raise the price.
    fn others(&mut self, body: &Map<String, Value>) {
        let set = |key: &str| body.get(key).filter(|v| !v.is_null());
        match set("thinking").map(|t| t["type"].as_str().unwrap_or("")) {
            None | Some("disabled") => {}
            Some("enabled" | "adaptive" | "between_tools") => {
                self.need("Thinking needs Anthropic's API");
            }
            Some(_) => self.refuse(
                "thinking.type",
                "Input should be 'enabled', 'adaptive', 'between_tools' or 'disabled'",
            ),
        }
        if let Some(edits) = set("context_management") {
            // Compaction runs the model again, and those tokens are reported elsewhere.
            let clears = |e: &Value| e["type"].as_str().is_some_and(|t| t.starts_with("clear_"));
            let bounded = edits.as_object().is_some_and(|o| o.keys().all(|k| k == "edits"))
                && edits["edits"].as_array().is_some_and(|all| all.iter().all(clears));
            if bounded {
                self.need("context_management needs Anthropic's API");
            } else {
                self.refuse("context_management", EXTRA);
            }
        }
        if set("diagnostics").is_some() {
            self.need("diagnostics needs Anthropic's API");
        }
        match set("service_tier").map(|v| v.as_str().unwrap_or("")) {
            None | Some("auto") => {}
            Some("standard_only") => self.need("service_tier needs Anthropic's API"),
            Some(_) => self.refuse("service_tier", "Input should be 'auto' or 'standard_only'"),
        }
        // Both change the price.
        if set("speed").is_some_and(|v| v != "standard") {
            self.refuse("speed", EXTRA);
        }
        if set("inference_geo").is_some() {
            self.refuse("inference_geo", EXTRA);
        }
        if let Some(metadata) = set("metadata") {
            match metadata.as_object() {
                Some(found) => self.known("metadata.", found, &["user_id"]),
                None => self.refuse("metadata", "Input should be a valid dictionary"),
            }
        }
    }

    fn version(&mut self) -> &'static str {
        let given = self.headers.get("anthropic-version").and_then(|v| v.to_str().ok());
        let found = VERSIONS.into_iter().find(|v| given == Some(v));
        if found.is_none() {
            let message = match given {
                None => "anthropic-version: header is required".to_owned(),
                Some(_) => format!("anthropic-version: Relay supports {}", VERSIONS.join(" and ")),
            };
            self.p.other(RelayError::bad_request(message).param("anthropic-version"));
        }
        found.unwrap_or(VERSIONS[0])
    }
}

fn sampling(r: &mut Reader, body: &Map<String, Value>, version: &str) -> (Option<f64>, bool) {
    if version == VERSIONS[0] {
        for key in ["temperature", "top_p", "top_k"] {
            if body.contains_key(key) {
                r.refuse(key, EXTRA); // removed in this version, even at the default
            }
        }
    }
    let other = ["top_p", "top_k"].iter().any(|k| body.get(*k).is_some_and(|v| !v.is_null()));
    if other {
        r.need("top_p and top_k need Anthropic's API");
    }
    let temperature = temperature(&mut r.p, body.get("temperature"));
    if temperature.is_some_and(|t| t > 1.0) {
        r.refuse("temperature", "Input should be less than or equal to 1");
    }
    (temperature, other)
}

fn stops(r: &mut Reader, value: Option<&Value>) -> Vec<String> {
    let texts = match value {
        None | Some(Value::Null) => return vec![],
        Some(Value::Array(items)) => {
            items.iter().map(|v| v.as_str().map(str::to_owned)).collect::<Option<Vec<_>>>()
        }
        Some(_) => None,
    };
    let Some(texts) = texts else {
        r.refuse("stop_sequences", "Input should be a valid list of strings");
        return vec![];
    };
    if !texts.is_empty() {
        r.need("Only Anthropic's API reports which stop sequence ended an answer");
    }
    texts
}

fn relay_options(r: &mut Reader, value: Option<&Value>) -> (Option<&'static str>, &'static str) {
    let (mut strategy, mut cache) = (None, "default");
    match value {
        None => {}
        Some(Value::Object(o)) => {
            if let Some(v) = o.get("strategy").filter(|v| !v.is_null()) {
                strategy = one_of(&mut r.p, "relay.strategy", v, &STRATEGIES);
            }
            if let Some(v) = o.get("cache") {
                cache = one_of(&mut r.p, "relay.cache", v, &CACHE_MODES).unwrap_or(cache);
            }
            r.known("relay.", o, &["strategy", "cache"]);
        }
        Some(_) => r.refuse("relay", "Input should be a valid dictionary"),
    }
    (strategy, cache)
}

const FIELDS: [&str; 22] = [
    "model",
    "messages",
    "max_tokens",
    "system",
    "stop_sequences",
    "stream",
    "tools",
    "tool_choice",
    "temperature",
    "top_p",
    "top_k",
    "thinking",
    "output_config",
    "metadata",
    "cache_control",
    "service_tier",
    "context_management",
    "diagnostics",
    "speed",
    "inference_geo",
    "relay",
    "betas", // refused below: it belongs in a header
];

/// Reads a request for an answer, or one for a token count, which needs no `max_tokens`.
fn read(
    raw: &Value,
    limits: &Limits,
    headers: &HeaderMap,
    counting: bool,
) -> Result<ChatRequest, RelayError> {
    let Value::Object(body) = raw else {
        return Err(RelayError::bad_request("Input should be a valid dictionary"));
    };
    let mut reader = Reader {
        p: Problems::default(),
        images: Budget::new(*limits),
        needs: None,
        cache: CacheUse::None,
        headers,
    };
    let r = &mut reader;
    r.known("", body, &FIELDS);
    if body.contains_key("betas") {
        r.refuse("betas", EXTRA);
    }
    let version = r.version();
    let model = model_name(&mut r.p, body.get("model"));
    if !counting && body.get("max_tokens").is_none_or(Value::is_null) {
        r.p.missing("max_tokens");
    }
    let output_limit = count(&mut r.p, "max_tokens", body.get("max_tokens"));
    let mut messages = vec![];
    if let Some(system) = body.get("system").filter(|v| !v.is_null()) {
        let text = r.system("system", system);
        if !text.is_empty() {
            messages.push(Message { role: "system", text, ..Message::default() });
        }
    }
    r.messages(body.get("messages"), &mut messages);
    r.cache_control("", body);
    let tools = r.tools(body.get("tools"));
    let (tool_choice, parallel) = r.tool_choice(body.get("tool_choice"));
    let response_format = r.output_config(body.get("output_config"));
    let stop = stops(r, body.get("stop_sequences"));
    let (temperature, other_sampling) = sampling(r, body, version);
    r.others(body);
    let stream =
        body.get("stream").filter(|v| !v.is_null()).is_some_and(|v| boolean(&mut r.p, "stream", v));
    let (strategy, cache) = relay_options(r, body.get("relay"));
    if r.p.none() {
        check_tools(&mut r.p, &messages, &tools, tool_choice.as_ref(), parallel);
    }
    let Reader { p, needs, cache: cached, .. } = reader;
    if let Some(error) = p.into_error() {
        return Err(error);
    }
    let mut original = Value::Object(body.iter().filter(|(k, _)| *k != "relay").fold(
        Map::with_capacity(body.len()),
        |mut out, (k, v)| {
            out.insert(k.clone(), if k == "messages" { without_images(v) } else { v.clone() });
            out
        },
    ));
    if !counting {
        original["stream"] = json!(stream);
    }
    let beta: Vec<_> =
        headers.get_all("anthropic-beta").iter().filter_map(|v| v.to_str().ok()).collect();
    Ok(ChatRequest {
        endpoint: Endpoint::Messages,
        model,
        messages,
        temperature,
        output_limit,
        stream,
        stop,
        strategy,
        cache,
        semantic_cache: false,
        tools,
        tool_choice,
        parallel_tool_calls: parallel,
        response_format,
        native: Some(std::sync::Arc::new(Native {
            body: original,
            version,
            beta: (!beta.is_empty()).then(|| beta.join(",")),
            cache: cached,
            sampling: other_sampling,
            needs,
        })),
        ..ChatRequest::default()
    })
}

/// A copy of the messages in which image data is empty. The data itself is never copied.
fn without_images(value: &Value) -> Value {
    match value {
        Value::Array(items) => items.iter().map(without_images).collect(),
        Value::Object(o) if o.get("type").is_some_and(|t| t == "image") => {
            let mut out = o.clone_without("source");
            let source = o.get("source").and_then(Value::as_object);
            let mut kept = source.map(|s| s.clone_without("data")).unwrap_or_default();
            kept.insert("data".into(), json!(""));
            out.insert("source".into(), Value::Object(kept));
            Value::Object(out)
        }
        Value::Object(o) => o
            .iter()
            .map(|(k, v)| {
                let nested = k == "content" && v.is_array();
                (k.clone(), if nested { without_images(v) } else { v.clone() })
            })
            .collect::<Map<_, _>>()
            .into(),
        other => other.clone(),
    }
}

trait CloneWithout {
    fn clone_without(&self, key: &str) -> Self;
}

impl CloneWithout for Map<String, Value> {
    fn clone_without(&self, key: &str) -> Self {
        self.iter().filter(|(k, _)| *k != key).map(|(k, v)| (k.clone(), v.clone())).collect()
    }
}

pub fn parse(raw: &Value, limits: &Limits, headers: &HeaderMap) -> Result<ChatRequest, RelayError> {
    read(raw, limits, headers, false)
}

pub fn parse_count(
    raw: &Value,
    limits: &Limits,
    headers: &HeaderMap,
) -> Result<ChatRequest, RelayError> {
    read(raw, limits, headers, true)
}

/// Anthropic's name for a kind of failure.
fn kind(error: &RelayError) -> &'static str {
    match error.status {
        401 => "authentication_error",
        402 => "billing_error",
        403 => "permission_error",
        404 => "not_found_error",
        408 | 504 => "timeout_error",
        413 => "request_too_large",
        429 => "rate_limit_error",
        503 => "overloaded_error",
        500.. => "api_error",
        _ => "invalid_request_error",
    }
}

/// An error as this API's clients expect it. What Relay adds stands beside it.
pub fn error_body(error: &RelayError, request_id: Option<&str>) -> Value {
    json!({
        "type": "error",
        "error": {"type": kind(error), "message": error.message},
        "request_id": request_id,
        "relay": {"code": error.code, "param": error.param, "details": error.details},
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    const DOT: &str = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==";

    fn ask(extra: Value) -> Result<ChatRequest, RelayError> {
        ask_as("2023-06-01", extra)
    }

    fn ask_as(version: &str, extra: Value) -> Result<ChatRequest, RelayError> {
        let mut body = json!({"model": "m", "max_tokens": 50,
                              "messages": [{"role": "user", "content": "Hi"}]});
        for (key, value) in extra.as_object().unwrap() {
            body[key] = value.clone();
        }
        let mut headers = HeaderMap::new();
        headers.insert("anthropic-version", version.parse().unwrap());
        parse(&body, &Limits::default(), &headers)
    }

    fn needs(extra: Value) -> Option<&'static str> {
        ask(extra).unwrap().native.unwrap().needs
    }

    #[test]
    fn a_failed_tool_is_said_in_words_to_other_providers() {
        let read = ask(json!({"tools": [{"name": "t", "input_schema": {}}], "messages": [
            {"role": "user", "content": "x"},
            {"role": "assistant",
             "content": [{"type": "tool_use", "id": "a", "name": "t", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a",
                                          "is_error": true, "content": "no such file"}]},
        ]}))
        .unwrap();
        assert_eq!(read.messages.last().unwrap().text, "Error: no such file");
        assert!(read.native.unwrap().needs.is_none());
    }

    fn image() -> Value {
        json!({"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": DOT}})
    }

    #[test]
    fn a_conversation_is_normalized() {
        let body = ask(json!({
            "system": [{"type": "text", "text": "Be brief", "cache_control": {"type": "ephemeral"}}],
            "tools": [{"name": "look", "input_schema": {"type": "object"}, "description": "d"}],
            "tool_choice": {"type": "any", "disable_parallel_tool_use": true},
            "messages": [
                {"role": "user", "content": [{"type": "text", "text": "See"}, image()]},
                {"role": "assistant", "content": [
                    {"type": "text", "text": "Looking"},
                    {"type": "tool_use", "id": "toolu_1", "name": "look", "input": {"b": 1, "a": 2}}]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_1", "content": "found"},
                    {"type": "text", "text": "Go on"}]},
            ],
        }))
        .unwrap();
        let roles: Vec<_> = body.messages.iter().map(|m| m.role).collect();
        assert_eq!(roles, ["system", "user", "assistant", "tool", "user"]);
        assert_eq!(body.messages[1].parts.len(), 2);
        assert_eq!(body.messages[2].tool_calls[0].arguments, r#"{"b":1,"a":2}"#);
        assert_eq!(body.tool_choice, Some(json!("required")));
        assert_eq!(body.parallel_tool_calls, Some(false));
        let native = body.native.as_ref().unwrap();
        assert_eq!((native.needs, native.cache), (None, CacheUse::Short));
        // Held once, and put back in its place when it is sent.
        assert!(!native.text().contains(DOT));
        let sent = native.payload("claude", body.images().map(|i| &*i.data));
        assert_eq!(sent["messages"][0]["content"][1], image());
        assert_eq!(sent["model"], "claude");
    }

    #[test]
    fn what_a_translation_would_lose_stays_native() {
        assert_eq!(needs(json!({})), None);
        assert_eq!(needs(json!({"thinking": {"type": "disabled"}})), None);
        let one = |content: Value| {
            json!({"tools": [{"name": "t", "input_schema": {}}], "messages": [
                {"role": "user", "content": "x"},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "a", "name": "t", "input": {}}]},
                {"role": "user", "content": [content]},
            ]})
        };
        for extra in [
            json!({"thinking": {"type": "adaptive"}}),
            json!({"stop_sequences": ["END"]}),
            json!({"top_k": 5}),
            json!({"output_config": {"effort": "high"}}),
            json!({"context_management": {"edits": [{"type": "clear_tool_uses_20250919"}]}}),
            json!({"messages": [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}]}),
            json!({"messages": [{"role": "system", "content": "a"}, {"role": "user", "content": "b"}]}),
            json!({"tools": [{"type": "bash_20250124", "name": "bash"}]}),
            one(json!({"type": "tool_result", "tool_use_id": "a", "content": [image()]})),
        ] {
            assert!(needs(extra.clone()).is_some(), "{extra}");
        }
    }

    #[test]
    fn what_could_cost_more_or_fetch_is_refused() {
        for (extra, words) in [
            (json!({"speed": "fast"}), "speed: Extra inputs are not permitted"),
            (json!({"inference_geo": "us"}), "inference_geo: Extra"),
            (json!({"mcp_servers": []}), "mcp_servers: Extra"),
            (json!({"container": "c"}), "container: Extra"),
            (
                json!({"context_management": {"edits": [{"type": "compact_20260112"}]}}),
                "context_management: Extra inputs are not permitted",
            ),
            (
                json!({"tools": [{"type": "web_search_20250305", "name": "web_search"}]}),
                "Input tag 'web_search_20250305'",
            ),
            (
                json!({"messages": [{"role": "user", "content": [
                    {"type": "image", "source": {"type": "url", "url": "https://example.com/a.png"}}]}]}),
                "never downloads",
            ),
            (
                json!({"messages": [{"role": "user", "content": [
                    {"type": "document", "source": {"type": "text", "data": "x"}}]}]}),
                "Input tag 'document'",
            ),
            (json!({"max_tokens": null}), "max_tokens: Field required"),
        ] {
            let error = ask(extra).unwrap_err();
            assert!(error.message.contains(words), "{}", error.message);
            assert_eq!(error.status, 400);
        }
        let error = ask_as("2026-10-21", json!({"temperature": 1.0})).unwrap_err();
        assert!(error.message.contains("temperature"));
        assert!(ask_as("2020-01-01", json!({})).is_err());
    }

    #[test]
    fn the_longest_cache_time_counts() {
        let hour = json!({"type": "ephemeral", "ttl": "1h"});
        let body = ask(json!({"cache_control": {"type": "ephemeral"}, "messages": [
            {"role": "user", "content": [{"type": "text", "text": "x", "cache_control": hour}]}]}));
        assert_eq!(body.unwrap().native.unwrap().cache, CacheUse::Long);
    }
}
