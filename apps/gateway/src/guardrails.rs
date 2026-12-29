//! A team's own rules about what may go to a model and what may come back.
//!
//! Rules look for patterns; they do not understand text. What they find is recorded as a kind and
//! a number, never as the text itself. A rule in preview is evaluated and recorded and changes
//! nothing. Where a rule should remove something from a place that cannot be rewritten, such as
//! signed reasoning or a tool's schema, the request is refused instead.

use std::{
    collections::BTreeMap,
    ops::Range,
    sync::{Arc, LazyLock},
};

use regex::{Regex, RegexBuilder};
use serde::Deserialize;
use serde_json::{Map, Value, json};

use crate::{
    error::RelayError,
    messages::Native,
    providers::StreamEvent,
    schema::{ChatRequest, Part, ToolCall},
};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Stage {
    Input,
    Output,
}

impl Stage {
    fn name(self) -> &'static str {
        match self {
            Self::Input => "input",
            Self::Output => "output",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord)]
pub enum Action {
    Flag,
    Redact,
    Block,
}

impl Action {
    fn parse(name: &str) -> Self {
        match name {
            "flag" => Self::Flag,
            "redact" => Self::Redact,
            _ => Self::Block,
        }
    }
}

/// One row of `guardrails`, or an unsaved rule to try out.
#[derive(Clone, Debug, Deserialize, sqlx::FromRow)]
pub struct Row {
    pub name: String,
    pub kind: String,
    pub stage: String,
    pub action: String,
    pub mode: String,
    pub settings: Value,
}

#[derive(Clone, Debug)]
pub struct Guardrail {
    name: String,
    kind: String,
    stage: String,
    action: Action,
    enforce: bool,
    check: Check,
}

#[derive(Clone, Debug)]
enum Check {
    /// What to look for, and what to write in its place.
    Text(Vec<Pattern>),
    /// Names of the tools that may be offered and called.
    Tools(Vec<String>),
    Content(Content),
    /// The settings could not be read. When enforced it lets nothing through.
    Broken,
}

#[derive(Clone, Debug, Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
struct Content {
    max_characters: Option<usize>,
    /// False refuses them.
    links: Option<bool>,
    images: Option<bool>,
}

type Valid = fn(&str) -> bool;

static LINK: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\b(?:https?://|www\.)[^\s<>\x22]+").expect("a valid pattern")
});

fn digits(text: &str) -> Vec<u32> {
    text.chars().filter_map(|c| c.to_digit(10)).collect()
}

fn luhn(text: &str) -> bool {
    let digits = digits(text);
    let sum: u32 = digits
        .iter()
        .rev()
        .enumerate()
        .map(|(i, d)| match (i % 2, d * 2) {
            (0, _) => *d,
            (_, twice) if twice > 9 => twice - 9,
            (_, twice) => twice,
        })
        .sum();
    (13..=19).contains(&digits.len()) && (2..=6).contains(&digits[0]) && sum.is_multiple_of(10)
}

/// The check digits of an IBAN: moved to the end and read as a number, it leaves 1 modulo 97.
fn iban(text: &str) -> bool {
    let plain: Vec<char> = text.chars().filter(|c| *c != ' ').collect();
    if !(15..=34).contains(&plain.len()) {
        return false;
    }
    let rest = plain[4..].iter().chain(&plain[..4]).filter_map(|c| c.to_digit(36));
    rest.fold(0, |n, d| if d > 9 { (n * 100 + d) % 97 } else { (n * 10 + d) % 97 }) == 1
}

fn ssn(text: &str) -> bool {
    let (area, rest) = text.split_at(3);
    !matches!(area, "000" | "666")
        && !area.starts_with('9')
        && &rest[1..3] != "00"
        && &rest[4..] != "0000"
}

fn phone(text: &str) -> bool {
    (8..=15).contains(&digits(text).len())
}

fn any(_: &str) -> bool {
    true
}

/// The label, what to look for, and what a match has to pass.
type Pattern = (&'static str, Arc<Regex>, Valid);

const OCTET: &str = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)";

