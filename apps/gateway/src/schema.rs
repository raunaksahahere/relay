//! The supported OpenAI-compatible subset. Unknown fields are rejected, never ignored.
//!
//! Messages, parameter names and accepted conversions ("10" for 10, for example) are those of
//! the original Pydantic model. `tests/fixtures/validation.json` holds its recorded answers.

use serde_json::{Map, Value, json};

use crate::{
    error::RelayError,
    images::{Budget, Detail, Image, Limits},
};

pub const STRATEGIES: [&str; 5] =
    ["priority", "lowest_cost", "lowest_latency", "balanced", "weighted_round_robin"];
const ROLES: [&str; 5] = ["system", "developer", "user", "assistant", "tool"];
const ENCODINGS: [&str; 2] = ["float", "base64"];
const NAME_PATTERN: &str = "^[a-zA-Z0-9_-]{1,64}$";
pub(crate) const CACHE_MODES: [&str; 3] = ["default", "use", "bypass"];

#[derive(Clone, Debug, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct ToolCall {
    pub id: String,
    pub name: String,
    /// JSON text, passed on as the model wrote it.
    pub arguments: String,
    /// Opaque provider state. It travels where Google's OpenAI-compatible endpoint puts it:
    /// `extra_content.google.thought_signature`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub signature: Option<String>,
    /// Encrypted reasoning that a Responses deployment wants back with this call. It travels as
    /// `extra_content.relay.reasoning`, sealed to the deployment that made it.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub reasoning: Vec<String>,
}

impl ToolCall {
    /// As OpenAI's API defines it, without anything of ours or of another provider.
    pub fn to_plain(&self) -> Value {
        json!({
            "id": self.id,
            "type": "function",
            "function": {"name": self.name, "arguments": self.arguments},
        })
    }

    pub fn to_openai(&self) -> Value {
        let mut out = self.to_plain();
        if let Some(extra) = extra_content(self.signature.as_ref(), &self.reasoning) {
            out["extra_content"] = extra;
        }
        out
    }
}

/// What a client has to send back with a tool call, for the providers that need it.
pub fn extra_content(signature: Option<&String>, reasoning: &[String]) -> Option<Value> {
    let mut extra = Map::new();
    if let Some(signature) = signature {
        extra.insert("google".into(), json!({"thought_signature": signature}));
    }
    if !reasoning.is_empty() {
        extra.insert("relay".into(), json!({"reasoning": reasoning}));
    }
    (!extra.is_empty()).then_some(Value::Object(extra))
}

#[derive(Clone, Debug, PartialEq)]
pub enum Part {
    Text(String),
    Image(Image),
}

#[derive(Clone, Debug, Default, PartialEq)]
pub struct Message {
    pub role: &'static str,
    /// All text of the message, joined.
    pub text: String,
    /// Text and images in the order they were sent. Empty when there is no image.
    pub parts: Vec<Part>,
    pub tool_calls: Vec<ToolCall>,
    pub tool_call_id: Option<String>,
    /// Sealed reasoning, sent back to a Responses deployment. Such a message holds nothing else.
    pub reasoning: Option<String>,
    /// "commentary" or "final_answer", on answers of models that make the difference.
    pub phase: Option<&'static str>,
}

impl Message {
    /// How this message is written into the response cache key.
    pub fn cache_entry(&self) -> Value {
        let mut entry = vec![json!(self.role), json!(self.text)];
        if !self.tool_calls.is_empty() {
            let calls: Vec<_> = self.tool_calls.iter().map(ToolCall::to_openai).collect();
            entry.push(json!({ "tool_calls": calls }));
        }
        if let Some(id) = &self.tool_call_id {
            entry.push(json!({ "tool_call_id": id }));
        }
        Value::Array(entry)
    }
}

/// The public endpoint a request came in on, which decides the shape of the answer.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum Endpoint {
    #[default]
    Chat,
    Responses,
    Messages,
}

impl Endpoint {
    pub fn name(self) -> &'static str {
        match self {
            Self::Chat => "chat.completions",
            Self::Responses => "responses",
            Self::Messages => "messages",
        }
    }

    /// The upstream API that has the same shape.
    pub fn wire(self) -> crate::providers::Wire {
        match self {
            Self::Chat => crate::providers::Wire::Chat,
            Self::Responses => crate::providers::Wire::Responses,
            Self::Messages => crate::providers::Wire::Messages,
        }
    }
}

pub const EFFORTS: [&str; 7] = ["none", "minimal", "low", "medium", "high", "xhigh", "max"];

