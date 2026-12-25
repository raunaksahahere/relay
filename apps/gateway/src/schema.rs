//! The supported OpenAI-compatible subset. Unknown fields are rejected, never ignored.
//!
//! Messages, parameter names and accepted conversions ("10" for 10, for example) are those of
//! the original Pydantic model. `tests/fixtures/validation.json` holds its recorded answers.

use serde_json::{Map, Value};

use crate::error::RelayError;

pub const STRATEGIES: [&str; 5] =
    ["priority", "lowest_cost", "lowest_latency", "balanced", "weighted_round_robin"];
const ROLES: [&str; 4] = ["system", "developer", "user", "assistant"];
const CACHE_MODES: [&str; 3] = ["default", "use", "bypass"];

#[derive(Clone, Debug, PartialEq)]
pub struct Message {
    pub role: &'static str,
    pub text: String,
}

#[derive(Clone, Debug, PartialEq)]
pub struct ChatRequest {
    pub model: String,
    pub messages: Vec<Message>,
    pub temperature: Option<f64>,
    pub output_limit: Option<i64>,
    pub stream: bool,
    pub include_usage: bool,
    pub stop: Vec<String>,
    pub strategy: Option<&'static str>,
    pub cache: &'static str,
}

/// Collects problems. An unsupported field is reported first: it explains more than a
/// follow-on type error.
#[derive(Default)]
struct Problems {
    unsupported: Option<String>,
    invalid: Option<(String, String)>,
}

impl Problems {
    fn invalid(&mut self, at: &str, message: impl Into<String>) {
        self.invalid.get_or_insert_with(|| (at.to_owned(), message.into()));
    }

    fn missing(&mut self, at: &str) {
        self.invalid(at, "Field required");
    }

    fn unknown(&mut self, prefix: &str, object: &Map<String, Value>, known: &[&str]) {
        if let Some(name) = object.keys().find(|k| !known.contains(&k.as_str())) {
            self.unsupported.get_or_insert_with(|| format!("{prefix}{name}"));
        }
    }

    fn into_error(self) -> Option<RelayError> {
        if let Some(param) = self.unsupported {
            let message = format!(
                "Unsupported parameter: '{param}'. Relay rejects parameters it does not support \
                 instead of ignoring them."
            );
            return Some(RelayError::new(400, "unsupported_parameter", message).param(param));
        }
        let (param, message) = self.invalid?;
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

fn one_of(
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

fn boolean(p: &mut Problems, at: &str, value: &Value) -> bool {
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
fn count(p: &mut Problems, at: &str, value: Option<&Value>) -> Option<i64> {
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

fn temperature(p: &mut Problems, value: Option<&Value>) -> Option<f64> {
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

fn content(p: &mut Problems, at: &str, value: &Value) -> String {
    if let Value::String(s) = value {
        return s.clone();
    }
    let mut out = String::new();
    let mut valid = false;
    if let Value::Array(parts) = value {
        valid = !parts.is_empty();
        for (i, part) in parts.iter().enumerate() {
            let Value::Object(part) = part else {
                valid = false;
                continue;
            };
            p.unknown(&format!("{at}.{i}."), part, &["type", "text"]);
            match (part.get("type").and_then(Value::as_str), part.get("text")) {
                (Some("text"), Some(Value::String(text))) => out.push_str(text),
                _ => valid = false,
            }
        }
    }
    if !valid {
        p.invalid(&format!("{at}.str"), "Input should be a valid string");
    }
    out
}

fn messages(p: &mut Problems, value: Option<&Value>) -> Vec<Message> {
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
        let text = match item.get("content") {
            Some(value) => content(p, &format!("{at}.content"), value),
            None => {
                p.missing(&format!("{at}.content"));
                String::new()
            }
        };
        p.unknown(&format!("{at}."), item, &["role", "content"]);
        out.push(Message { role: role.unwrap_or("user"), text });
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

pub fn parse(raw: &Value) -> Result<ChatRequest, RelayError> {
    let Value::Object(body) = raw else {
        return Err(RelayError::bad_request(
            "Input should be a valid dictionary or instance of ChatCompletionRequest",
        ));
    };
    let mut problems = Problems::default();
    let p = &mut problems;

    let model = match body.get("model") {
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
    let messages = messages(p, body.get("messages"));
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
    let (mut strategy, mut cache) = (None, "default");
    match body.get("relay") {
        None => {}
        Some(Value::Object(o)) => {
            if let Some(v) = o.get("strategy").filter(|v| !v.is_null()) {
                strategy = one_of(p, "relay.strategy", v, &STRATEGIES);
            }
            if let Some(v) = o.get("cache") {
                cache = one_of(p, "relay.cache", v, &CACHE_MODES).unwrap_or(cache);
            }
            p.unknown("relay.", o, &["strategy", "cache"]);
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
            "relay",
        ],
    );
    if problems.unsupported.is_none() && problems.invalid.is_none() {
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
    }
    if let Some(error) = problems.into_error() {
        return Err(error);
    }
    Ok(ChatRequest {
        model: model.to_owned(),
        messages,
        temperature,
        output_limit: max_completion.or(max_tokens),
        stream,
        include_usage,
        stop,
        strategy,
        cache,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn answers_like_the_python_schema() {
        let cases: Vec<Value> =
            serde_json::from_str(include_str!("../tests/fixtures/validation.json")).unwrap();
        assert!(cases.len() > 90);
        for case in cases {
            let mut want = case["expect"].clone();
            let got = match parse(&case["body"]) {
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
                        "messages": r.messages.iter().map(|m| json!([m.role, m.text]))
                            .collect::<Vec<_>>(),
                        "temperature": r.temperature, "output_limit": r.output_limit,
                        "stream": r.stream, "include_usage": r.include_usage, "stop": r.stop,
                        "strategy": r.strategy, "cache": r.cache,
                    }})
                }
            };
            assert_eq!(got, want, "body: {}", case["body"]);
        }
    }
}