const PATTERNS: [&str; 7] = ["email", "phone", "card", "iban", "us_ssn", "ip_address", "secret"];
/// One of each for all teams. Every compiled expression keeps memory of its own for searching, which
/// must not grow with the number of teams.
static COMPILED: LazyLock<BTreeMap<&str, Pattern>> =
    LazyLock::new(|| PATTERNS.iter().filter_map(|n| Some((*n, compile(n)?))).collect());

fn pattern(name: &str) -> Option<Pattern> {
    COMPILED.get(name).cloned()
}

/// The patterns a team can choose from. False positives are listed in docs/guides/guardrails.md.
fn compile(name: &str) -> Option<Pattern> {
    let (label, source, valid): (_, String, Valid) = match name {
        "email" => (
            "EMAIL",
            r"(?i)\b[a-z0-9._%+\-]+@[a-z0-9\-]+(?:\.[a-z0-9\-]+)*\.[a-z]{2,}\b".into(),
            any,
        ),
        "phone" => (
            "PHONE",
            r"\+\d{1,3}(?:[ .\-]?\(?\d{1,4}\)?){2,5}\b|(?:\(\d{3}\) ?|\b\d{3}[ .\-])\d{3}[ .\-]\d{4}\b"
                .into(),
            phone,
        ),
        "card" => ("CARD", r"\b\d(?:[ \-]?\d){12,18}\b".into(), luhn),
        "iban" => ("IBAN", r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?\b".into(), iban),
        "us_ssn" => ("SSN", r"\b\d{3}-\d{2}-\d{4}\b".into(), ssn),
        "ip_address" => ("IP", format!(r"\b(?:{OCTET}\.){{3}}{OCTET}\b"), any),
        "secret" => (
            "SECRET",
            [
                r"\brelay_sk_[A-Za-z0-9_\-]{20,}",
                r"\bsk-[A-Za-z0-9_\-]{20,}",
                r"\bAKIA[0-9A-Z]{16}\b",
                r"\bgh[pousr]_[A-Za-z0-9]{36,}",
                r"\bgithub_pat_[A-Za-z0-9_]{40,}",
                r"\bxox[abprs]-[A-Za-z0-9\-]{10,}",
                r"\bAIza[A-Za-z0-9_\-]{35}",
                r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}",
                r"-----BEGIN [A-Z ]*PRIVATE KEY-----(?s:.*?)(?:-----END [A-Z ]*PRIVATE KEY-----|\z)",
            ]
            .join("|"),
            any,
        ),
        _ => return None,
    };
    Some((label, Arc::new(Regex::new(&source).expect("a valid pattern")), valid))
}

/// The words as one pattern, each only as a whole word.
fn words(words: &[String]) -> Option<Arc<Regex>> {
    let edge = |c: Option<char>| if c.is_some_and(|c| c.is_alphanumeric()) { r"\b" } else { "" };
    let each: Vec<_> = words
        .iter()
        .map(|w| {
            let (first, last) = (edge(w.chars().next()), edge(w.chars().last()));
            format!("{first}{}{last}", regex::escape(w))
        })
        .collect();
    let usable = !words.is_empty() && words.iter().all(|w| !w.trim().is_empty());
    if !usable {
        return None;
    }
    // Each team has its own, so the memory for searching is kept small.
    RegexBuilder::new(&format!("(?i)(?:{})", each.join("|")))
        .dfa_size_limit(256 * 1024)
        .build()
        .ok()
        .map(Arc::new)
}

fn list(settings: &Value, name: &str) -> Option<Vec<String>> {
    settings.get(name)?.as_array()?.iter().map(|v| v.as_str().map(str::to_owned)).collect()
}