#[derive(Clone, Debug, Default, PartialEq)]
pub struct ChatRequest {
    pub endpoint: Endpoint,
    /// The first message is the `instructions` of a Responses request.
    pub instructions: bool,
    /// How much a reasoning model may think. Only Responses requests can choose it.
    pub effort: Option<&'static str>,
    pub model: String,
    pub messages: Vec<Message>,
    pub temperature: Option<f64>,
    pub output_limit: Option<i64>,
    pub stream: bool,
    pub include_usage: bool,
    pub stop: Vec<String>,
    pub strategy: Option<&'static str>,
    pub cache: &'static str,
    /// The caller accepts an answer to a similar question, where the team allows it.
    pub semantic_cache: bool,
    /// OpenAI-shaped, as the client sent them; each adapter translates.
    pub tools: Vec<Value>,
    pub tool_choice: Option<Value>,
    pub parallel_tool_calls: Option<bool>,
    /// None means ordinary text.
    pub response_format: Option<Value>,
    /// The original of a Messages request.
    pub native: Option<std::sync::Arc<crate::messages::Native>>,
    /// The template whose messages come first.
    pub prompt: Option<crate::prompts::Chosen>,
}

impl ChatRequest {
    /// Whether the model may see the tools. tool_choice "none" still needs a model that can
    /// read an earlier tool exchange.
    pub fn offers_tools(&self) -> bool {
        !self.tools.is_empty() || self.messages.iter().any(|m| !m.tool_calls.is_empty())
    }

    pub fn images(&self) -> impl Iterator<Item = &Image> {
        self.messages.iter().flat_map(|m| &m.parts).filter_map(|p| match p {
            Part::Image(image) => Some(image),
            Part::Text(_) => None,
        })
    }

    pub fn forces_tool(&self) -> bool {
        self.tool_choice.as_ref().is_some_and(|c| c == "required" || c.is_object())
    }

    pub fn json_format(&self) -> Option<&'static str> {
        match self.response_format.as_ref()?["type"].as_str()? {
            "json_object" => Some("json_object"),
            _ => Some("json_schema"),
        }
    }

    /// The optional fields that change an answer, for estimates and cache keys.
    pub fn extras(&self) -> Map<String, Value> {
        let mut found = Map::new();
        if !self.tools.is_empty() {
            found.insert("tools".into(), Value::Array(self.tools.clone()));
        }
        if let Some(choice) = &self.tool_choice {
            found.insert("tool_choice".into(), choice.clone());
        }
        if let Some(parallel) = self.parallel_tool_calls {
            found.insert("parallel_tool_calls".into(), json!(parallel));
        }
        if let Some(format) = &self.response_format {
            found.insert("response_format".into(), format.clone());
        }
        found
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct EmbeddingRequest {
    pub model: String,
    pub inputs: Vec<String>,
    pub base64: bool,
    pub dimensions: Option<i64>,
    pub strategy: Option<&'static str>,
}

/// Collects problems. An unsupported field is reported first: it explains more than a
/// follow-on type error.
#[derive(Default)]
pub(crate) struct Problems {
    pub unsupported: Option<String>,
    pub invalid: Option<(String, String)>,
    /// A complete error, for problems with a code of their own.
    pub other: Option<RelayError>,
}

impl Problems {
    pub fn none(&self) -> bool {
        self.unsupported.is_none() && self.invalid.is_none() && self.other.is_none()
    }

    pub fn other(&mut self, error: RelayError) {
        self.other.get_or_insert(error);
    }

    pub fn invalid(&mut self, at: &str, message: impl Into<String>) {
        self.invalid.get_or_insert_with(|| (at.to_owned(), message.into()));
    }

    pub fn missing(&mut self, at: &str) {
        self.invalid(at, "Field required");
    }

    pub fn unknown(&mut self, prefix: &str, object: &Map<String, Value>, known: &[&str]) {
        if let Some(name) = object.keys().find(|k| !known.contains(&k.as_str())) {
            self.unsupported.get_or_insert_with(|| format!("{prefix}{name}"));
        }
    }

    pub fn into_error(self) -> Option<RelayError> {
        if let Some(param) = self.unsupported {
            let message = format!(
                "Unsupported parameter: '{param}'. Relay rejects parameters it does not support \
                 instead of ignoring them."
            );
            return Some(RelayError::new(400, "unsupported_parameter", message).param(param));
        }
        let Some((param, message)) = self.invalid else { return self.other };
        Some(if param.is_empty() {
            RelayError::bad_request(message)
        } else {
            RelayError::bad_request(format!("{param}: {message}")).param(param)
        })
    }
}

fn choices(values: &[&str]) -> String {
    let quoted: Vec<_> = values.iter().map(|v| format!("'{v}'")).collect();
    let (last, rest) = quoted.split_last().expect("at least one choice");
    format!("Input should be {} or {last}", rest.join(", "))
}

pub(crate) fn one_of(
    p: &mut Problems,
    at: &str,
    value: &Value,
    allowed: &[&'static str],
) -> Option<&'static str> {
    let found = value.as_str().and_then(|v| allowed.iter().find(|a| **a == v).copied());
    if found.is_none() {
        p.invalid(at, choices(allowed));
    }
    found
}

pub(crate) fn boolean(p: &mut Problems, at: &str, value: &Value) -> bool {
    const UNCLEAR: &str = "Input should be a valid boolean, unable to interpret input";
    let parsed = match value {
        Value::Bool(b) => Ok(*b),
        Value::Number(n) => match n.as_f64() {
            Some(0.0) => Ok(false),
            Some(1.0) => Ok(true),
            Some(x) if x.fract() == 0.0 => Err(UNCLEAR),
            _ => Err("Input should be a valid boolean"),
        },
        Value::String(s) => match s.to_lowercase().as_str() {
            "true" | "t" | "yes" | "y" | "on" | "1" => Ok(true),
            "false" | "f" | "no" | "n" | "off" | "0" => Ok(false),
            _ => Err(UNCLEAR),
        },
        _ => Err("Input should be a valid boolean"),
    };
    parsed.unwrap_or_else(|message| {
        p.invalid(at, message);
        false
    })
}

/// A positive integer. Values too large for i64 saturate; the output limit then rejects them.
pub(crate) fn count(p: &mut Problems, at: &str, value: Option<&Value>) -> Option<i64> {
    let whole = |x: f64| (x.fract() == 0.0).then_some(x as i64);
    let parsed = match value? {
        Value::Null => return None,
        Value::Bool(b) => Ok(i64::from(*b)),
        Value::Number(n) => n
            .as_i64()
            .or_else(|| n.as_f64().and_then(whole))
            .ok_or("Input should be a valid integer, got a number with a fractional part"),
        Value::String(s) => s
            .trim()
            .parse::<i64>()
            .ok()
            .or_else(|| s.trim().parse::<f64>().ok().filter(|x| x.is_finite()).and_then(whole))
            .ok_or("Input should be a valid integer, unable to parse string as an integer"),
        _ => Err("Input should be a valid integer"),
    };
    match parsed {
        Ok(n) if n > 0 => return Some(n),
        Ok(_) => p.invalid(at, "Input should be greater than 0"),
        Err(message) => p.invalid(at, message),
    }
    None
}

pub(crate) fn temperature(p: &mut Problems, value: Option<&Value>) -> Option<f64> {
    const AT: &str = "temperature";
    let parsed = match value? {
        Value::Null => return None,
        Value::Bool(b) => Some(f64::from(u8::from(*b))),
        Value::Number(n) => n.as_f64(),
        Value::String(s) => match s.trim().parse::<f64>() {
            Ok(x) => Some(x),
            Err(_) => {
                p.invalid(AT, "Input should be a valid number, unable to parse string as a number");
                return None;
            }
        },
        _ => None,
    };
    match parsed {
        None => p.invalid(AT, "Input should be a valid number"),
        Some(x) if !x.is_finite() => p.invalid(AT, "Input should be a finite number"),
        Some(x) if x < 0.0 => p.invalid(AT, "Input should be greater than or equal to 0"),
        Some(x) if x > 2.0 => p.invalid(AT, "Input should be less than or equal to 2"),
        Some(x) => return Some(x),
    }
    None
}

pub(crate) fn object<'a>(
    p: &mut Problems,
    at: &str,
    value: Option<&'a Value>,
    class: &str,
) -> Option<&'a Map<String, Value>> {
    match value {
        None => p.missing(at),
        Some(Value::Object(found)) => return Some(found),
        Some(_) => {
            p.invalid(at, format!("Input should be a valid dictionary or instance of {class}"));
        }
    }
    None
}

