//! Which past answer may stand in for a new one: the part that needs no Redis and no provider.
//!
//! A similarity score says that two questions are about the same thing, not that they ask the
//! same thing: "enable" and "disable" are close in every embedding. So a score only counts
//! between questions whose decisive words are the same: numbers, units, names, negations,
//! opposites, question words, and the terms an administrator protects. Whatever these rules
//! cannot judge is not eligible at all. They know English, so nothing else is.

use std::collections::HashSet;

use serde::{Deserialize, Serialize};
use uuid::Uuid;

/// More would let one lookup read megabytes.
pub const MOST_DIMENSIONS: usize = 1536;
const LONGEST_QUESTION: usize = 600;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Mode {
    Observe,
    Serve,
}

/// What an administrator allowed for one routing alias.
#[derive(Clone, Debug, sqlx::FromRow)]
pub struct Rules {
    pub id: Uuid,
    pub alias: String,
    pub mode: String,
    pub embedding_model_id: Uuid,
    /// `key`, `project` or `team`: who may be answered with whose answer.
    pub scope: String,
    pub threshold: f64,
    pub margin: f64,
    pub ttl_seconds: i32,
    pub max_entries: i32,
    pub deadline_ms: i32,
    /// Both questions have to name the same things, not only the same decisive words.
    pub same_subject: bool,
    #[sqlx(json)]
    pub protected_terms: Vec<String>,
}

impl Rules {
    pub fn mode(&self) -> Mode {
        if self.mode == "serve" { Mode::Serve } else { Mode::Observe }
    }
}

/// Words that change with the day they are asked on.
const TIMELY: &[&str] = &[
    "today",
    "tonight",
    "tomorrow",
    "yesterday",
    "now",
    "currently",
    "current",
    "latest",
    "recent",
    "recently",
    "newest",
    "upcoming",
    "soon",
    "ago",
    "nowadays",
    "live",
    "still",
    "yet",
    "this",
    "next",
    "last",
];
/// Words that make a question about the person who asks it.
const PERSONAL: &[&str] =
    &["my", "mine", "me", "myself", "our", "ours", "us", "his", "her", "hers", "their", "theirs"];
/// References to something that is not in the question.
const ELSEWHERE: &[&str] =
    &["above", "previous", "previously", "earlier", "again", "these", "those"];