impl Guardrail {
    pub fn read(row: Row) -> Self {
        let settings = &row.settings;
        let check = match row.kind.as_str() {
            "patterns" => list(settings, "patterns")
                .filter(|names| !names.is_empty())
                .and_then(|names| names.iter().map(|n| pattern(n)).collect())
                .map(Check::Text),
            "words" => list(settings, "words")
                .and_then(|w| words(&w))
                .map(|found| Check::Text(vec![("REMOVED", found, any)])),
            "tools" => list(settings, "allowed").map(Check::Tools),
            "content" => serde_json::from_value(settings.clone()).ok().map(Check::Content),
            _ => None,
        };
        Self {
            name: row.name,
            kind: row.kind,
            stage: row.stage,
            action: Action::parse(&row.action),
            enforce: row.mode != "preview",
            check: check.unwrap_or(Check::Broken),
        }
    }

    fn at(&self, stage: Stage) -> bool {
        self.stage == "both" || self.stage == stage.name()
    }
}

/// Whether an answer has to be checked before any of it may be sent.
pub fn holds_answers(rules: &[Guardrail]) -> bool {
    rules.iter().any(|r| r.enforce && r.action != Action::Flag && r.at(Stage::Output))
}

/// Whether any rule looks at answers.
pub fn check_answers(rules: &[Guardrail]) -> bool {
    rules.iter().any(|r| r.at(Stage::Output))
}

fn ranges(text: &str, find: &Regex, valid: Valid) -> Vec<Range<usize>> {
    find.find_iter(text).filter(|m| valid(m.as_str())).map(|m| m.range()).collect()
}

/// What a request or an answer is made of. The parts that cannot be changed come apart.
#[derive(Default)]
struct Material {
    texts: Vec<String>,
    fixed: Vec<String>,
    tools: Vec<String>,
    images: usize,
}

/// What one rule came to. Only this is recorded.
#[derive(Clone, Debug, PartialEq)]
pub struct Finding {
    pub kind: String,
    pub outcome: &'static str,
    pub record: Value,
}

pub struct Verdict {
    pub findings: Vec<Finding>,
    /// Set when the request or answer must not go on.
    pub refusal: Option<RelayError>,
    /// What to take out of the text.
    cut: Vec<Pattern>,
}

fn judge(rules: &[Guardrail], stage: Stage, m: &Material) -> Verdict {
    let mut verdict = Verdict { findings: vec![], refusal: None, cut: vec![] };
    for rule in rules.iter().filter(|r| r.at(stage)) {
        let (mut found, mut stuck) = (BTreeMap::<String, usize>::new(), false);
        match &rule.check {
            Check::Text(patterns) => {
                for (label, find, valid) in patterns {
                    let count = |texts: &[String]| -> usize {
                        texts.iter().map(|t| ranges(t, find, *valid).len()).sum()
                    };
                    let (loose, fixed) = (count(&m.texts), count(&m.fixed));
                    stuck |= fixed > 0;
                    if loose + fixed > 0 {
                        found.insert(label.to_lowercase(), loose + fixed);
                    }
                }
            }
            Check::Tools(allowed) => {
                let foreign = m.tools.iter().filter(|t| !allowed.contains(t)).count();
                if foreign > 0 {
                    found.insert("tools_not_allowed".into(), foreign);
                }
            }
            Check::Content(c) => {
                let characters: usize = m.texts.iter().map(|t| t.chars().count()).sum();
                if c.max_characters.is_some_and(|most| characters > most) {
                    found.insert("characters".into(), characters);
                }
                let links: usize = m.texts.iter().map(|t| LINK.find_iter(t).count()).sum();
                if c.links == Some(false) && links > 0 {
                    found.insert("links".into(), links);
                }
                if c.images == Some(false) && m.images > 0 {
                    found.insert("images".into(), m.images);
                }
            }
            Check::Broken => {
                found.insert("unreadable_rule".into(), 1);
                stuck = true;
            }
        }
        if found.is_empty() {
            continue;
        }
        let action = match rule.action {
            Action::Redact if stuck => Action::Block,
            action => action,
        };
        let outcome = match (rule.enforce, action) {
            (_, Action::Flag) => "flagged",
            (true, Action::Redact) => "redacted",
            (true, Action::Block) => "blocked",
            (false, Action::Redact) => "would_redact",
            (false, Action::Block) => "would_block",
        };
        let record = json!({
            "rule": rule.name, "kind": rule.kind, "stage": stage.name(), "outcome": outcome,
            "found": found,
        });
        if outcome == "blocked" && verdict.refusal.is_none() {
            let what = match stage {
                Stage::Input => "request",
                Stage::Output => "answer",
            };
            let message =
                format!("The rule '{}' of this team does not allow the {what}", rule.name);
            verdict.refusal =
                Some(RelayError::new(400, "guardrail_blocked", message).details(record.clone()));
        }
        if outcome == "redacted"
            && let Check::Text(patterns) = &rule.check
        {
            verdict.cut.extend(patterns.iter().cloned());
        }
        verdict.findings.push(Finding { kind: rule.kind.clone(), outcome, record });
    }
    verdict
}

