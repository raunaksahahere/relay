//! Usage from another tool's export, for totals that are kept apart from what Relay charged.
//!
//! Reads one file that the user names, never looks for any. Only the columns below leave this
//! machine, so an export that also holds prompts gives away none of them.

use std::collections::BTreeSet;
use std::fs::File;
use std::io::{Read, Take};
use std::path::Path;

use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};

use crate::account::Account;
use crate::out::{self, Error, Exit, Result, text};

const MOST_BYTES: u64 = 50_000_000;
const AT_ONCE: usize = 2000;
/// A column of ours, and what else exports call it. The second names are Relay's own export.
const COLUMNS: [(&str, &[&str]); 7] = [
    ("id", &["request_id"]),
    ("time", &["created_at", "timestamp"]),
    ("provider", &[]),
    ("model", &[]),
    ("input_tokens", &[]),
    ("output_tokens", &[]),
    ("cost_usd", &[]),
];

fn invalid(message: String) -> Error {
    let fix = "See docs/guides/imported-usage.md for the format. Nothing was sent.";
    Error::new(Exit::Failed, "file_invalid", message, fix)
}

fn ours(name: &str) -> Option<&'static str> {
    let name = name.trim();
    COLUMNS.iter().find(|(n, other)| *n == name || other.contains(&name)).map(|(n, _)| *n)
}