/// Each line is one meaning. Words of different lines never stand in for each other.
const DECISIVE: &[&[&str]] = &[
    &["not", "no", "never", "without", "cannot", "neither", "nor", "none", "nothing"],
    &["except", "excluding", "besides", "unless"],
    &["only", "just", "solely"],
    &["allow", "permit", "approve", "accept", "grant"],
    &["deny", "forbid", "block", "reject", "prohibit", "refuse", "ban"],
    &["enable", "activate"],
    &["disable", "deactivate"],
    &["on"],
    &["off"],
    &["open"],
    &["close"],
    &["start", "begin"],
    &["stop", "end"],
    &["add"],
    &["remove", "delete"],
    &["create"],
    &["install"],
    &["uninstall"],
    &["increase", "raise"],
    &["decrease", "reduce", "lower"],
    &["upgrade"],
    &["downgrade"],
    &["buy", "purchase"],
    &["sell"],
    &["send"],
    &["receive"],
    &["import"],
    &["export"],
    &["upload"],
    &["download"],
    &["subscribe"],
    &["unsubscribe"],
    &["lock"],
    &["unlock"],
    &["cancel"],
    &["renew"],
    &["pause"],
    &["resume"],
    &["return"],
    &["exchange"],
    &["connect"],
    &["disconnect"],
    &["encrypt"],
    &["decrypt"],
    &["push"],
    &["pull"],
    &["join"],
    &["leave"],
    &["before"],
    &["after"],
    &["until"],
    &["since"],
    &["during"],
    &["from"],
    &["to", "into"],
    &["over", "above"],
    &["under", "below"],
    &["between"],
    &["more"],
    &["less", "fewer"],
    &["maximum", "max", "most", "highest", "largest"],
    &["minimum", "min", "least", "lowest", "smallest"],
    &["first"],
    &["second"],
    &["third"],
    &["with"],
    &["and"],
    &["or"],
    &["all", "every"],
    &["any"],
    &["free"],
    &["paid"],
    &["public"],
    &["private"],
    &["internal"],
    &["external"],
    &["new"],
    &["old"],
    &["online"],
    &["offline"],
    &["safe"],
    &["unsafe", "dangerous"],
    &["legal"],
    &["illegal"],
    &["domestic"],
    &["international"],
    &["personal"],
    &["business", "commercial"],
    &["basic"],
    &["standard"],
    &["pro"],
    &["premium"],
    &["enterprise"],
    &["student"],
    &["adult"],
    &["child"],
    &["when"],
    &["where"],
    &["who", "whom"],
    &["whose"],
    &["why"],
    &["which"],
    &["much", "price", "cost"],
    &["many"],
    &["long", "duration"],
    &["often"],
    &["far"],
    &["different", "difference"],
    &["same"],
    &["advantage", "benefit"],
    &["disadvantage", "drawback"],
    &["daily"],
    &["weekly"],
    &["monthly"],
    &["yearly", "annual", "annually"],
    &["morning"],
    &["evening"],
    &["weekend"],
    &["weekday"],
    &["north"],
    &["south"],
    &["east"],
    &["west"],
    &["left"],
    &["right"],
    &["hot"],
    &["cold"],
    // Units, months and days.
    &["ms", "millisecond"],
    &["s", "sec"],
    &["minute"],
    &["hour", "hr", "h"],
    &["day"],
    &["week"],
    &["month"],
    &["year"],
    &["percent"],
    &["dollar", "usd"],
    &["euro", "eur"],
    &["pound", "gbp"],
    &["yen", "jpy"],
    &["rupee", "inr"],
    &["cent"],
    &["kb"],
    &["mb"],
    &["gb"],
    &["tb"],
    &["mm"],
    &["cm"],
    &["m", "meter", "metre"],
    &["km", "kilometer", "kilometre"],
    &["mile"],
    &["inch"],
    &["foot", "feet", "ft"],
    &["g", "gram"],
    &["kg", "kilogram"],
    &["lb", "lbs"],
    &["ounce", "oz"],
    &["liter", "litre"],
    &["gallon"],
    &["celsius"],
    &["fahrenheit"],
    &["january", "jan"],
    &["february", "feb"],
    &["march"],
    &["april", "apr"],
    &["june", "jun"],
    &["july", "jul"],
    &["august", "aug"],
    &["september", "sep"],
    &["october", "oct"],
    &["november", "nov"],
    &["december", "dec"],
    &["monday"],
    &["tuesday"],
    &["wednesday"],
    &["thursday"],
    &["friday"],
    &["saturday"],
    &["sunday"],
    &["zero"],
    &["one", "once", "single"],
    &["two", "twice", "double"],
    &["three"],
    &["four"],
    &["five"],
    &["six"],
    &["seven"],
    &["eight"],
    &["nine"],
    &["ten"],
    &["eleven"],
    &["twelve"],
    &["twenty"],
    &["thirty"],
    &["fifty"],
    &["hundred"],
    &["thousand"],
    &["million"],
    &["billion"],
    &["half"],
    &["quarter"],
];
/// Capitalised because they come first, not because they are names.
const OPENERS: &[&str] = &[
    "a",
    "about",
    "an",
    "are",
    "can",
    "could",
    "define",
    "describe",
    "did",
    "do",
    "does",
    "explain",
    "for",
    "give",
    "has",
    "have",
    "how",
    "i",
    "if",
    "in",
    "is",
    "it",
    "list",
    "please",
    "shall",
    "should",
    "show",
    "summarize",
    "tell",
    "that",
    "the",
    "there",
    "was",
    "were",
    "what",
    "will",
    "would",
    "you",
    "your",
    "we",
];

/// Says how something is asked and not what about. Short on purpose: "can" and "must", "is" and
/// "was", "get" and "need", "by" and "for" all change the answer.
const FILLER: &[&str] = &[
    "a", "an", "the", "is", "are", "be", "do", "does", "i", "you", "your", "we", "of", "what",
    "please", "tell", "explain", "describe", "define", "meaning", "mean", "about",
];

/// A question that opens with one of these wants a yes or a no.
const WHETHER: &[&str] = &[
    "is", "are", "was", "were", "do", "does", "did", "can", "could", "will", "would", "should",
    "shall", "may", "might", "must", "has", "have", "had",
];

/// "In Linux, how do I list files?" is "How do I list files in Linux?".
const FRONTED: &[&str] = &[
    "after", "at", "before", "during", "for", "from", "if", "in", "on", "to", "when", "with",
    "without",
];