pub(crate) fn string(p: &mut Problems, at: &str, value: Option<&Value>) -> String {
    match value {
        None => p.missing(at),
        Some(Value::String(s)) => return s.clone(),
        Some(_) => p.invalid(at, "Input should be a valid string"),
    }
    String::new()
}

pub(crate) fn is_name(value: &str) -> bool {
    (1..=64).contains(&value.len())
        && value.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
}

pub(crate) fn name(p: &mut Problems, at: &str, value: Option<&Value>) -> String {
    let found = string(p, at, value);
    if value.is_some_and(Value::is_string) && !is_name(&found) {
        p.invalid(at, format!("String should match pattern '{NAME_PATTERN}'"));
    }
    found
}

fn function_type(p: &mut Problems, at: &str, value: Option<&Value>) {
    match value {
        None => p.missing(at),
        Some(v) if v == "function" => {}
        Some(_) => p.invalid(at, "Input should be 'function'"),
    }
}

/// Copies an optional field, unless it is absent or null, after checking its type.
pub(crate) fn optional(
    p: &mut Problems,
    at: &str,
    from: &Map<String, Value>,
    into: &mut Map<String, Value>,
    key: &str,
) {
    let Some(value) = from.get(key).filter(|v| !v.is_null()) else { return };
    let at = format!("{at}.{key}");
    let checked = match key {
        "description" => json!(string(p, &at, Some(value))),
        "strict" => json!(boolean(p, &at, value)),
        _ => {
            if !value.is_object() {
                p.invalid(&at, "Input should be a valid dictionary");
            }
            value.clone()
        }
    };
    into.insert(key.to_owned(), checked);
}