/// Writes a label where something was found. Says whether anything was.
fn cut(text: &mut String, patterns: &[Pattern]) -> bool {
    let mut changed = false;
    for (label, find, valid) in patterns {
        for range in ranges(text, find, *valid).into_iter().rev() {
            text.replace_range(range, &format!("[{label}]"));
            changed = true;
        }
    }
    changed
}

/// Every text in a JSON value. A number is one as well: a card number can be written as one.
fn each_leaf(value: &mut Value, f: &mut dyn FnMut(&mut String) -> bool) -> bool {
    match value {
        Value::String(text) => f(text),
        Value::Number(n) => {
            let mut text = n.to_string();
            let changed = f(&mut text);
            if changed {
                *value = Value::String(text);
            }
            changed
        }
        Value::Array(items) => items.iter_mut().fold(false, |changed, v| each_leaf(v, f) | changed),
        Value::Object(map) => map.values_mut().fold(false, |changed, v| each_leaf(v, f) | changed),
        _ => false,
    }
}

/// A call's arguments are JSON text. They are changed inside its strings, so it stays JSON.
fn each_argument(arguments: &mut String, f: &mut dyn FnMut(&mut String) -> bool) {
    match serde_json::from_str::<Value>(arguments) {
        Ok(mut value) => {
            if each_leaf(&mut value, f) {
                *arguments = value.to_string();
            }
        }
        Err(_) => {
            f(arguments);
        }
    }
}

/// The texts in the content of an Anthropic message. `fixed` gets those with a signature.
fn each_block(
    value: &mut Value,
    f: &mut dyn FnMut(&mut String) -> bool,
    fixed: &mut dyn FnMut(&str),
) {
    match value {
        Value::String(text) => {
            f(text);
        }
        Value::Array(items) => items.iter_mut().for_each(|v| each_block(v, f, fixed)),
        Value::Object(block) => each_field(block, f, fixed),
        _ => {}
    }
}

fn each_field(
    block: &mut Map<String, Value>,
    f: &mut dyn FnMut(&mut String) -> bool,
    fixed: &mut dyn FnMut(&str),
) {
    let signed = block.get("type").is_some_and(|t| t == "thinking" || t == "thinking_delta");
    for (key, value) in block {
        match (key.as_str(), value) {
            // Names and opaque data, which mean nothing outside the protocol.
            ("type" | "id" | "tool_use_id" | "signature" | "data" | "media_type", _) => {}
            ("name" | "cache_control" | "role" | "model" | "stop_reason", _) => {}
            ("thinking", Value::String(text)) if signed => fixed(text),
            ("input", value) => {
                each_leaf(value, f);
            }
            ("partial_json", Value::String(text)) => each_argument(text, f),
            (_, value) => each_block(value, f, fixed),
        }
    }
}

fn tool_names(tools: &[Value]) -> Vec<String> {
    tools.iter().filter_map(|t| t["function"]["name"].as_str().map(str::to_owned)).collect()
}

