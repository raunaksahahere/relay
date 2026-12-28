//! Integer money (one unit is a microdollar) and token estimates.

use crate::providers::Usage;

const MICRO: i128 = 1_000_000;
/// No provider that charges for cache writes caches a prompt shorter than this.
const SHORTEST_CACHED: i64 = 1024;

/// Microdollars per million tokens.
#[derive(Clone, Copy, Debug)]
pub struct Price {
    pub version: i32,
    pub input_micro: i64,
    pub output_micro: i64,
    pub long_context_threshold: Option<i32>,
    pub long_input_micro: Option<i64>,
    pub long_output_micro: Option<i64>,
    pub cached_micro: Option<i64>,
    /// What writing input to the provider's cache costs, as a percentage of the input price.
    pub cache_write_percent: i64,
    /// An upper bound entered by an administrator, so charges based on it are estimates.
    pub is_maximum: bool,
}

impl Price {
    /// The most these tokens can cost, in microdollars. A provider may write the whole prompt to
    /// its cache.
    pub fn cost(&self, input_tokens: i64, output_tokens: i64) -> i64 {
        let written = if input_tokens >= SHORTEST_CACHED { input_tokens } else { 0 };
        self.exact(&Usage {
            input_tokens,
            output_tokens,
            cache_write_tokens: written,
            ..Usage::default()
        })
    }

    /// What an answered call cost: the provider's own figure if it gave one.
    pub fn charge(&self, usage: &Usage) -> i64 {
        usage.reported_micro.unwrap_or_else(|| self.exact(usage))
    }

    /// Rounded up, so usage below one microdollar is never lost.
    fn exact(&self, usage: &Usage) -> i64 {
        let Usage { input_tokens, output_tokens, .. } = *usage;
        let (mut rate_in, mut rate_out) = (self.input_micro, self.output_micro);
        if self.long_context_threshold.is_some_and(|t| input_tokens > i64::from(t)) {
            rate_in = self.long_input_micro.unwrap_or(rate_in);
            rate_out = self.long_output_micro.unwrap_or(rate_out);
        }
        // No cached rate is known for long prompts, so those pay the full one.
        let rate_cached = self.cached_micro.filter(|_| rate_in == self.input_micro);
        let cached = usage.cached_tokens.clamp(0, input_tokens.max(0));
        let written = usage.cache_write_tokens.clamp(0, (input_tokens - cached).max(0));
        let total = i128::from(input_tokens - cached) * i128::from(rate_in)
            + i128::from(cached) * i128::from(rate_cached.unwrap_or(rate_in))
            + i128::from(output_tokens) * i128::from(rate_out);
        let surcharge =
            i128::from(written) * i128::from(rate_in) * i128::from(self.cache_write_percent - 100);
        let whole = 100 * MICRO;
        i64::try_from((100 * total + surcharge + whole - 1) / whole).unwrap_or(i64::MAX)
    }
}

/// An exact decimal string: 1234567 is "1.234567".
pub fn usd(micro: i64) -> String {
    let sign = if micro < 0 { "-" } else { "" };
    let value = micro.unsigned_abs();
    format!("{sign}{}.{:06}", value / 1_000_000, value % 1_000_000)
}

/// Two bytes per token over-counts ordinary text, the safe direction for reservations,
/// quotas and context checks. No tokenizer is bundled: every vendor uses a different one.
pub fn estimate_text(text: &str) -> i64 {
    text.len().div_ceil(2) as i64
}

pub fn estimate_messages<'a>(contents: impl Iterator<Item = &'a str>) -> i64 {
    contents.map(|c| estimate_text(c) + 8).sum::<i64>() + 8
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::Value;

    #[test]
    fn costs_match_python() {
        let cases: Vec<Value> =
            serde_json::from_str(include_str!("../tests/fixtures/money.json")).unwrap();
        for c in cases {
            let p = |i: usize| c["price"][i].as_i64();
            let price = Price {
                version: 1,
                input_micro: p(0).unwrap(),
                output_micro: p(1).unwrap(),
                long_context_threshold: p(2).map(|v| v as i32),
                long_input_micro: p(3),
                long_output_micro: p(4),
                cached_micro: None,
                cache_write_percent: 100,
                is_maximum: false,
            };
            let cost =
                price.cost(c["tokens"][0].as_i64().unwrap(), c["tokens"][1].as_i64().unwrap());
            assert_eq!(cost, c["cost"].as_i64().unwrap(), "{c}");
            assert_eq!(usd(cost), c["usd"].as_str().unwrap());
        }
    }

    #[test]
    fn cache_writes_cost_more() {
        // OpenAI's own example: 1,000 ordinary, 4,000 read and, at 125%, 7,000 written tokens.
        let price = Price {
            version: 1,
            input_micro: 1_000_000,
            output_micro: 5_000_000,
            long_context_threshold: Some(100_000),
            long_input_micro: Some(2_000_000),
            long_output_micro: None,
            cached_micro: Some(100_000),
            cache_write_percent: 125,
            is_maximum: false,
        };
        let usage = |input_tokens, cached_tokens, cache_write_tokens| Usage {
            input_tokens,
            cached_tokens,
            cache_write_tokens,
            ..Usage::default()
        };
        assert_eq!(price.charge(&usage(12_000, 4_000, 7_000)), 1_000 + 400 + 8_750);
        assert_eq!(price.charge(&usage(200_000, 0, 200_000)), 500_000); // of the long rate
        assert_eq!(price.charge(&usage(1_000, 600, 9_000)), 60 + 500); // never more than there was
        // What is reserved covers the worst case, and short prompts are never cached.
        assert_eq!(price.cost(12_000, 100), 15_000 + 500);
        assert_eq!(price.cost(1_023, 0), 1_023);
    }

    #[test]
    fn estimates_match_python() {
        let cases: Vec<Value> =
            serde_json::from_str(include_str!("../tests/fixtures/tokens.json")).unwrap();
        for c in cases {
            let texts = c["messages"].as_array().unwrap().iter().map(|m| m.as_str().unwrap());
            assert_eq!(estimate_messages(texts), c["estimate"].as_i64().unwrap());
        }
    }
}