pub(crate) fn list<'a>(
    p: &mut Problems,
    at: &str,
    value: &'a Value,
    max: usize,
) -> Option<&'a [Value]> {
    let Value::Array(items) = value else {
        p.invalid(at, "Input should be a valid list");
        return None;
    };
    let found = items.len();
    if found == 0 {
        p.invalid(at, "List should have at least 1 item after validation, not 0");
    } else if found > max {
        p.invalid(
            at,
            format!("List should have at most {max} items after validation, not {found}"),
        );
        return None;
    }
    Some(items)
}

/// Only the extensions this gateway hands out itself are accepted back.
fn signature(p: &mut Problems, at: &str, value: Option<&Value>) -> (Option<String>, Vec<String>) {
    let extra = value.filter(|v| !v.is_null());
    let Some(extra) = extra.and_then(|v| object(p, at, Some(v), "ExtraContent")) else {
        return (None, vec![]);
    };
    p.unknown(&format!("{at}."), extra, &["google", "relay"]);
    let reasoning = extra.get("relay").map_or_else(Vec::new, |own| {
        let sealed: Option<Vec<_>> = own["reasoning"]
            .as_array()
            .filter(|_| own.as_object().is_some_and(|o| o.len() == 1))
            .and_then(|all| all.iter().map(|v| v.as_str().map(str::to_owned)).collect());
        let sealed = sealed.filter(|all| all.iter().all(|s| Sealed::open(s).is_some()));
        if sealed.is_none() {
            p.invalid(&format!("{at}.relay"), "must be returned exactly as it was received");
        }
        sealed.unwrap_or_default()
    });
    let google = extra.contains_key("google") || !extra.contains_key("relay");
    (google.then(|| google_signature(p, at, extra)).flatten(), reasoning)
}

fn google_signature(p: &mut Problems, at: &str, extra: &Map<String, Value>) -> Option<String> {
    let at = format!("{at}.google");
    let google = object(p, &at, extra.get("google"), "GoogleExtra")?;
    p.unknown(&format!("{at}."), google, &["thought_signature"]);
    let found = string(p, &format!("{at}.thought_signature"), google.get("thought_signature"));
    (!found.is_empty()).then_some(found)
}

/// Reasoning that only the deployment and model that wrote it can read.
///
/// Relay stores no conversations, so the origin travels with the data. It is not a secret: a
/// forged one only leads to a refusal by the provider, which checks its own encryption.
#[derive(Debug, PartialEq)]
pub struct Sealed<'a> {
    pub origin: &'a str,
    pub id: &'a str,
    pub content: &'a str,
}

const SEAL: &str = "relay1";

impl<'a> Sealed<'a> {
    pub fn origin_of(provider: uuid::Uuid, model: &str) -> String {
        use sha2::{Digest, Sha256};
        hex::encode(Sha256::digest(format!("{provider}:{model}")))[..16].to_owned()
    }

    pub fn close(origin: &str, id: &str, content: &str) -> String {
        format!("{SEAL}.{origin}.{id}.{content}")
    }

    pub fn open(raw: &'a str) -> Option<Self> {
        let mut parts = raw.splitn(4, '.');
        let (seal, origin, id, content) =
            (parts.next()?, parts.next()?, parts.next()?, parts.next()?);
        let sound = seal == SEAL
            && origin.len() == 16
            && !id.is_empty()
            && id.len() <= 128
            && id.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-');
        sound.then_some(Self { origin, id, content })
    }
}

fn tool_calls(p: &mut Problems, at: &str, value: Option<&Value>) -> Vec<ToolCall> {
    let Some(value) = value.filter(|v| !v.is_null()) else { return vec![] };
    let mut out = Vec::new();
    for (i, item) in list(p, at, value, 128).unwrap_or_default().iter().enumerate() {
        let at = format!("{at}.{i}");
        let Some(call) = object(p, &at, Some(item), "ToolCall") else { continue };
        let id = string(p, &format!("{at}.id"), call.get("id"));
        if call.get("id").is_some_and(Value::is_string) {
            if id.is_empty() {
                p.invalid(&format!("{at}.id"), "String should have at least 1 character");
            } else if id.chars().count() > 128 {
                p.invalid(&format!("{at}.id"), "String should have at most 128 characters");
            }
        }
        function_type(p, &format!("{at}.type"), call.get("type"));
        let at_function = format!("{at}.function");
        let (signature, reasoning) =
            signature(p, &format!("{at}.extra_content"), call.get("extra_content"));
        let mut found =
            ToolCall { id, name: String::new(), arguments: String::new(), signature, reasoning };
        if let Some(f) = object(p, &at_function, call.get("function"), "FunctionCall") {
            found.name = name(p, &format!("{at_function}.name"), f.get("name"));
            found.arguments = string(p, &format!("{at_function}.arguments"), f.get("arguments"));
            p.unknown(&format!("{at_function}."), f, &["name", "arguments"]);
        }
        p.unknown(&format!("{at}."), call, &["id", "type", "function", "extra_content"]);
        out.push(found);
    }
    out
}