/// A word without the ending of a plural. "Trained" and "training" stay what they are.
fn stem(word: &str) -> &str {
    for end in ["es", "s"] {
        if let Some(short) = word.strip_suffix(end).filter(|w| w.len() > 3 && !w.ends_with('s')) {
            return short.strip_suffix('e').unwrap_or(short);
        }
    }
    word.strip_suffix('e').filter(|w| w.len() > 3).unwrap_or(word)
}

/// "What is the process for resetting" is "How do I reset".
fn how_to<'a>(words: &mut Vec<&'a str>) {
    let ["what", "is" | "are", "the", "process" | "steps" | "way", "to" | "for" | "of", verb, ..] =
        words[..]
    else {
        return;
    };
    let gerund = words[4] != "to";
    let bare: Option<&'a str> = match verb.strip_suffix("ing") {
        Some(short) if gerund && short.len() > 2 => {
            let b = short.as_bytes();
            let doubled = b[b.len() - 1] == b[b.len() - 2];
            Some(if doubled { &short[..short.len() - 1] } else { short })
        }
        _ => (!gerund).then_some(verb),
    };
    if let Some(verb) = bare {
        words.splice(..6, ["how", verb]);
    }
}

/// What a question is about, in order: "Can a cat scare a dog?" and "Can a dog scare a cat?" have
/// the same words, and an embedding finds them all but identical.
pub fn subject(question: &str) -> Vec<String> {
    let lower = question.to_ascii_lowercase();
    let split = |c: char| !c.is_ascii_alphanumeric();
    let mut words: Vec<&str> = lower.split(split).filter(|w| !w.is_empty()).collect();
    if let Some((front, rest)) = lower.split_once(',')
        && !rest.contains(',')
        && words.first().is_some_and(|w| FRONTED.contains(w))
    {
        words = rest.split(split).chain(front.split(split)).filter(|w| !w.is_empty()).collect();
    }
    how_to(&mut words);
    let mut found = vec![];
    // "Can you explain" is a request, not a question about what somebody can do.
    let polite = matches!(
        words[..],
        [
            "can" | "could" | "would" | "will",
            "you",
            "please" | "tell" | "explain" | "describe" | "define",
            ..
        ]
    );
    if polite {
        words.drain(..2);
    } else if words.first().is_some_and(|w| WHETHER.contains(w)) {
        found.push("about:whether".to_owned());
    }
    for (i, word) in words.iter().enumerate() {
        let after_how = i > 0 && words[i - 1] == "how";
        let word = match *word {
            "can" | "could" if after_how => continue, // "How can I" is "How do I"
            // "What does a chef do?" is not "What is a chef?".
            "do" if i > 0 && i + 1 == words.len() => "do",
            w if FILLER.contains(&w) => continue,
            "was" | "were" | "did" | "had" => "past",
            "has" => "have",
            w => class(w).unwrap_or(stem(w)),
        };
        found.push(format!("about:{word}"));
    }
    found
}

/// Why a question may not take part, in a word that is safe to store.
pub type Reason = &'static str;

/// `cancellations` and `cancel` are not told apart by the lists above, `days` and `day` are.
fn singular(word: &str) -> &str {
    if word.len() > 3 && !word.ends_with("ss") {
        word.strip_suffix('s').unwrap_or(word)
    } else {
        word
    }
}

fn class(word: &str) -> Option<&'static str> {
    let forms = [word, singular(word)];
    let stem = |suffix: &str| word.strip_suffix(suffix).filter(|w| w.len() > 2);
    let more: Vec<String> = ["ed", "ing", "d", "es"]
        .iter()
        .filter_map(|s| stem(s))
        .flat_map(|w| [w.to_owned(), format!("{w}e")])
        .collect();
    let known = |w: &str| DECISIVE.iter().find(|line| line.contains(&w)).map(|line| line[0]);
    forms.iter().find_map(|w| known(w)).or_else(|| more.iter().find_map(|w| known(w)))
}

