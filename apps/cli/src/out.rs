//! What the user sees: tables or JSON on stdout, progress on stderr, and errors with exit codes.

use std::io::{self, Write};
use std::sync::atomic::{AtomicBool, Ordering};

use serde_json::{Value, json};

static JSON: AtomicBool = AtomicBool::new(false);

pub fn use_json(on: bool) {
    JSON.store(on, Ordering::Relaxed);
}

pub fn is_json() -> bool {
    JSON.load(Ordering::Relaxed)
}

/// Exit codes are part of the interface, see docs/guides/cli.md. 2 is a mistake in the arguments.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[repr(u8)]
pub enum Exit {
    Failed = 1,
    Prerequisite = 3,
    SignedOut = 4,
    Unreachable = 5,
}

#[derive(Debug)]
pub struct Error {
    pub exit: Exit,
    pub code: String,
    pub message: String,
    pub fix: String,
}

pub type Result<T> = std::result::Result<T, Error>;

impl Error {
    pub fn new(exit: Exit, code: &str, message: impl Into<String>, fix: impl Into<String>) -> Self {
        Self { exit, code: code.into(), message: message.into(), fix: fix.into() }
    }

    pub fn failed(message: impl Into<String>) -> Self {
        Self::new(Exit::Failed, "failed", message, "")
    }

    pub fn report(&self) {
        if is_json() {
            let mut error = json!({"code": self.code, "message": self.message});
            if !self.fix.is_empty() {
                error["fix"] = json!(self.fix);
            }
            print(&json!({ "error": error }));
        } else {
            eprintln!("error: {}", clean(&self.message));
            if !self.fix.is_empty() {
                eprintln!("  {}", clean(&self.fix));
            }
        }
    }
}

impl From<io::Error> for Error {
    fn from(e: io::Error) -> Self {
        Self::failed(e.to_string())
    }
}

/// Text from a server must not control the terminal.
pub fn clean(text: &str) -> String {
    text.chars().map(|c| if c.is_control() && c != '\n' { ' ' } else { c }).collect()
}

/// A closed pipe (`relay models | head`) is not an error.
fn write(text: &str) {
    let mut out = io::stdout().lock();
    if writeln!(out, "{text}").and_then(|()| out.flush()).is_err() {
        std::process::exit(0);
    }
}

fn print(value: &Value) {
    write(&serde_json::to_string_pretty(value).unwrap_or_default());
}

/// The result of a command: `value` for programs, `human` for people.
pub fn result(value: &Value, human: impl FnOnce() -> String) {
    if is_json() { print(value) } else { write(clean(&human()).trim_end()) }
}

/// Progress. Never part of the result, so it goes to stderr in both modes.
pub fn note(text: impl AsRef<str>) {
    eprintln!("{}", clean(text.as_ref()));
}

pub fn table(head: &[&str], rows: &[Vec<String>]) -> String {
    let width = |i: usize| {
        rows.iter()
            .map(|r| r[i].chars().count())
            .chain([head[i].chars().count()])
            .max()
            .unwrap_or(0)
    };
    let widths: Vec<usize> = (0..head.len()).map(width).collect();
    let line = |cells: Vec<&str>| {
        let padded: Vec<String> = cells
            .iter()
            .zip(&widths)
            .map(|(cell, width)| format!("{cell}{}", " ".repeat(width - cell.chars().count())))
            .collect();
        padded.join("  ").trim_end().to_string()
    };
    let mut lines = vec![line(head.to_vec())];
    lines.extend(rows.iter().map(|r| line(r.iter().map(String::as_str).collect())));
    lines.join("\n")
}

/// Microdollars as dollars, without rounding anything away.
pub fn money(micro: &Value) -> String {
    let Some(micro) = micro.as_u64() else { return "-".into() };
    let (whole, rest) = (micro / 1_000_000, micro % 1_000_000);
    let digits = format!("{rest:06}");
    format!("${whole}.{}", if digits.ends_with("0000") { &digits[..2] } else { &digits })
}

/// A difference in money, with its sign.
pub fn difference(micro: &Value) -> String {
    let Some(micro) = micro.as_i64() else { return "-".into() };
    let sign = if micro < 0 { "-" } else { "+" };
    if micro == 0 {
        "$0.00".into()
    } else {
        format!("{sign}{}", money(&json!(micro.unsigned_abs())))
    }
}

/// A value of an answer as text; `-` when it is missing.
pub fn text(value: &Value) -> String {
    match value {
        Value::Null => "-".into(),
        Value::String(s) => s.clone(),
        Value::Bool(b) => if *b { "yes" } else { "no" }.into(),
        other => other.to_string(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn money_is_exact() {
        for (micro, shown) in
            [(0, "$0.00"), (1, "$0.000001"), (1_500_000, "$1.50"), (12_003_047, "$12.003047")]
        {
            assert_eq!(money(&json!(micro)), shown);
        }
        assert_eq!(money(&Value::Null), "-");
        assert_eq!(difference(&json!(-1_500_000)), "-$1.50");
        assert_eq!(difference(&json!(1)), "+$0.000001");
        assert_eq!(difference(&json!(0)), "$0.00");
    }

    #[test]
    fn server_text_cannot_control_the_terminal() {
        assert_eq!(clean("a\x1b[31mb\r\x07"), "a [31mb  ");
    }

    #[test]
    fn columns_line_up() {
        let rows = vec![vec!["é".into(), "1".into()], vec!["long".into(), "2".into()]];
        assert_eq!(table(&["A", "B"], &rows), "A     B\né     1\nlong  2");
    }
}