fn tools(p: &mut Problems, value: Option<&Value>) -> Vec<Value> {
    let Some(value) = value.filter(|v| !v.is_null()) else { return vec![] };
    let mut out = Vec::new();
    for (i, item) in list(p, "tools", value, 128).unwrap_or_default().iter().enumerate() {
        let at = format!("tools.{i}");
        let Some(tool) = object(p, &at, Some(item), "Tool") else { continue };
        function_type(p, &format!("{at}.type"), tool.get("type"));
        let at_function = format!("{at}.function");
        let mut function = Map::new();
        if let Some(f) = object(p, &at_function, tool.get("function"), "FunctionDefinition") {
            function.insert(
                "name".into(),
                json!(name(p, &format!("{at_function}.name"), f.get("name"))),
            );
            for key in ["description", "parameters", "strict"] {
                optional(p, &at_function, f, &mut function, key);
            }
            p.unknown(
                &format!("{at_function}."),
                f,
                &["name", "description", "parameters", "strict"],
            );
        }
        p.unknown(&format!("{at}."), tool, &["type", "function"]);
        out.push(json!({"type": "function", "function": function}));
    }
    out
}

fn tool_choice(p: &mut Problems, value: Option<&Value>) -> Option<Value> {
    let value = value.filter(|v| !v.is_null())?;
    let named =
        value.as_object().filter(|o| o.len() == 2 && o.get("type") == Some(&json!("function")));
    let valid = matches!(value.as_str(), Some("none" | "auto" | "required"))
        || named
            .and_then(|o| o.get("function")?.as_object())
            .filter(|f| f.len() == 1)
            .and_then(|f| f.get("name")?.as_str())
            .is_some_and(is_name);
    if !valid {
        p.invalid(
            "tool_choice",
            "must be 'none', 'auto', 'required' or \
             {'type': 'function', 'function': {'name': ...}}",
        );
    }
    Some(value.clone())
}

fn response_format(p: &mut Problems, value: Option<&Value>) -> Option<Value> {
    const AT: &str = "response_format";
    let value = value.filter(|v| !v.is_null())?;
    let Value::Object(found) = value else {
        p.invalid(AT, "Input should be a valid dictionary or object to extract fields from");
        return None;
    };
    let Some(tag) = found.get("type") else {
        p.invalid(AT, "Unable to extract tag using discriminator 'type'");
        return None;
    };
    match tag.as_str() {
        Some(kind @ ("text" | "json_object")) => {
            p.unknown(&format!("{AT}.{kind}."), found, &["type"]);
            (kind == "json_object").then(|| json!({"type": "json_object"}))
        }
        Some("json_schema") => {
            let at = format!("{AT}.json_schema.json_schema");
            let mut schema = Map::new();
            if let Some(given) = object(p, &at, found.get("json_schema"), "JsonSchema") {
                schema.insert(
                    "name".into(),
                    json!(name(p, &format!("{at}.name"), given.get("name"))),
                );
                optional(p, &at, given, &mut schema, "description");
                match given.get("schema") {
                    None => p.missing(&format!("{at}.schema")),
                    Some(v) => {
                        if !v.is_object() {
                            p.invalid(
                                &format!("{at}.schema"),
                                "Input should be a valid dictionary",
                            );
                        }
                        schema.insert("schema".into(), v.clone());
                    }
                }
                optional(p, &at, given, &mut schema, "strict");
                p.unknown(&format!("{at}."), given, &["name", "description", "schema", "strict"]);
            }
            p.unknown(&format!("{AT}.json_schema."), found, &["type", "json_schema"]);
            Some(json!({"type": "json_schema", "json_schema": schema}))
        }
        _ => {
            let shown = tag.as_str().map_or_else(|| tag.to_string(), str::to_owned);
            p.invalid(
                AT,
                format!(
                    "Input tag '{shown}' found using 'type' does not match any of the expected \
                     tags: 'text', 'json_object', 'json_schema'"
                ),
            );
            None
        }
    }
}

/// What the request-level rules require of a tool conversation.
pub(crate) fn check_tools(
    p: &mut Problems,
    messages: &[Message],
    tools: &[Value],
    choice: Option<&Value>,
    parallel: Option<bool>,
) {
    const OPEN: &str = "every tool call needs a tool message before the conversation continues";
    if tools.is_empty() && (choice.is_some() || parallel.is_some()) {
        p.invalid("", "tool_choice and parallel_tool_calls require tools");
    }
    let names: Vec<_> = tools.iter().filter_map(|t| t["function"]["name"].as_str()).collect();
    if names.iter().collect::<std::collections::HashSet<_>>().len() != names.len() {
        p.invalid("", "tool names must be unique");
    }
    let wanted = choice.and_then(|c| c["function"]["name"].as_str());
    if wanted.is_some_and(|w| !names.contains(&w)) {
        p.invalid("", "tool_choice names a function that is not in tools");
    }
    let mut unanswered = std::collections::HashSet::new();
    for message in messages {
        if message.role == "tool" {
            if !message.tool_call_id.as_deref().is_some_and(|id| unanswered.remove(id)) {
                p.invalid("", "a tool message must answer an earlier tool call");
            }
        } else if !unanswered.is_empty() {
            p.invalid("", OPEN);
        }
        unanswered.extend(message.tool_calls.iter().map(|c| c.id.as_str()));
    }
    if !unanswered.is_empty() {
        p.invalid("", OPEN);
    }
}