/// Runs over a request twice at most: once to look, and again if something is to be removed.
fn walk_request(
    body: &mut ChatRequest,
    f: &mut dyn FnMut(&mut String) -> bool,
    fixed: &mut dyn FnMut(&str),
) {
    for m in &mut body.messages {
        f(&mut m.text);
        for part in &mut m.parts {
            if let Part::Text(text) = part {
                f(text);
            }
        }
        for call in &mut m.tool_calls {
            each_argument(&mut call.arguments, f);
        }
    }
    for value in body.tools.iter().chain(&body.response_format) {
        // Changing a schema would change what is asked for.
        each_leaf(&mut value.clone(), &mut |text| {
            fixed(text);
            false
        });
    }
    body.stop.iter().for_each(|s| fixed(s));
}

/// The same for the original of a Messages request.
fn walk_native(
    native: &mut Native,
    f: &mut dyn FnMut(&mut String) -> bool,
    fixed: &mut dyn FnMut(&str),
) {
    for (key, value) in native.fields_mut() {
        match key.as_str() {
            "messages" | "system" => each_block(value, f, fixed),
            "model" => {}
            _ => {
                each_leaf(&mut value.clone(), &mut |text| {
                    fixed(text);
                    false
                });
            }
        }
    }
}

/// Checks a request and takes out what the rules say. After a refusal nothing was changed.
pub fn check_request(
    rules: &[Guardrail],
    body: &mut ChatRequest,
    inputs: &mut [String],
) -> Verdict {
    if !rules.iter().any(|r| r.at(Stage::Input)) {
        return Verdict { findings: vec![], refusal: None, cut: vec![] };
    }
    let mut m = Material {
        tools: tool_names(&body.tools),
        images: body.images().count(),
        ..Material::default()
    };
    m.texts.extend(inputs.iter().cloned());
    {
        let (texts, fixed) = (&mut m.texts, &mut m.fixed);
        let mut read = |text: &mut String| {
            texts.push(text.clone());
            false
        };
        let mut keep = |text: &str| fixed.push(text.to_owned());
        match body.native.as_mut() {
            Some(native) => walk_native(std::sync::Arc::make_mut(native), &mut read, &mut keep),
            None => {
                // With parts, the text is their sum and would be counted twice.
                walk_request(body, &mut read, &mut keep);
            }
        }
    }
    let verdict = judge(rules, Stage::Input, &m);
    if verdict.refusal.is_none() && !verdict.cut.is_empty() {
        let mut f = |text: &mut String| cut(text, &verdict.cut);
        inputs.iter_mut().for_each(|text| {
            f(text);
        });
        walk_request(body, &mut f, &mut |_| {});
        if let Some(native) = body.native.as_mut() {
            walk_native(std::sync::Arc::make_mut(native), &mut f, &mut |_| {});
        }
    }
    verdict
}

/// An answer in all the forms it is kept in.
pub struct Answer<'a> {
    pub text: &'a mut String,
    pub calls: &'a mut Vec<ToolCall>,
    pub steps: &'a mut Vec<StreamEvent>,
    pub raw: &'a mut Option<Value>,
}

/// Checks a complete answer and takes out what the rules say.
pub fn check_answer(rules: &[Guardrail], answer: Answer) -> Verdict {
    let Answer { text, calls, steps, raw } = answer;
    let mut m = Material::default();
    m.tools.extend(calls.iter().map(|c| c.name.clone()));
    merge(steps);
    {
        let (texts, fixed) = (&mut m.texts, &mut m.fixed);
        let mut read = |text: &mut String| {
            texts.push(text.clone());
            false
        };
        let mut keep = |text: &str| fixed.push(text.to_owned());
        let native = raw.is_some() || steps.iter().any(|s| s.raw.is_some());
        if native {
            raw.iter_mut().for_each(|raw| each_block(raw, &mut read, &mut keep));
            let events = steps.iter_mut().filter_map(|s| s.raw.as_mut());
            events.for_each(|raw| each_block(raw, &mut read, &mut keep));
        } else {
            read(text);
            calls.iter_mut().for_each(|c| each_argument(&mut c.arguments, &mut read));
        }
    }
    let verdict = judge(rules, Stage::Output, &m);
    if verdict.refusal.is_none() && !verdict.cut.is_empty() {
        let mut f = |text: &mut String| cut(text, &verdict.cut);
        f(text);
        calls.iter_mut().for_each(|c| each_argument(&mut c.arguments, &mut f));
        raw.iter_mut().for_each(|raw| each_block(raw, &mut f, &mut |_| {}));
        for step in steps {
            f(&mut step.text);
            if let Some(tool) = &mut step.tool {
                each_argument(&mut tool.arguments, &mut f);
            }
            if let Some(raw) = &mut step.raw {
                each_block(raw, &mut f, &mut |_| {});
            }
        }
    }
    verdict
}