/// The decisive words of a question, in order, or why it cannot be judged.
///
/// In order, because "from MySQL to Postgres" and "from Postgres to MySQL" have the same words.
pub fn features(question: &str, protected: &[String]) -> Result<Vec<String>, Reason> {
    let text = question.trim();
    if text.is_empty() {
        return Err("empty");
    }
    if text.len() > LONGEST_QUESTION {
        return Err("too_long");
    }
    if !text.is_ascii() || text.bytes().any(|b| b.is_ascii_control()) {
        return Err("language");
    }
    let mut found = vec![];
    let lower = text.to_ascii_lowercase();
    if lower.contains("://")
        || lower.contains('@')
        || text.contains(['`', '{', '}', '<', '>', '\\'])
    {
        return Err("not_plain_text");
    }
    let mut digits = 0;
    let mut starts = true; // whether the next word opens a sentence
    for raw in text.split_whitespace() {
        let ends = raw.ends_with(['.', '?', '!', ':']);
        let word = raw.trim_matches(|c: char| !c.is_ascii_alphanumeric() && !"$%#+-".contains(c));
        let word = word.trim_end_matches(['-', '#']);
        let opens = std::mem::replace(&mut starts, ends);
        if word.is_empty() {
            continue;
        }
        if raw.contains(['"', '\u{27}']) && raw.starts_with(['"', '\u{27}']) {
            found.push("quoted".into());
        }
        let small = word.to_ascii_lowercase();
        let small = small.strip_suffix("'s").unwrap_or(&small);
        if TIMELY.contains(&small) {
            return Err("time_dependent");
        }
        if PERSONAL.contains(&small) {
            return Err("personal");
        }
        if ELSEWHERE.contains(&small) && small != "above" {
            return Err("refers_elsewhere");
        }
        digits += word.bytes().filter(u8::is_ascii_digit).count();
        if small.contains("n't") {
            found.push("not".into());
        }
        // "2FA", "v3.1", "$20", "10%", "GPT-4", "user_id", "C++"
        let marked = word.bytes().any(|b| b.is_ascii_digit() || b"$%#+_/".contains(&b));
        let inner = word.bytes().skip(1).any(|b| b.is_ascii_uppercase());
        let name = word.starts_with(|c: char| c.is_ascii_uppercase())
            && !(opens && (OPENERS.contains(&small) || class(small).is_some()))
            && small != "i";
        if marked || inner {
            found.push(small.replace(',', ""));
        } else if let Some(class) = class(small) {
            found.push(class.into());
        } else if name {
            found.push(small.to_owned());
        } else if small.contains('-') {
            // The parts of "non-refundable" and "opt-out" may turn a meaning around.
            found.push(small.to_owned());
        } else if ["un", "non", "dis", "in", "im", "ir"].iter().any(|p| small.starts_with(p))
            && small.len() > 6
        {
            // May be an opposite ("unavailable") or not ("interest"). Either way it has to agree.
            found.push(singular(small).to_owned());
        }
    }
    if digits >= 9 {
        return Err("may_identify_someone"); // a telephone, card or account number
    }
    let whole = format!(" {} ", lower.replace(|c: char| !c.is_ascii_alphanumeric(), " "));
    for term in protected {
        let term = term.to_ascii_lowercase().replace(|c: char| !c.is_ascii_alphanumeric(), " ");
        if !term.trim().is_empty() && whole.contains(&format!(" {} ", term.trim())) {
            found.push(format!("term:{}", term.trim()));
        }
    }
    Ok(found)
}

/// Length one, or nothing if it cannot be compared.
pub fn normalized(vector: &[f64]) -> Option<Vec<f32>> {
    if vector.is_empty() || vector.len() > MOST_DIMENSIONS {
        return None;
    }
    let length = vector.iter().map(|v| v * v).sum::<f64>().sqrt();
    (length.is_finite() && length > 1e-9)
        .then(|| vector.iter().map(|v| (v / length) as f32).collect())
}

pub fn packed(vector: &[f32]) -> Vec<u8> {
    vector.iter().flat_map(|v| v.to_le_bytes()).collect()
}

/// What is kept of a question: where it points and a keyed digest of its decisive words.
#[derive(Clone, Debug, PartialEq)]
pub struct Entry {
    pub id: String,
    pub guard: [u8; 16],
    pub answer: [u8; 16],
    pub expires_ms: i64,
    pub vector: Vec<u8>,
}

const HEAD: usize = 16 + 16 + 8;

impl Entry {
    pub fn pack(&self) -> Vec<u8> {
        let mut out = Vec::with_capacity(HEAD + self.vector.len());
        out.extend_from_slice(&self.guard);
        out.extend_from_slice(&self.answer);
        out.extend_from_slice(&self.expires_ms.to_le_bytes());
        out.extend_from_slice(&self.vector);
        out
    }

    pub fn unpack(id: String, raw: &[u8]) -> Option<Self> {
        let (head, vector) = raw.split_at_checked(HEAD)?;
        Some(Self {
            id,
            guard: head[..16].try_into().ok()?,
            answer: head[16..32].try_into().ok()?,
            expires_ms: i64::from_le_bytes(head[32..].try_into().ok()?),
            vector: vector.to_vec(),
        })
    }