/// An image part of a user message. `value` holds `url` and `detail`.
pub(crate) fn image(
    p: &mut Problems,
    images: &mut Budget,
    at: &str,
    url: Option<&Value>,
    detail: Option<&Value>,
    detail_at: &str,
) -> Option<Image> {
    let detail = match detail.filter(|v| !v.is_null()) {
        None => Detail::Auto,
        Some(v) => Detail::parse(one_of(p, detail_at, v, &Detail::NAMES)?)?,
    };
    let Some(Value::String(url)) = url else {
        string(p, at, url);
        return None;
    };
    images.take(at, url, detail).map_err(|e| p.other(e)).ok()
}

fn image_part(
    p: &mut Problems,
    images: &mut Budget,
    at: &str,
    part: &Map<String, Value>,
) -> Option<Image> {
    p.unknown(&format!("{at}."), part, &["type", "image_url"]);
    let at = format!("{at}.image_url");
    let given = object(p, &at, part.get("image_url"), "ImageURL")?;
    p.unknown(&format!("{at}."), given, &["url", "detail"]);
    let (url, detail) = (given.get("url"), given.get("detail"));
    image(p, images, &format!("{at}.url"), url, detail, &format!("{at}.detail"))
}

fn content(
    p: &mut Problems,
    images: &mut Budget,
    at: &str,
    value: &Value,
    role: Option<&str>,
) -> (String, Vec<Part>) {
    if let Value::String(s) = value {
        return (s.clone(), vec![]);
    }
    let (mut out, mut ordered) = (String::new(), vec![]);
    let (mut valid, mut pictures) = (false, false);
    if let Value::Array(parts) = value {
        valid = !parts.is_empty();
        for (i, part) in parts.iter().enumerate() {
            let Value::Object(part) = part else {
                valid = false;
                continue;
            };
            let at = format!("{at}.{i}");
            if part.get("type").is_some_and(|t| t == "image_url") {
                pictures = true;
                if role != Some("user") {
                    p.invalid(&at, "images are supported only in user messages");
                } else if let Some(found) = image_part(p, images, &at, part) {
                    ordered.push(Part::Image(found));
                }
                continue;
            }
            p.unknown(&format!("{at}."), part, &["type", "text"]);
            match (part.get("type").and_then(Value::as_str), part.get("text")) {
                (Some("text"), Some(Value::String(text))) => {
                    out.push_str(text);
                    ordered.push(Part::Text(text.clone()));
                }
                _ => valid = false,
            }
        }
    }
    if !valid {
        p.invalid(&format!("{at}.str"), "Input should be a valid string");
    }
    if !pictures {
        ordered.clear();
    }
    (out, ordered)
}

fn messages(p: &mut Problems, images: &mut Budget, value: Option<&Value>) -> Vec<Message> {
    let Some(value) = value else {
        p.missing("messages");
        return vec![];
    };
    let Value::Array(items) = value else {
        p.invalid("messages", "Input should be a valid list");
        return vec![];
    };
    if items.is_empty() {
        p.invalid("messages", "List should have at least 1 item after validation, not 0");
    }
    if items.len() > 1000 {
        let found = items.len();
        p.invalid(
            "messages",
            format!("List should have at most 1000 items after validation, not {found}"),
        );
        return vec![];
    }
    let mut out = Vec::with_capacity(items.len());
    for (i, item) in items.iter().enumerate() {
        let at = format!("messages.{i}");
        let Value::Object(item) = item else {
            p.invalid(&at, "Input should be a valid dictionary or instance of Message");
            continue;
        };
        let role = match item.get("role") {
            Some(role) => one_of(p, &format!("{at}.role"), role, &ROLES),
            None => {
                p.missing(&format!("{at}.role"));
                None
            }
        };
        let given = item.get("content").filter(|v| !v.is_null());
        let (text, parts) = given.map_or_else(Default::default, |v| {
            content(p, images, &format!("{at}.content"), v, role)
        });
        let calls = tool_calls(p, &format!("{at}.tool_calls"), item.get("tool_calls"));
        let call_id = match item.get("tool_call_id").filter(|v| !v.is_null()) {
            None => None,
            Some(value) => {
                let at = format!("{at}.tool_call_id");
                let id = string(p, &at, Some(value));
                if value.is_string() && id.is_empty() {
                    p.invalid(&at, "String should have at least 1 character");
                } else if id.chars().count() > 128 {
                    p.invalid(&at, "String should have at most 128 characters");
                }
                Some(id)
            }
        };
        p.unknown(&format!("{at}."), item, &["role", "content", "tool_calls", "tool_call_id"]);
        let role = role.unwrap_or("user");
        if !calls.is_empty() && role != "assistant" {
            p.invalid(&at, "only assistant messages may carry tool_calls");
        } else if call_id.is_some() && role != "tool" {
            p.invalid(&at, "only tool messages may carry tool_call_id");
        } else if role == "tool" && call_id.is_none() {
            p.invalid(&at, "tool messages need tool_call_id");
        } else if given.is_none() && calls.is_empty() {
            p.invalid(&at, "content is required");
        }
        out.push(Message {
            role,
            text,
            parts,
            tool_calls: calls,
            tool_call_id: call_id,
            ..Message::default()
        });
    }
    out
}