/// Joins the pieces of a stream, so that nothing is hidden by the way it was cut up. What
/// belongs together ends up in the first piece.
fn merge(steps: &mut Vec<StreamEvent>) {
    let mut out: Vec<StreamEvent> = Vec::with_capacity(steps.len());
    // Where the text of the current item, and each tool call or block, began.
    let mut text: Option<usize> = None;
    let mut calls = BTreeMap::<usize, usize>::new();
    let mut blocks = BTreeMap::<(u64, String), usize>::new();
    for step in steps.drain(..) {
        if step.item.is_some() {
            text = None;
        }
        if let Some(raw) = &step.raw {
            const PIECES: [(&str, &str); 3] = [
                ("text_delta", "text"),
                ("input_json_delta", "partial_json"),
                ("thinking_delta", "thinking"),
            ];
            let kind = raw["delta"]["type"].as_str().unwrap_or_default();
            if let Some((_, field)) = PIECES.iter().find(|(name, _)| *name == kind) {
                let key = (raw["index"].as_u64().unwrap_or(0), kind.to_owned());
                if let Some(first) = blocks.get(&key) {
                    let more = raw["delta"][*field].as_str().unwrap_or_default();
                    let first = &mut out[*first];
                    if let Some(Value::String(whole)) =
                        first.raw.as_mut().map(|raw| &mut raw["delta"][*field])
                    {
                        whole.push_str(more);
                    }
                    first.text.push_str(&step.text);
                    if let (Some(tool), Some(more)) = (&mut first.tool, &step.tool) {
                        tool.arguments.push_str(&more.arguments);
                    }
                    first.hidden += step.hidden;
                    continue;
                }
                blocks.insert(key, out.len());
            }
            out.push(step);
            continue;
        }
        let mut step = step;
        if !step.text.is_empty() {
            match text {
                Some(at) => {
                    let more = std::mem::take(&mut step.text);
                    out[at].text.push_str(&more);
                }
                None => text = Some(out.len()),
            }
        }
        if let Some(delta) = &step.tool {
            match calls.get(&delta.index) {
                Some(at) => {
                    let more = step.tool.take().expect("checked above");
                    if let Some(first) = &mut out[*at].tool {
                        first.arguments.push_str(&more.arguments);
                        first.id = first.id.take().or(more.id);
                        first.name = first.name.take().or(more.name);
                        first.signature = first.signature.take().or(more.signature);
                        first.reasoning.extend(more.reasoning);
                    }
                }
                None => {
                    calls.insert(delta.index, out.len());
                }
            }
        }
        if step != StreamEvent::default() {
            out.push(step);
        }
    }
    *steps = out;
}