/// One line as the server takes it.
fn record(line: usize, given: impl Iterator<Item = (&'static str, String)>) -> Result<Value> {
    let mut out = Map::new();
    for (name, value) in given {
        let value = value.trim();
        if value.is_empty() {
            continue;
        }
        let value = if name.ends_with("_tokens") {
            let n: u64 = value
                .parse()
                .map_err(|_| invalid(format!("line {line}: {name} is not a whole number")))?;
            json!(n)
        } else {
            json!(value)
        };
        if out.insert(name.into(), value).is_some() {
            return Err(invalid(format!("line {line}: {name} is there twice")));
        }
    }
    let missing = COLUMNS.iter().map(|c| c.0).find(|n| *n != "cost_usd" && !out.contains_key(*n));
    match missing {
        Some(name) => Err(invalid(format!("line {line}: {name} is missing"))),
        None => Ok(Value::Object(out)),
    }
}

/// The records, and the names of columns that were left out.
fn read(content: &str, jsonl: bool) -> Result<(Vec<Value>, BTreeSet<String>)> {
    let (mut records, mut ignored) = (vec![], BTreeSet::new());
    if jsonl {
        for (i, line) in content.lines().enumerate().filter(|(_, l)| !l.trim().is_empty()) {
            // Without the content of the line: it may hold anything.
            let found: Map<String, Value> = serde_json::from_str(line)
                .map_err(|_| invalid(format!("line {}: not a JSON object", i + 1)))?;
            let mut known = vec![];
            for (name, value) in &found {
                match (ours(name), value) {
                    (None, _) => drop(ignored.insert(name.clone())),
                    (Some(_), Value::Null) => {}
                    (Some(ours), Value::String(s)) => known.push((ours, s.clone())),
                    (Some(ours), Value::Number(n)) => known.push((ours, n.to_string())),
                    (Some(ours), _) => {
                        return Err(invalid(format!("line {}: {ours} is not a value", i + 1)));
                    }
                }
            }
            records.push(record(i + 1, known.into_iter())?);
        }
    } else {
        let mut table = csv::Reader::from_reader(content.as_bytes());
        let broken = |e: csv::Error| {
            let line = e.position().map_or(1, csv::Position::line);
            invalid(format!("line {line}: not valid CSV"))
        };
        let head = table.headers().map_err(broken)?.clone();
        ignored.extend(head.iter().filter(|n| ours(n).is_none()).map(str::to_string));
        for row in table.records() {
            let row = row.map_err(broken)?;
            let line = row.position().map_or(0, csv::Position::line) as usize;
            let cells = head.iter().zip(row.iter());
            let known = cells.filter_map(|(name, value)| Some((ours(name)?, value.to_string())));
            records.push(record(line, known)?);
        }
    }
    if records.is_empty() {
        return Err(invalid("the file has no records".into()));
    }
    Ok((records, ignored))
}

pub fn import(account: &Account, path: &Path, source: &str, dry_run: bool) -> Result<()> {
    let name = path.file_name().map(|n| n.to_string_lossy().into_owned()).unwrap_or_default();
    let mut content = String::new();
    let mut file: Take<File> = File::open(path)
        .map_err(|e| invalid(format!("cannot read {}: {e}", path.display())))?
        .take(MOST_BYTES + 1);
    file.read_to_string(&mut content).map_err(|e| invalid(format!("cannot read {name}: {e}")))?;
    if content.len() as u64 > MOST_BYTES {
        return Err(invalid(format!("{name} is larger than {MOST_BYTES} bytes")));
    }
    let jsonl = path.extension().is_some_and(|e| e == "jsonl" || e == "ndjson");
    let (records, ignored) = read(content.trim_start_matches('\u{feff}'), jsonl)?;
    let digest: String = Sha256::digest(&content).iter().map(|b| format!("{b:02x}")).collect();

    let client = account.client()?;
    let (mut added, mut duplicates) = (0, 0);
    for part in records.chunks(AT_ONCE) {
        let body = json!({
            "source": source, "file_name": name, "file_sha256": digest, "dry_run": dry_run,
            "records": part,
        });
        let done =
            client.call("POST", "/api/client/imported-usage", Some(&body)).map_err(|mut e| {
                if added > 0 && !dry_run {
                    e.message = format!("{} ({added} records were added before that)", e.message);
                    e.fix = "Import the file again. What is there already is skipped.".into();
                }
                e
            })?;
        added += done["added"].as_u64().unwrap_or(0);
        duplicates += done["duplicates"].as_u64().unwrap_or(0);
    }
    let value = json!({
        "file": name, "source": source, "records": records.len(), "added": added,
        "duplicates": duplicates, "ignored_columns": ignored, "dry_run": dry_run,
    });
    out::result(&value, || {
        let mut lines = vec![format!(
            "{} of {} records from {name} {}, {duplicates} are there already.",
            added,
            records.len(),
            if dry_run { "are new" } else { "were added" }
        )];
        if !ignored.is_empty() {
            let names: Vec<String> = ignored.iter().map(|n| text(&json!(n))).collect();
            lines.push(format!("Not read and not sent: {}", names.join(", ")));
        }
        lines.push(if dry_run {
            "Nothing was changed. Leave out --dry-run to add them.".into()
        } else {
            "They are shown under Analytics, apart from what Relay charged.".into()
        });
        lines.join("\n")
    });
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_known_columns_are_kept() {
        let csv = "id,created_at,model,provider,input_tokens,output_tokens,cost_usd,prompt\n\
                   1,2026-12-01T00:00:00Z,m,p,5,6,0.5,SECRET\n2,2026-12-01T00:00:00Z,m,p,5,6,,\n";
        let (found, ignored) = read(csv, false).unwrap();
        assert_eq!(found.len(), 2);
        assert_eq!(found[0]["time"], "2026-12-01T00:00:00Z");
        assert_eq!(found[0]["cost_usd"], "0.5");
        assert_eq!(found[1].get("cost_usd"), None);
        assert_eq!(ignored.into_iter().collect::<Vec<_>>(), ["prompt"]);
        assert!(!format!("{found:?}").contains("SECRET"));

        let line = r#"{"id":"1","timestamp":"t","model":"m","provider":"p","input_tokens":5,"output_tokens":6,"text":"SECRET"}"#;
        let (found, _) = read(line, true).unwrap();
        assert!(!format!("{found:?}").contains("SECRET"));
    }

    #[test]
    fn mistakes_name_the_line_and_never_its_content() {
        let head = "id,time,model,provider,input_tokens,output_tokens\n";
        for (text, jsonl, wanted) in [
            (format!("{head}1,t,m,p,SECRET,6\n"), false, "line 2: input_tokens is not"),
            (format!("{head}1,t,,p,5,6\n"), false, "line 2: model is missing"),
            (head.to_string(), false, "no records"),
            ("SECRET".into(), true, "line 1: not a JSON object"),
        ] {
            let error = read(&text, jsonl).unwrap_err().message;
            assert!(error.contains(wanted) && !error.contains("SECRET"), "{error}");
        }
    }
}