fn stop(p: &mut Problems, value: Option<&Value>) -> Vec<String> {
    match value {
        None | Some(Value::Null) => return vec![],
        Some(Value::String(s)) if s.is_empty() => {
            p.invalid("stop", "String should have at least 1 character");
            return vec![];
        }
        Some(Value::String(s)) => return vec![s.clone()],
        Some(Value::Array(items)) if items.len() <= 4 => {
            let texts: Option<Vec<_>> =
                items.iter().map(|x| x.as_str().map(str::to_owned)).collect();
            if let Some(texts) = texts {
                return texts;
            }
        }
        _ => {}
    }
    p.invalid("stop", "Input should be a valid string");
    vec![]
}

pub(crate) fn model_name(p: &mut Problems, value: Option<&Value>) -> String {
    let model = match value {
        None => {
            p.missing("model");
            ""
        }
        Some(Value::String(s)) => {
            if s.is_empty() {
                p.invalid("model", "String should have at least 1 character");
            } else if s.chars().count() > 160 {
                p.invalid("model", "String should have at most 160 characters");
            }
            s
        }
        Some(_) => {
            p.invalid("model", "Input should be a valid string");
            ""
        }
    };
    model.to_owned()
}

pub fn parse(raw: &Value, limits: &Limits) -> Result<ChatRequest, RelayError> {
    let Value::Object(body) = raw else {
        return Err(RelayError::bad_request(
            "Input should be a valid dictionary or instance of ChatCompletionRequest",
        ));
    };
    let mut problems = Problems::default();
    let p = &mut problems;

    let model = model_name(p, body.get("model"));
    let messages = messages(p, &mut Budget::new(*limits), body.get("messages"));
    let temperature = temperature(p, body.get("temperature"));
    let max_tokens = count(p, "max_tokens", body.get("max_tokens"));
    let max_completion = count(p, "max_completion_tokens", body.get("max_completion_tokens"));
    let stream = body.get("stream").is_some_and(|v| boolean(p, "stream", v));
    let mut include_usage = false;
    let options = match body.get("stream_options") {
        None | Some(Value::Null) => false,
        Some(Value::Object(o)) => {
            include_usage = o
                .get("include_usage")
                .is_some_and(|v| boolean(p, "stream_options.include_usage", v));
            p.unknown("stream_options.", o, &["include_usage"]);
            true
        }
        Some(_) => {
            p.invalid(
                "stream_options",
                "Input should be a valid dictionary or instance of StreamOptions",
            );
            false
        }
    };
    let stop = stop(p, body.get("stop"));
    match body.get("n") {
        None | Some(Value::Null | Value::Bool(true)) => {}
        Some(v) if v.as_f64() == Some(1.0) => {}
        Some(_) => p.invalid("n", "Input should be 1"),
    }
    let tools = tools(p, body.get("tools"));
    let choice = tool_choice(p, body.get("tool_choice"));
    let parallel = match body.get("parallel_tool_calls") {
        None | Some(Value::Null) => None,
        Some(v) => Some(boolean(p, "parallel_tool_calls", v)),
    };
    let format = response_format(p, body.get("response_format"));
    let (mut strategy, mut cache, mut semantic_cache) = (None, "default", false);
    match body.get("relay") {
        None => {}
        Some(Value::Object(o)) => {
            if let Some(v) = o.get("strategy").filter(|v| !v.is_null()) {
                strategy = one_of(p, "relay.strategy", v, &STRATEGIES);
            }
            if let Some(v) = o.get("cache") {
                cache = one_of(p, "relay.cache", v, &CACHE_MODES).unwrap_or(cache);
            }
            if let Some(v) = o.get("semantic_cache") {
                semantic_cache = boolean(p, "relay.semantic_cache", v);
            }
            p.unknown("relay.", o, &["strategy", "cache", "semantic_cache"]);
        }
        Some(_) => {
            p.invalid("relay", "Input should be a valid dictionary or instance of RelayOptions");
        }
    }
    p.unknown(
        "",
        body,
        &[
            "model",
            "messages",
            "temperature",
            "max_tokens",
            "max_completion_tokens",
            "stream",
            "stream_options",
            "stop",
            "n",
            "tools",
            "tool_choice",
            "parallel_tool_calls",
            "response_format",
            "relay",
        ],
    );
    if problems.none() {
        let p = &mut problems;
        if options && !stream {
            p.invalid("", "stream_options requires stream=true");
        }
        if max_tokens.zip(max_completion).is_some_and(|(a, b)| a != b) {
            p.invalid("", "max_tokens and max_completion_tokens disagree; send only one");
        }
        if !messages.iter().any(|m| matches!(m.role, "user" | "assistant")) {
            p.invalid("", "messages must contain at least one user message");
        }
        check_tools(p, &messages, &tools, choice.as_ref(), parallel);
    }
    if let Some(error) = problems.into_error() {
        return Err(error);
    }
    Ok(ChatRequest {
        prompt: None,
        native: None,
        endpoint: Endpoint::Chat,
        instructions: false,
        effort: None,
        model,
        messages,
        temperature,
        output_limit: max_completion.or(max_tokens),
        stream,
        include_usage,
        stop,
        strategy,
        cache,
        semantic_cache,
        tools,
        tool_choice: choice,
        parallel_tool_calls: parallel,
        response_format: format,
    })
}

