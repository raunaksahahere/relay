//! Prompt templates: which version a request asks for, and its text with the values put in.
//!
//! `relay.prompt` in a request names a template of the key's own team. Its messages are put in
//! front of the request's own before the request is read, so everything behind (validation,
//! limits, estimates, routing) sees an ordinary request.
//!
//! Rendering is one pass over the text. `{{name}}` becomes the value and nothing in a value is
//! looked at again, so a value cannot bring in another variable, and there is nothing to evaluate.

use std::{
    collections::{BTreeMap, HashMap},
    num::NonZeroUsize,
    sync::{Arc, Mutex},
};

use lru::LruCache;
use serde::Deserialize;
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use sqlx::{FromRow, PgPool};
use uuid::Uuid;

use crate::{db, error::RelayError, labels::Labels, schema::Endpoint, snapshot::TeamConfig};

/// What a rendered template may add to a request.
const MOST_BYTES: usize = 1_000_000;
const AT: &str = "relay.prompt";

#[derive(Clone, Debug, Deserialize)]
pub struct Template {
    pub messages: Vec<Line>,
    #[serde(default)]
    pub variables: BTreeMap<String, Variable>,
}

#[derive(Clone, Debug, Deserialize)]
pub struct Line {
    pub role: String,
    pub content: String,
}

#[derive(Clone, Debug, Deserialize)]
pub struct Variable {
    #[serde(rename = "type")]
    pub kind: String,
    /// Without one, the variable has to be given.
    #[serde(default)]
    pub default: Option<Value>,
    #[serde(default)]
    pub options: Vec<String>,
    #[serde(default)]
    pub max_length: Option<usize>,
}

/// A label of a prompt, as in the snapshot.
#[derive(Clone, Debug, FromRow)]
pub struct Label {
    pub prompt_id: Uuid,
    pub label: String,
    pub version: i32,
    pub candidate_version: Option<i32>,
    pub candidate_percent: Option<i32>,
    pub split_id: Option<Uuid>,
}

#[derive(Clone, Debug)]
pub struct Prompt {
    pub id: Uuid,
    pub labels: HashMap<String, Label>,
}

/// What a request ran with, for its record.
#[derive(Clone, Debug, PartialEq)]
pub struct Chosen {
    pub id: Uuid,
    pub name: String,
    pub version: i32,
    pub label: Option<String>,
    /// Set only where the split decided: a caller without an identity is not part of it.
    pub split: Option<Uuid>,
}