    /// Both are of length one, so the product is the cosine.
    fn similarity(&self, to: &[f32]) -> Option<f64> {
        if self.vector.len() != to.len() * 4 {
            return None;
        }
        let own = self.vector.as_chunks::<4>().0.iter().map(|b| f32::from_le_bytes(*b));
        let sum: f64 = own.zip(to).map(|(a, b)| f64::from(a) * f64::from(*b)).sum();
        sum.is_finite().then(|| sum.clamp(-1.0, 1.0))
    }
}

#[derive(Clone, Debug, PartialEq)]
pub enum Found {
    /// An answer to what is, as far as can be told, the same question.
    Match {
        id: String,
        similarity: f64,
    },
    /// Close enough, but something decisive differs or two answers compete.
    Abstain {
        reason: Reason,
        similarity: f64,
    },
    Miss {
        reason: Reason,
        similarity: Option<f64>,
    },
}

/// Compares with every entry of one partition. The order of the entries does not matter.
pub fn pick(
    entries: &[Entry],
    question: &[f32],
    guard: &[u8; 16],
    threshold: f64,
    margin: f64,
    now_ms: i64,
) -> Found {
    let mut scored: Vec<(f64, &Entry)> = entries
        .iter()
        .filter(|e| e.expires_ms > now_ms)
        .filter_map(|e| Some((e.similarity(question)?, e)))
        .collect();
    scored.sort_by(|a, b| b.0.total_cmp(&a.0).then_with(|| a.1.id.cmp(&b.1.id)));
    let Some(&(closest, _)) = scored.first() else {
        return Found::Miss { reason: "nothing_stored", similarity: None };
    };
    if closest < threshold {
        return Found::Miss { reason: "below_threshold", similarity: Some(closest) };
    }
    let mut same = scored.iter().filter(|(s, e)| *s >= threshold && e.guard == *guard);
    let Some((best, entry)) = same.next() else {
        return Found::Abstain { reason: "decisive_words_differ", similarity: closest };
    };
    if same.any(|(s, e)| e.answer != entry.answer && best - s < margin) {
        return Found::Abstain { reason: "ambiguous", similarity: *best };
    }
    Found::Match { id: entry.id.clone(), similarity: *best }
}

/// Everything that is kept of an answer. The question is not.
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Kept {
    pub text: String,
    pub provider: String,
    pub model: String,
    pub model_id: Uuid,
    pub input_tokens: i64,
    pub output_tokens: i64,
    pub cost_micro: i64,
}