pub fn parse_embeddings(raw: &Value) -> Result<EmbeddingRequest, RelayError> {
    let Value::Object(body) = raw else {
        return Err(RelayError::bad_request(
            "Input should be a valid dictionary or instance of EmbeddingRequest",
        ));
    };
    let mut problems = Problems::default();
    let p = &mut problems;
    let model = model_name(p, body.get("model"));
    let inputs = match body.get("input") {
        None => {
            p.missing("input");
            vec![]
        }
        Some(value) => {
            let items = match value {
                Value::String(_) => std::slice::from_ref(value),
                Value::Array(items) if items.len() <= 2048 => items.as_slice(),
                _ => &[],
            };
            let texts: Vec<_> = items
                .iter()
                .filter_map(|v| v.as_str().filter(|t| !t.is_empty()).map(str::to_owned))
                .collect();
            if texts.is_empty() || texts.len() != items.len() {
                p.invalid(
                    "input",
                    "must be a non-empty string or an array of 1 to 2048 non-empty strings",
                );
            }
            texts
        }
    };
    let base64 = body
        .get("encoding_format")
        .is_some_and(|v| one_of(p, "encoding_format", v, &ENCODINGS) == Some("base64"));
    let dimensions = count(p, "dimensions", body.get("dimensions"));
    if dimensions.is_some_and(|n| n > 8192) {
        p.invalid("dimensions", "Input should be less than or equal to 8192");
    }
    let mut strategy = None;
    match body.get("relay") {
        None => {}
        Some(Value::Object(o)) => {
            if let Some(v) = o.get("strategy").filter(|v| !v.is_null()) {
                strategy = one_of(p, "relay.strategy", v, &STRATEGIES);
            }
            p.unknown("relay.", o, &["strategy"]);
        }
        Some(_) => {
            p.invalid("relay", "Input should be a valid dictionary or instance of EmbeddingOptions")
        }
    }
    p.unknown("", body, &["model", "input", "encoding_format", "dimensions", "relay"]);
    match problems.into_error() {
        Some(error) => Err(error),
        None => Ok(EmbeddingRequest { model, inputs, base64, dimensions, strategy }),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn answers_like_the_python_schema() {
        let cases: Vec<Value> =
            serde_json::from_str(include_str!("../tests/fixtures/validation.json")).unwrap();
        assert!(cases.len() > 90);
        for case in cases {
            if case["body"]["messages"][0]["content"][0]["type"] == "image_url" {
                continue; // the Python engine takes no images; this one does
            }
            let mut want = case["expect"].clone();
            let got = match parse(&case["body"], &Limits::default()) {
                Err(e) => {
                    let mut body = e.body(None);
                    body["status"] = json!(e.status);
                    body
                }
                Ok(r) => {
                    // Python integers have no upper bound; ours saturate.
                    if want["ok"]["output_limit"].as_f64().is_some_and(|x| x > 1e18) {
                        want["ok"]["output_limit"] = json!(i64::MAX);
                    }
                    json!({"ok": {
                        "model": r.model,
                        "messages": r.messages.iter().map(Message::cache_entry)
                            .collect::<Vec<_>>(),
                        "extras": r.extras(),
                        "temperature": r.temperature, "output_limit": r.output_limit,
                        "stream": r.stream, "include_usage": r.include_usage, "stop": r.stop,
                        "strategy": r.strategy, "cache": r.cache,
                    }})
                }
            };
            assert_eq!(got, want, "body: {}", case["body"]);
        }
    }

    #[test]
    fn embeddings_answer_like_the_python_schema() {
        let cases: Vec<Value> =
            serde_json::from_str(include_str!("../tests/fixtures/embeddings.json")).unwrap();
        for case in cases {
            let got = match parse_embeddings(&case["body"]) {
                Err(e) => {
                    let mut body = e.body(None);
                    body["status"] = json!(e.status);
                    body
                }
                Ok(r) => json!({"ok": {
                    "model": r.model, "inputs": r.inputs, "base64": r.base64,
                    "dimensions": r.dimensions, "strategy": r.strategy,
                }}),
            };
            assert_eq!(got, case["expect"], "body: {}", case["body"]);
        }
    }
}
