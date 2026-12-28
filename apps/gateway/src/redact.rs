//! Removes credentials and image data from anything that may be logged or shown to a user.

use std::{borrow::Cow, sync::LazyLock};

use regex::Regex;

static TOKENS: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"relay_sk_[A-Za-z0-9_\-]+|sk-[A-Za-z0-9_\-*]{6,}|(?i:bearer\s+[A-Za-z0-9._\-]+)")
        .expect("a valid pattern")
});
/// Providers may repeat what they were sent. No ordinary word is this long.
static DATA: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"data:[A-Za-z0-9.+/\-]*;base64,[A-Za-z0-9+/=_\-]*|[A-Za-z0-9+/=]{120,}")
        .expect("a valid pattern")
});
static URL_PASSWORD: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?i)(://[^:/\s]+:)[^@/\s]+@").expect("a valid pattern"));

pub fn redact(text: &str) -> String {
    let text = DATA.replace_all(text, "[data]");
    let text: Cow<str> = TOKENS.replace_all(&text, "[redacted]");
    URL_PASSWORD.replace_all(&text, "${1}[redacted]@").into_owned()
}

#[test]
fn matches_python() {
    let cases: Vec<serde_json::Value> =
        serde_json::from_str(include_str!("../tests/fixtures/redaction.json")).unwrap();
    for c in cases {
        assert_eq!(redact(c["in"].as_str().unwrap()), c["out"].as_str().unwrap());
    }
}