/// A rule applied to a sample, for the dashboard.
pub fn try_out(row: Row, sample: &str) -> Value {
    let m = Material { texts: vec![sample.to_owned()], ..Material::default() };
    let verdict = judge(&[Guardrail::read(row)], Stage::Input, &m);
    let mut text = sample.to_owned();
    cut(&mut text, &verdict.cut);
    json!({
        "found": verdict.findings.first().map_or_else(|| json!({}), |f| f.record["found"].clone()),
        "outcome": verdict.findings.first().map(|f| f.outcome),
        "text": if verdict.refusal.is_some() { None } else { Some(text) },
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::providers::ToolDelta;

    fn rule(kind: &str, action: &str, mode: &str, settings: Value) -> Guardrail {
        Guardrail::read(Row {
            name: "r".into(),
            kind: kind.into(),
            stage: "both".into(),
            action: action.into(),
            mode: mode.into(),
            settings,
        })
    }

    fn finds(name: &str, text: &str) -> bool {
        let (_, find, valid) = pattern(name).unwrap();
        !ranges(text, &find, valid).is_empty()
    }

    #[test]
    fn patterns_find_what_they_say_and_check_digits() {
        for (name, yes, no) in [
            ("email", "write to ann.b+x@mail.example.org.", "ann at example.org, @ann, a@b"),
            ("phone", "call +49 30 901820 or (212) 555-0147", "in 2026, 1234567890, 10.12.2026"),
            ("card", "4111 1111 1111 1111", "4111 1111 1111 1112"),
            ("card", "card:5500005555555559.", "1234567890123456"),
            ("iban", "DE89 3704 0044 0532 0130 00", "DE88 3704 0044 0532 0130 00"),
            ("iban", "GB82WEST12345698765432", "AB12 CDEF"),
            ("us_ssn", "078-05-1120", "000-12-3456, 900-12-3456, 123-00-1234"),
            ("ip_address", "from 10.0.0.255 on", "256.1.1.1, 1.2.3"),
            ("secret", "key AKIAIOSFODNN7EXAMPLE", "AKIA is a prefix, sk-short"),
            ("secret", "-----BEGIN RSA PRIVATE KEY-----\nabc", "-----BEGIN CERTIFICATE-----"),
        ] {
            assert!(finds(name, yes), "{name} misses {yes}");
            assert!(!finds(name, no), "{name} wrongly finds {no}");
        }
    }

    #[test]
    fn words_match_whole_and_in_any_case() {
        let found = words(&["Project X".into(), "c++".into()]).unwrap();
        assert!(found.is_match("the PROJECT X plan") && found.is_match("in C++, too"));
        assert!(!found.is_match("project xylophone"));
        assert!(words(&[" ".into()]).is_none());
    }

    #[test]
    fn a_rule_in_preview_changes_nothing_and_one_that_cannot_be_read_blocks() {
        let mail = json!({"patterns": ["email"]});
        let ask = |rules: &[Guardrail]| {
            let mut inputs = ["to a@example.com and b@example.com".to_owned()];
            let v = check_request(rules, &mut ChatRequest::default(), &mut inputs);
            (inputs[0].clone(), v.findings.first().map(|f| f.outcome), v.refusal.is_some())
        };
        let same = "to a@example.com and b@example.com".to_owned();
        assert_eq!(ask(&[]), (same.clone(), None, false));
        let preview = rule("patterns", "redact", "preview", mail.clone());
        assert_eq!(ask(&[preview]), (same.clone(), Some("would_redact"), false));
        let redact = rule("patterns", "redact", "enforce", mail.clone());
        assert_eq!(ask(&[redact]), ("to [EMAIL] and [EMAIL]".into(), Some("redacted"), false));
        let block = rule("patterns", "block", "enforce", mail);
        assert_eq!(ask(&[block]), (same.clone(), Some("blocked"), true));
        for settings in [json!({}), json!({"patterns": ["colour"]}), json!({"patterns": []})] {
            let broken = rule("patterns", "redact", "enforce", settings);
            assert_eq!(ask(&[broken]), (same.clone(), Some("blocked"), true));
        }
    }

    #[test]
    fn records_hold_no_text() {
        let r = rule("words", "block", "enforce", json!({"words": ["hunter2"]}));
        let v = check_request(&[r], &mut ChatRequest::default(), &mut ["hunter2".to_owned()]);
        let refusal = v.refusal.unwrap();
        assert!(!format!("{:?}{refusal:?}", v.findings).contains("hunter2"));
        assert_eq!(refusal.details.unwrap()["found"], json!({"removed": 1}));
    }

    #[test]
    fn arguments_stay_json_even_when_a_number_is_removed() {
        let mut arguments = r#"{"card": 4111111111111111, "to": "a\u0040example.com"}"#.to_owned();
        let patterns = [pattern("card").unwrap(), pattern("email").unwrap()];
        each_argument(&mut arguments, &mut |t| cut(t, &patterns));
        assert_eq!(
            serde_json::from_str::<Value>(&arguments).unwrap(),
            json!({"card": "[CARD]", "to": "[EMAIL]"})
        );
    }

    #[test]
    fn what_a_stream_cut_in_two_is_found() {
        let text = |t: &str| StreamEvent { text: t.into(), ..StreamEvent::default() };
        let call = |t: &str| StreamEvent {
            tool: Some(ToolDelta {
                index: 0,
                arguments: t.into(),
                id: None,
                name: None,
                signature: None,
                reasoning: vec![],
            }),
            ..StreamEvent::default()
        };
        let mut steps = vec![
            text("mail a@exa"),
            text("mple.com now"),
            call(r#"{"to":"b@ex"#),
            call(r#"ample.com"}"#),
        ];
        let mut whole = "mail a@example.com now".to_owned();
        let r = rule("patterns", "redact", "enforce", json!({"patterns": ["email"]}));
        let v = check_answer(
            &[r],
            Answer { text: &mut whole, calls: &mut vec![], steps: &mut steps, raw: &mut None },
        );
        assert_eq!(v.findings[0].outcome, "redacted");
        assert_eq!((whole.as_str(), steps.len()), ("mail [EMAIL] now", 2));
        assert_eq!(steps[0].text, whole);
        assert_eq!(steps[1].tool.as_ref().unwrap().arguments, r#"{"to":"[EMAIL]"}"#);
    }

    #[test]
    fn native_events_are_joined_by_block_and_signed_thinking_blocks() {
        let delta = |index: u64, kind: &str, field: &str, t: &str| StreamEvent {
            raw: Some(json!({"type": "content_block_delta", "index": index,
                             "delta": {"type": kind, field: t}})),
            ..StreamEvent::default()
        };
        let r = || [rule("patterns", "redact", "enforce", json!({"patterns": ["email"]}))];
        let run = |mut steps: Vec<StreamEvent>| {
            let answer = Answer {
                text: &mut String::new(),
                calls: &mut vec![],
                steps: &mut steps,
                raw: &mut None,
            };
            (check_answer(&r(), answer), steps)
        };
        let (v, steps) = run(vec![
            delta(0, "text_delta", "text", "a@exam"),
            delta(1, "input_json_delta", "partial_json", r#"{"id":"#),
            delta(0, "text_delta", "text", "ple.com"),
            delta(1, "input_json_delta", "partial_json", r#""b@example.com"}"#),
        ]);
        assert!(v.refusal.is_none() && steps.len() == 2);
        assert_eq!(steps[0].raw.as_ref().unwrap()["delta"]["text"], "[EMAIL]");
        assert_eq!(steps[1].raw.as_ref().unwrap()["delta"]["partial_json"], r#"{"id":"[EMAIL]"}"#);
        let (v, _) = run(vec![delta(0, "thinking_delta", "thinking", "a@example.com")]);
        assert_eq!(v.findings[0].outcome, "blocked");
    }

    #[test]
    fn teams_share_the_compiled_patterns() {
        for name in PATTERNS {
            assert!(Arc::ptr_eq(&pattern(name).unwrap().1, &pattern(name).unwrap().1), "{name}");
        }
        assert!(pattern("other").is_none());
    }

    #[test]
    fn tools_and_content() {
        let mut body = ChatRequest {
            tools: vec![
                json!({"function": {"name": "search"}}),
                json!({"function": {"name": "rm"}}),
            ],
            ..ChatRequest::default()
        };
        let tools = rule("tools", "block", "enforce", json!({"allowed": ["search"]}));
        let v = check_request(&[tools], &mut body, &mut []);
        assert_eq!(v.findings[0].record["found"], json!({"tools_not_allowed": 1}));
        let content = json!({"max_characters": 5, "links": false});
        let content = rule("content", "block", "enforce", content);
        let v = check_request(
            &[content],
            &mut ChatRequest::default(),
            &mut ["see https://example.com".to_owned()],
        );
        assert_eq!(v.findings[0].record["found"], json!({"characters": 23, "links": 1}));
    }
}