impl Chosen {
    pub fn as_json(&self) -> Value {
        json!({"name": self.name, "version": self.version, "label": self.label,
               "split": self.split.is_some()})
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Ask {
    name: String,
    version: Option<i32>,
    label: Option<String>,
    #[serde(default)]
    variables: Map<String, Value>,
}

/// Whether this identity belongs to the candidate. The same one always gets the same answer, and
/// raising the share only adds identities.
pub fn in_candidate(split: Uuid, who: &str, percent: i32) -> bool {
    let mut hash = Sha256::new();
    hash.update(split.as_bytes());
    hash.update(who.as_bytes());
    let digest = hash.finalize();
    let first = u64::from_be_bytes(digest[..8].try_into().expect("a digest has 32 bytes"));
    first % 100 < u64::try_from(percent).unwrap_or(0)
}

fn is_name(text: &str) -> bool {
    text.len() <= 40
        && text.starts_with(|c: char| c.is_ascii_lowercase())
        && text.chars().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_')
}

/// Anything in double braces that is not a declared variable stays as it is.
fn fill(text: &str, values: &BTreeMap<&str, String>) -> String {
    let (mut out, mut rest) = (String::with_capacity(text.len()), text);
    while let Some(start) = rest.find("{{") {
        let after = &rest[start + 2..];
        let value = after.find("}}").and_then(|end| {
            let name = after[..end].trim_matches(' ');
            Some((values.get(name).filter(|_| is_name(name))?, end))
        });
        if let Some((value, end)) = value {
            out.push_str(&rest[..start]);
            out.push_str(value);
            rest = &after[end + 2..];
        } else {
            out.push_str(&rest[..=start]);
            rest = &rest[start + 1..];
        }
    }
    out.push_str(rest);
    out
}

fn wrong(name: &str, why: &str) -> RelayError {
    let error =
        RelayError::new(400, "prompt_variables_invalid", format!("Variable '{name}' {why}"));
    error.param(format!("{AT}.variables.{name}"))
}

/// The text of a value, if it is of the declared type. Errors never repeat the value.
fn written(name: &str, kind: &Variable, value: &Value) -> Result<String, RelayError> {
    let text = match (kind.kind.as_str(), value) {
        ("string", Value::String(s)) => s.clone(),
        ("choice", Value::String(s)) if kind.options.contains(s) => s.clone(),
        ("choice", _) => {
            return Err(wrong(name, &format!("must be one of: {}", kind.options.join(", "))));
        }
        ("integer", Value::Number(n)) if n.is_i64() || n.is_u64() => n.to_string(),
        ("number", Value::Number(n)) => n.to_string(),
        ("boolean", Value::Bool(b)) => b.to_string(),
        (kind, _) => return Err(wrong(name, &format!("must be of type {kind}"))),
    };
    match kind.max_length {
        Some(most) if text.chars().count() > most => {
            Err(wrong(name, &format!("may have at most {most} characters")))
        }
        _ => Ok(text),
    }
}

impl Template {
    pub fn render(&self, given: &Map<String, Value>) -> Result<Vec<Line>, RelayError> {
        if let Some(name) = given.keys().find(|k| !self.variables.contains_key(*k)) {
            let name: String = name.chars().take(40).collect();
            return Err(wrong(&name, "is not declared by this version"));
        }
        let mut values = BTreeMap::new();
        for (name, kind) in &self.variables {
            let value = given.get(name).filter(|v| !v.is_null()).or(kind.default.as_ref());
            let value = value.ok_or_else(|| wrong(name, "is required"))?;
            values.insert(name.as_str(), written(name, kind, value)?);
        }
        let mut size = 0;
        let mut lines = Vec::with_capacity(self.messages.len());
        for line in &self.messages {
            let content = fill(&line.content, &values);
            size += content.len();
            if size > MOST_BYTES {
                let message = format!("The rendered prompt is larger than {MOST_BYTES} bytes");
                return Err(RelayError::new(413, "request_too_large", message).param(AT));
            }
            lines.push(Line { role: line.role.clone(), content });
        }
        Ok(lines)
    }
}

/// Published versions. They never change, so one that was read once stays valid.
pub struct Versions {
    pool: PgPool,
    cache: Mutex<LruCache<(Uuid, i32), Arc<Template>>>,
}

impl Versions {
    pub fn new(pool: PgPool) -> Self {
        let size = NonZeroUsize::new(500).expect("a positive size");
        Self { pool, cache: Mutex::new(LruCache::new(size)) }
    }

    async fn get(&self, prompt: Uuid, version: i32) -> Result<Option<Arc<Template>>, RelayError> {
        let key = (prompt, version);
        if let Some(found) = self.cache.lock().expect("no panics hold this lock").get(&key) {
            return Ok(Some(found.clone()));
        }
        let query = sqlx::query_scalar(
            "SELECT content FROM prompt_versions WHERE prompt_id = $1 AND version = $2",
        );
        let row: Option<Value> =
            db::bounded(query.bind(prompt).bind(version).fetch_optional(&self.pool))
                .await
                .map_err(|e| {
                    db::refuse(&e, "dependency_unavailable", "A backing store is unavailable")
                })?;
        let Some(row) = row else { return Ok(None) };
        let template: Template = serde_json::from_value(row).map_err(|_| RelayError::internal())?;
        let template = Arc::new(template);
        self.cache.lock().expect("no panics hold this lock").put(key, template.clone());
        Ok(Some(template))
    }

    /// The prompt a request asks for, or None if it asks for none.
    pub async fn resolve(
        &self,
        raw: &[u8],
        config: &TeamConfig,
        labels: &Labels,
    ) -> Result<Option<(Chosen, Vec<Line>)>, RelayError> {
        // Most requests have no such word, and then nothing is read twice. One that hides it
        // behind escapes is refused later, where `relay.prompt` is an unknown field.
        if !raw.windows(8).any(|w| w == b"\"prompt\"") {
            return Ok(None);
        }
        #[derive(Deserialize)]
        struct Outer {
            relay: Option<Inner>,
        }
        #[derive(Deserialize)]
        struct Inner {
            prompt: Option<Value>,
        }
        let Ok(Outer { relay: Some(Inner { prompt: Some(ask) }) }) = serde_json::from_slice(raw)
        else {
            return Ok(None);
        };
        let ask: Ask = serde_json::from_value(ask).map_err(|_| {
            RelayError::bad_request(
                "relay.prompt takes a name, a version or a label, and variables",
            )
            .param(AT)
        })?;
        let missing = |what: String| RelayError::new(404, "prompt_not_found", what).param(AT);
        let name: String = ask.name.chars().take(60).collect();
        let prompt = config
            .prompts
            .get(&ask.name)
            .ok_or_else(|| missing(format!("Prompt '{name}' does not exist in this team")))?;
        let mut chosen =
            Chosen { id: prompt.id, name: ask.name, version: 0, label: None, split: None };
        match (ask.version, ask.label) {
            (Some(_), Some(_)) => {
                let message = "relay.prompt takes a version or a label, not both";
                return Err(RelayError::bad_request(message).param(AT));
            }
            (Some(version), None) => chosen.version = version,
            (None, label) => {
                let label = label.unwrap_or_else(|| "production".into());
                let found = prompt.labels.get(&label).ok_or_else(|| {
                    let label: String = label.chars().take(40).collect();
                    missing(format!("Prompt '{name}' has no label '{label}'"))
                })?;
                chosen.version = found.version;
                let who = labels.end_user.as_ref().or(labels.session.as_ref());
                if let (Some(split), Some(candidate), Some(percent), Some(who)) =
                    (found.split_id, found.candidate_version, found.candidate_percent, who)
                {
                    chosen.split = Some(split);
                    if in_candidate(split, who, percent) {
                        chosen.version = candidate;
                    }
                }
                chosen.label = Some(label);
            }
        }
        let version = chosen.version;
        let template = self
            .get(prompt.id, version)
            .await?
            .ok_or_else(|| missing(format!("Prompt '{name}' has no version {version}")))?;
        let lines = template.render(&ask.variables)?;
        Ok(Some((chosen, lines)))
    }
}

/// Puts the rendered messages in front of the request's own, in the shape of its endpoint.
pub fn insert(body: &mut Value, lines: Vec<Line>, endpoint: Endpoint) -> Result<(), RelayError> {
    let Some(body) = body.as_object_mut() else { return Ok(()) }; // refused where it is read
    if let Some(relay) = body.get_mut("relay").and_then(Value::as_object_mut) {
        relay.remove("prompt");
        if relay.is_empty() {
            body.remove("relay");
        }
    }
    let plain = |line: Line| json!({"role": line.role, "content": line.content});
    let (instructions, list) = match endpoint {
        Endpoint::Chat => (None, "messages"),
        Endpoint::Responses => (Some("instructions"), "input"),
        Endpoint::Messages => (Some("system"), "messages"),
    };
    let mut lines = lines;
    if let Some(field) = instructions {
        let (system, others): (Vec<_>, Vec<_>) =
            lines.into_iter().partition(|line| line.role == "system");
        lines = others;
        if !system.is_empty() {
            if body.get(field).is_some_and(|v| !v.is_null()) {
                let message =
                    format!("The prompt brings its own instructions, so leave out '{field}'");
                return Err(RelayError::bad_request(message).param(field));
            }
            let text: Vec<_> = system.into_iter().map(|line| line.content).collect();
            body.insert(field.into(), json!(text.join("\n\n")));
        }
    }
    let mut all: Vec<Value> = lines.into_iter().map(plain).collect();
    match body.remove(list) {
        None | Some(Value::Null) => {}
        Some(Value::Array(own)) => all.extend(own),
        Some(Value::String(own)) if endpoint == Endpoint::Responses => {
            all.push(json!({"role": "user", "content": own}));
        }
        Some(other) => {
            body.insert(list.into(), other); // of the wrong type, which is said where it is read
            return Ok(());
        }
    }
    body.insert(list.into(), Value::Array(all));
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn template(content: &str, variables: Value) -> Template {
        serde_json::from_value(
            json!({"messages": [{"role": "user", "content": content}], "variables": variables}),
        )
        .unwrap()
    }

    fn render(content: &str, variables: Value, given: Value) -> Result<String, RelayError> {
        let given = given.as_object().unwrap().clone();
        template(content, variables).render(&given).map(|lines| lines[0].content.clone())
    }

    #[test]
    fn values_are_put_in_once_and_never_read_again() {
        let kinds = json!({"a": {"type": "string"}, "b": {"type": "string", "default": "B"}});
        let text = "{{a}} {{ b }} {{{a}}} {{unknown}} {{a {{b}} é{{";
        let out = render(text, kinds, json!({"a": "{{b}}"})).unwrap();
        assert_eq!(out, "{{b}} B {{{b}}} {{unknown}} {{a B é{{");
    }

    #[test]
    fn values_must_fit_their_type() {
        let kinds = json!({"n": {"type": "integer"}, "x": {"type": "number", "default": 1.5},
                           "c": {"type": "choice", "options": ["de", "en"], "default": "en"},
                           "s": {"type": "string", "max_length": 3, "default": ""},
                           "b": {"type": "boolean", "default": false}});
        let ok = render("{{n}} {{x}} {{c}} {{b}}{{s}}", kinds.clone(), json!({"n": 7}));
        assert_eq!(ok.unwrap(), "7 1.5 en false");
        for bad in [
            json!({}),
            json!({"n": null}),
            json!({"n": 1.5}),
            json!({"n": "SECRET"}),
            json!({"n": 1, "c": "SECRET"}),
            json!({"n": 1, "s": "SECRET"}),
            json!({"n": 1, "b": "SECRET"}),
            json!({"n": 1, "other": "SECRET"}),
        ] {
            let error = render("", kinds.clone(), bad.clone()).unwrap_err();
            assert_eq!(error.code, "prompt_variables_invalid", "{bad}");
            assert!(!error.message.contains("SECRET"));
        }
    }

    #[test]
    fn a_split_is_stable_and_only_grows() {
        let split = Uuid::from_u128(7);
        let of = |percent| {
            (0..5000)
                .filter(|n| in_candidate(split, &format!("eu_{n}"), percent))
                .collect::<Vec<_>>()
        };
        let (small, large) = (of(20), of(50));
        assert_eq!(small, of(20));
        assert!(small.iter().all(|n| large.contains(n)));
        assert!((850..1150).contains(&small.len()) && (2300..2700).contains(&large.len()));
        assert_ne!(small, {
            let other = Uuid::from_u128(8);
            (0..5000).filter(|n| in_candidate(other, &format!("eu_{n}"), 20)).collect::<Vec<_>>()
        });
    }

    #[test]
    fn each_endpoint_gets_its_own_shape() {
        let lines = || {
            ["system", "user"].map(|role| Line { role: role.into(), content: role.into() }).to_vec()
        };
        let mut chat = json!({"relay": {"prompt": {}}, "messages": [{"role": "user"}]});
        insert(&mut chat, lines(), Endpoint::Chat).unwrap();
        assert!(chat.get("relay").is_none() && chat["messages"].as_array().unwrap().len() == 3);
        let mut responses = json!({"relay": {"prompt": {}, "cache": "use"}, "input": "Hi"});
        insert(&mut responses, lines(), Endpoint::Responses).unwrap();
        assert_eq!(responses["instructions"], "system");
        assert_eq!(responses["input"][1], json!({"role": "user", "content": "Hi"}));
        assert_eq!(responses["relay"], json!({"cache": "use"}));
        let mut twice = json!({"system": "mine", "messages": []});
        let error = insert(&mut twice, lines(), Endpoint::Messages).unwrap_err();
        assert_eq!(error.param.as_deref(), Some("system"));
    }
}