/// The same words in another order or dress. A weak sign of agreement, and named as such.
pub fn alike(a: &str, b: &str) -> bool {
    let words = |t: &str| -> HashSet<String> {
        t.split(|c: char| !c.is_alphanumeric())
            .filter(|w| !w.is_empty())
            .map(str::to_lowercase)
            .collect()
    };
    words(a) == words(b)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn same(a: &str, b: &str) -> bool {
        let terms = ["Austria".to_owned(), "australia".into()];
        matches!((features(a, &terms), features(b, &terms)), (Ok(a), Ok(b)) if a == b)
    }

    #[test]
    fn decisive_words_have_to_agree() {
        for (a, b) in [
            ("How can I get a refund?", "How can I not get a refund?"),
            ("How do I enable 2FA?", "How do I disable 2FA?"),
            ("Is 10 GB included?", "Is 100 GB included?"),
            ("Is the shop open on 24 December?", "Is the shop open on 31 December?"),
            ("Does a session last 30 seconds?", "Does a session last 30 minutes?"),
            ("What is the capital of Austria?", "What is the capital of Australia?"),
            ("what is the capital of austria", "what is the capital of australia"),
            (
                "How do I migrate from MySQL to Postgres?",
                "How do I migrate from Postgres to MySQL?",
            ),
            ("What changed in v2.1?", "What changed in v3.1?"),
            ("What does the basic plan include?", "What does the pro plan include?"),
            ("Is shipping free?", "Isn't shipping free?"),
            ("When do refunds arrive?", "How do refunds arrive?"),
            ("Is the item refundable?", "Is the item non-refundable?"),
            ("Can I pay in $20 steps?", "Can I pay in $50 steps?"),
            ("Are guests allowed?", "Are guests denied?"),
        ] {
            assert!(!same(a, b), "{a} / {b}: {:?} {:?}", features(a, &[]), features(b, &[]));
        }
        for (a, b) in [
            ("How do I get a refund?", "What is the process for a refund?"),
            ("How long does delivery take?", "What is the duration of delivery?"),
            ("Do you ship to Canada?", "Is shipping to Canada possible?"),
            ("Which cards do you accept?", "Which cards are accepted?"),
        ] {
            assert!(same(a, b), "{a} / {b}: {:?} {:?}", features(a, &[]), features(b, &[]));
        }
    }

    #[test]
    fn the_subject_keeps_what_changes_an_answer() {
        for (a, b) in [
            ("Can a cat scare a dog?", "Can a dog scare a cat?"),
            ("Is a square a rectangle?", "Is a rectangle a square?"),
            ("Can I drink water during a fast?", "Should I drink water during a fast?"),
            ("Is the bridge closed?", "Was the bridge closed?"),
            ("Do toddlers get naps?", "Do toddlers need naps?"),
            ("What is a loan?", "How do I get a loan?"),
            ("Is there a dress code?", "What is the dress code?"),
            ("What is a chef?", "What does a chef do?"),
            ("Who is training?", "Who is trained?"),
            ("Are the letters by children?", "Are the letters for children?"),
            ("If dogs bark, do cats run?", "If cats run, do dogs bark?"),
            ("Can you drink seawater?", "Would you drink seawater?"),
        ] {
            assert_ne!(subject(a), subject(b), "{a} / {b}");
        }
        for (a, b) in [
            ("How can I reset a password?", "What is the process for resetting a password?"),
            ("What are the steps to return an order?", "How do I return an order?"),
            ("In Linux, how do I list files?", "How do I list files in Linux?"),
            ("If a tooth breaks, what should I do?", "What should I do if a tooth breaks?"),
            ("Can you explain gravity?", "What is gravity?"),
            ("How does a windmill work?", "How do windmills work?"),
        ] {
            assert_eq!(subject(a), subject(b), "{a} / {b}");
        }
        assert_eq!(subject("What is the way to"), ["about:way", "about:to"]);
    }

    #[test]
    fn what_cannot_be_judged_is_not_eligible() {
        for (text, reason) in [
            ("What is the weather today?", "time_dependent"),
            ("What is my balance?", "personal"),
            ("Was kostet das für Gäste?", "language"),
            ("Mail it to a@example.com", "not_plain_text"),
            ("Who has the number 0123456789?", "may_identify_someone"),
            ("Explain the previous answer", "refers_elsewhere"),
            ("  ", "empty"),
        ] {
            assert_eq!(features(text, &[]), Err(reason), "{text}");
        }
        assert_eq!(features(&"word ".repeat(200), &[]), Err("too_long"));
    }

    fn entry(id: &str, guard: u8, answer: u8, vector: &[f64]) -> Entry {
        Entry {
            id: id.into(),
            guard: [guard; 16],
            answer: [answer; 16],
            expires_ms: 100,
            vector: packed(&normalized(vector).unwrap()),
        }
    }

    #[test]
    fn a_match_needs_the_score_the_words_and_no_rival() {
        let q = normalized(&[1.0, 0.0]).unwrap();
        let look = |entries: &[Entry], now| pick(entries, &q, &[1; 16], 0.9, 0.02, now);
        let near = entry("a", 1, 1, &[1.0, 0.1]);
        assert!(
            matches!(look(std::slice::from_ref(&near), 0), Found::Match { ref id, .. } if id == "a")
        );
        assert!(matches!(
            look(std::slice::from_ref(&near), 100),
            Found::Miss { reason: "nothing_stored", .. }
        ));
        assert!(matches!(
            look(&[entry("b", 1, 1, &[0.0, 1.0])], 0),
            Found::Miss { reason: "below_threshold", .. }
        ));
        assert!(matches!(
            look(&[entry("c", 2, 1, &[1.0, 0.0])], 0),
            Found::Abstain { reason: "decisive_words_differ", .. }
        ));
        // An unrelated neighbour with other words does not hide the right one.
        assert!(matches!(
            look(&[entry("c", 2, 9, &[1.0, 0.0]), near.clone()], 0),
            Found::Match { .. }
        ));
        let rival = entry("d", 1, 2, &[1.0, 0.11]);
        assert!(matches!(
            look(&[near.clone(), rival], 0),
            Found::Abstain { reason: "ambiguous", .. }
        ));
        let agrees = entry("e", 1, 1, &[1.0, 0.11]);
        assert!(matches!(look(&[near, agrees], 0), Found::Match { .. }));
        // Of another size: never compared.
        assert!(matches!(look(&[entry("f", 1, 1, &[1.0, 0.0, 0.0])], 0), Found::Miss { .. }));
    }

    #[test]
    fn unusable_vectors_are_refused() {
        for v in [vec![], vec![0.0, 0.0], vec![f64::NAN, 1.0], vec![f64::INFINITY], vec![1.0; 1537]]
        {
            assert_eq!(normalized(&v), None);
        }
        let e = entry("a", 1, 2, &[3.0, 4.0]);
        assert_eq!(Entry::unpack("a".into(), &e.pack()), Some(e));
        assert_eq!(Entry::unpack("a".into(), b"short"), None);
    }

    #[derive(Deserialize)]
    struct Pair {
        split: String,
        kind: String,
        same: bool,
        must_miss: bool,
        a: String,
        b: String,
    }

    #[derive(Default, Debug, PartialEq)]
    struct Score {
        hits: usize,
        false_hits: usize,
        abstained: usize,
        missed: usize,
        ineligible: usize,
    }

    /// Stores `a`, asks `b`, and says what would have happened.
    fn outcome(
        p: &Pair,
        embed: &dyn Fn(&str) -> Vec<f64>,
        threshold: f64,
        strict: bool,
    ) -> &'static str {
        let (Ok(mut a), Ok(mut b)) = (features(&p.a, &[]), features(&p.b, &[])) else {
            return "ineligible";
        };
        if strict {
            a.extend(subject(&p.a));
            b.extend(subject(&p.b));
        }
        let digest = |f: &[String]| -> [u8; 16] {
            use sha2::{Digest, Sha256};
            Sha256::digest(f.join("\0"))[..16].try_into().unwrap()
        };
        let (Some(va), Some(vb)) = (normalized(&embed(&p.a)), normalized(&embed(&p.b))) else {
            return "ineligible";
        };
        let stored = Entry {
            id: "a".into(),
            guard: digest(&a),
            answer: [0; 16],
            expires_ms: 1,
            vector: packed(&va),
        };
        match pick(&[stored], &vb, &digest(&b), threshold, 0.02, 0) {
            Found::Match { .. } => "hit",
            Found::Abstain { .. } => "abstain",
            Found::Miss { .. } => "miss",
        }
    }

    /// Labelled pairs under two embeddings that are no model: one counts words, the other
    /// finds everything alike, so that nothing but the rules stands between a question and a
    /// wrong answer. It says how the rules do, not how a real model would.
    ///
    /// `cargo test semantic_evaluation -- --nocapture` prints the table.
    #[test]
    fn semantic_evaluation() {
        let pairs: Vec<Pair> =
            serde_json::from_str(include_str!("../tests/fixtures/semantic.json")).unwrap();
        let words = |t: &str| crate::providers::mock::counted(t, 256);
        let blind = |_: &str| vec![1.0; 4];
        #[allow(clippy::type_complexity)]
        let embeddings: [(&str, &dyn Fn(&str) -> Vec<f64>); 2] =
            [("words", &words), ("all alike", &blind)];
        println!(
            "embedding  same subject  split        threshold  precision  recall  false  abstained  missed  not eligible"
        );
        for (name, embed, strict) in
            embeddings.into_iter().flat_map(|(n, e)| [(n, e, true), (n, e, false)])
        {
            for split in ["calibration", "held_out"] {
                for threshold in [0.8, 0.85, 0.9, 0.95, 0.99] {
                    let mut s = Score::default();
                    let of = pairs.iter().filter(|p| p.split == split);
                    for p in of.clone() {
                        match (outcome(p, embed, threshold, strict), p.same) {
                            ("hit", true) => s.hits += 1,
                            ("hit", false) => {
                                assert!(
                                    !p.must_miss && !strict,
                                    "{name} {threshold}: {} / {}",
                                    p.a,
                                    p.b
                                );
                                if threshold == 0.8 {
                                    println!("  wrong match ({}): {} / {}", p.kind, p.a, p.b);
                                }
                                s.false_hits += 1;
                            }
                            ("abstain", _) => s.abstained += 1,
                            ("miss", _) => s.missed += 1,
                            _ => s.ineligible += 1,
                        }
                    }
                    let same = of.filter(|p| p.same).count();
                    let share =
                        |a: usize, b: usize| if b == 0 { f64::NAN } else { a as f64 / b as f64 };
                    println!(
                        "{name:<10} {strict:<13} {split:<12} {threshold:<9}  {:<9.2}  {:<6.2}  {:<5}  {:<9}  {:<6}  {}",
                        share(s.hits, s.hits + s.false_hits),
                        share(s.hits, same),
                        s.false_hits,
                        s.abstained,
                        s.missed,
                        s.ineligible
                    );
                }
            }
        }
    }

    /// The same rules with the vectors of a real model, which the live test of the backend
    /// fetches through the gateway. `make test-live EMBED=...` runs both.
    #[test]
    #[ignore = "needs vectors of a real model"]
    fn semantic_quality() {
        use std::{collections::HashMap, env, fs};
        let vectors = env::var("RELAY_PAIR_VECTORS").expect("RELAY_PAIR_VECTORS names a file");
        let vectors: HashMap<String, Vec<f64>> =
            serde_json::from_str(&fs::read_to_string(vectors).unwrap()).unwrap();
        let first = include_str!("../../../benchmarks/semantic/pairs.txt").lines();
        let second = include_str!("../../../benchmarks/semantic/pairs-second.txt").lines();
        let pairs: Vec<Pair> = first
            .chain(second)
            .chain(include_str!("../../../benchmarks/semantic/pairs-third.txt").lines())
            .chain(include_str!("../../../benchmarks/semantic/pairs-fresh.txt").lines())
            .filter(|l| !l.is_empty() && !l.starts_with('#'))
            .map(|l| {
                let cell: Vec<&str> = l.split(" | ").map(str::trim).collect();
                let [split, kind, same, a, b] = cell[..] else { panic!("{l}") };
                Pair {
                    split: split.into(),
                    kind: kind.into(),
                    same: same == "same",
                    must_miss: same != "same",
                    a: a.into(),
                    b: b.into(),
                }
            })
            .collect();
        let embed = |t: &str| vectors[t].clone();
        let units: HashMap<&str, _> =
            vectors.iter().map(|(t, v)| (t.as_str(), normalized(v).unwrap())).collect();
        let near = |a: &str, b: &str| {
            units[a].iter().zip(&units[b]).map(|(x, y)| f64::from(x * y)).sum::<f64>()
        };
        let steps: Vec<f64> = (70..100).map(|n| f64::from(n) / 100.0).collect();
        let judge = |p: &Pair| {
            let of = |strict| -> Vec<_> {
                steps.iter().map(|t| outcome(p, &embed, *t, strict)).collect()
            };
            let why = |t: &str| features(t, &[]).err();
            serde_json::json!({
                "split": p.split, "kind": p.kind, "same": p.same, "a": p.a, "b": p.b,
                "similarity": near(&p.a, &p.b), "not_eligible": why(&p.a).or(why(&p.b)),
                "subject_required": of(true), "subject_free": of(false),
            })
        };
        let judged: Vec<_> = pairs.iter().map(judge).collect();
        // Every question against every other one of its split, as a full store would do. What
        // matches here without being labelled the same has to be looked at.
        let mut across = vec![];
        let mut compared = 0;
        for split in ["calibration", "held_out", "second", "third", "fresh"] {
            let of = || pairs.iter().filter(|p| p.split == split);
            let all: Vec<&str> = of().flat_map(|p| [p.a.as_str(), p.b.as_str()]).collect();
            for (i, a) in all.iter().enumerate() {
                for b in all.iter().skip(i + 1).filter(|b| *b != a) {
                    if of().any(|p| [&p.a, &p.b] == [*a, *b]) {
                        continue;
                    }
                    compared += 1;
                    if near(a, b) < 0.699 {
                        continue; // no rule answers below the least threshold asked about here
                    }
                    let p = Pair {
                        split: split.into(),
                        kind: "across".into(),
                        same: false,
                        must_miss: false,
                        a: (*a).into(),
                        b: (*b).into(),
                    };
                    for strict in [true, false] {
                        if outcome(&p, &embed, 0.7, strict) == "hit" {
                            across.push(serde_json::json!({
                                "a": a, "b": b, "similarity": near(a, b), "subject_required": strict,
                            }));
                        }
                    }
                }
            }
        }
        let report = serde_json::json!({
            "thresholds": steps, "pairs": judged, "across": {"compared": compared, "hits": across},
        });
        let out = env::var("RELAY_PAIR_REPORT").expect("RELAY_PAIR_REPORT names a file");
        fs::write(out, serde_json::to_string_pretty(&report).unwrap()).unwrap();
    }
}
