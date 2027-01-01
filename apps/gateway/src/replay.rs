//! Replays the routing of past requests under two policies. Pure: it calls the functions that
//! decide live requests, on facts that were kept about each one, and reaches neither Redis nor a
//! provider. The same question has the same answer on every replica.

use std::{
    collections::{BTreeMap, HashMap, HashSet},
    sync::Arc,
};

use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use uuid::Uuid;

use crate::{
    error::RelayError,
    images::{Detail, Facts},
    messages::CacheUse,
    money::Price,
    providers::Usage,
    routing::{self, Candidate, Decision, Signal, Traits},
    snapshot::{Conditions, Model, Policy, Rule, TeamConfig, Weights},
};

pub const MOST_CASES: usize = 1000;

/// A policy as the dashboard sends it: one that may never have been saved.
#[derive(Clone, Deserialize)]
pub struct Draft {
    alias: String,
    strategy: String,
    rules: Vec<DraftRule>,
    weights: Weights,
    max_retries: i32,
    max_fallbacks: i32,
    local_only: bool,
}

#[derive(Clone, Deserialize)]
struct DraftRule {
    model_id: Uuid,
    weight: i32,
    #[serde(default)]
    conditions: Conditions,
}

impl Draft {
    /// The policy with this team's own models. A model of another team is one that is missing.
    pub fn resolve(self, config: &TeamConfig) -> Result<Policy, RelayError> {
        let find = |id| config.models.iter().find(|m| m.id == id).cloned();
        let missing = self.rules.iter().filter(|r| find(r.model_id).is_none()).count();
        if missing > 0 {
            let message = format!("{missing} model(s) no longer exist");
            return Err(RelayError::bad_request(message).param("policy.rules"));
        }
        let rules = (0..).zip(self.rules).filter_map(|(position, r)| {
            Some(Rule {
                model: find(r.model_id)?,
                position,
                weight: r.weight,
                conditions: Some(r.conditions),
            })
        });
        Ok(Policy {
            rules: rules.collect(),
            alias: self.alias,
            strategy: self.strategy,
            weights: self.weights,
            max_retries: self.max_retries,
            max_fallbacks: self.max_fallbacks,
            local_only: self.local_only,
            ..Policy::default()
        })
    }
}

/// What was kept about one request. What was not kept is left at its default, and whoever asks
/// has to say so.
#[derive(Deserialize, Default)]
#[serde(default, deny_unknown_fields)]
pub struct Case {
    id: Uuid,
    /// chat.completions, responses, messages or embeddings
    endpoint: String,
    input_tokens: i64,
    max_tokens: i64,
    stream: bool,
    custom_temperature: bool,
    has_stop: bool,
    tools: bool,
    forced_tool: bool,
    single_tool_call: bool,
    parallel_tools: bool,
    strict_tools: bool,
    strict_schema: bool,
    foreign_calls: bool,
    json_format: Option<String>,
    largest_input: Option<i64>,
    dimensions: Option<i64>,
    messages_only: Option<String>,
    /// short or long
    cache: Option<String>,
    effort: Option<String>,
    items_only: bool,
    /// Width, height and detail of each.
    images: Vec<(u32, u32, String)>,
    interleaved: bool,
    project: Option<String>,
    /// The request chose the strategy itself.
    strategy: Option<String>,
    signals: HashMap<String, Signal>,
    /// The tokens of the answer that was given, if there was one.
    usage: Option<Used>,
}

#[derive(Clone, Copy, Deserialize)]
#[serde(deny_unknown_fields)]
struct Used {
    input_tokens: i64,
    output_tokens: i64,
    cached_tokens: i64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Question {
    seed: String,
    baseline: Draft,
    candidate: Draft,
    /// Take these signals for every request instead of what each one saw.
    #[serde(default)]
    pub signals: Option<HashMap<String, Signal>>,
    /// Read the signals of this moment, and return them for the next question.
    #[serde(default)]
    pub read_signals: bool,
    /// Deployments (`openai`) or single models (`openai/gpt`) that are taken to be down.
    #[serde(default)]
    outages: HashSet<String>,
    /// By model, what its price becomes in percent.
    #[serde(default)]
    price_percent: HashMap<String, i64>,
    /// Also price answers that are this many percent shorter and longer.
    #[serde(default)]
    output_percent: Option<i64>,
    cases: Vec<Case>,
}

#[derive(Serialize)]
pub struct Choice {
    /// In the order in which they would be tried.
    ranked: Vec<String>,
    excluded: BTreeMap<String, (&'static str, String)>,
    fallbacks: usize,
    /// The recorded tokens at the first model's price. None without an answer to take them from.
    cost_micro: Option<i64>,
    /// The same for a shorter and a longer answer, if that was asked for.
    #[serde(skip_serializing_if = "Option::is_none")]
    cost_range_micro: Option<[i64; 2]>,
    /// The price is an upper bound.
    bound: bool,
    latency_ms: Option<f64>,
    samples: i64,
}

#[derive(Serialize)]
pub struct Outcome {
    id: Uuid,
    baseline: Choice,
    candidate: Choice,
}

#[derive(Serialize)]
pub struct Basis {
    version: i32,
    input_micro: i64,
    output_micro: i64,
    is_maximum: bool,
}

#[derive(Serialize)]
pub struct Answer {
    pub config_version: i32,
    prices: BTreeMap<String, Basis>,
    signals: Option<HashMap<String, Signal>>,
    results: Vec<Outcome>,
}

pub struct Replay {
    question: Question,
    baseline: Policy,
    candidate: Policy,
    local_only: bool,
    config_version: i32,
}

impl Replay {
    pub fn new(question: Question, config: &TeamConfig) -> Result<Self, RelayError> {
        if question.cases.len() > MOST_CASES {
            let message = format!("At most {MOST_CASES} requests at a time");
            return Err(RelayError::bad_request(message).param("cases"));
        }
        let mut changed = HashMap::new();
        let mut policy = |draft: &Draft| -> Result<Policy, RelayError> {
            let mut policy = draft.clone().resolve(config)?;
            for rule in &mut policy.rules {
                if let Some(percent) = question.price_percent.get(&rule.model.reference) {
                    let model = changed
                        .entry(rule.model.id)
                        .or_insert_with(|| Arc::new(repriced(&rule.model, *percent)));
                    rule.model = Arc::clone(model);
                }
            }
            Ok(policy)
        };
        let (baseline, candidate) = (policy(&question.baseline)?, policy(&question.candidate)?);
        Ok(Self {
            question,
            baseline,
            candidate,
            local_only: config.local_only,
            config_version: config.version,
        })
    }

    pub fn models(&self) -> Vec<Arc<Model>> {
        let mut found: Vec<_> = self.rules().map(|r| Arc::clone(&r.model)).collect();
        found.sort_by(|a, b| a.reference.cmp(&b.reference));
        found.dedup_by(|a, b| a.id == b.id);
        found
    }

    fn rules(&self) -> impl Iterator<Item = &Rule> {
        self.baseline.rules.iter().chain(&self.candidate.rules)
    }

    pub fn run(self, read: Option<HashMap<Arc<str>, Signal>>) -> Answer {
        let read: Option<HashMap<String, Signal>> =
            read.map(|found| found.into_iter().map(|(k, v)| (k.to_string(), v)).collect());
        let shared = read.as_ref().or(self.question.signals.as_ref());
        let results = self.question.cases.iter().map(|case| {
            let signals = self.signals(shared.unwrap_or(&case.signals));
            Outcome {
                id: case.id,
                baseline: self.decide(&self.baseline, case, &signals),
                candidate: self.decide(&self.candidate, case, &signals),
            }
        });
        let results = results.collect();
        let prices = self.rules().filter_map(|r| {
            let price = r.model.price?;
            let basis = Basis {
                version: price.version,
                input_micro: price.input_micro,
                output_micro: price.output_micro,
                is_maximum: price.is_maximum,
            };
            Some((r.model.reference.clone(), basis))
        });
        Answer {
            config_version: self.config_version,
            prices: prices.collect(),
            signals: read,
            results,
        }
    }

    fn down(&self, model: &Model) -> bool {
        let named = &self.question.outages;
        named.contains(&model.provider.slug) || named.contains(&model.reference)
    }

    fn signals(&self, from: &HashMap<String, Signal>) -> HashMap<Arc<str>, Signal> {
        let known = self.rules().map(|r| {
            let mut signal = from.get(&r.model.reference).cloned().unwrap_or_default();
            if self.down(&r.model) {
                signal.health = "down".into();
                signal.breaker = "closed".into();
            }
            (Arc::from(r.model.reference.as_str()), signal)
        });
        known.collect()
    }

    fn decide(&self, policy: &Policy, case: &Case, live: &HashMap<Arc<str>, Signal>) -> Choice {
        let mut policy = policy.clone();
        if let Some(own) = &case.strategy {
            policy.strategy.clone_from(own);
        }
        let images: Vec<_> = case.images.iter().map(facts).collect();
        let mut decision = routing::evaluate(policy, &case.traits(&images), live, self.local_only);
        let first = (decision.policy.strategy == "weighted_round_robin")
            .then(|| share(&self.question.seed, case.id, &decision))
            .flatten();
        routing::rank(&mut decision, first.as_deref());
        self.choice(&decision, case.usage)
    }

    fn choice(&self, decision: &Decision, usage: Option<Used>) -> Choice {
        let first = decision.ranked.first();
        let price = first.and_then(|c| c.model.price);
        let cost = |percent: i64| {
            price.zip(usage).map(|(p, used)| {
                let output = i128::from(used.output_tokens) * i128::from(percent.max(0));
                p.charge(&Usage {
                    input_tokens: used.input_tokens,
                    output_tokens: i64::try_from((output + 50) / 100).unwrap_or(i64::MAX),
                    cached_tokens: used.cached_tokens,
                    ..Usage::default()
                })
            })
        };
        let range = self.question.output_percent.and_then(|by| {
            let by = by.clamp(0, 100);
            Some([cost(100 - by)?, cost(100 + by)?])
        });
        let why = |c: &Candidate| {
            let detail = match c.excluded {
                Some("unhealthy") if self.down(&c.model) => "Taken to be down".to_owned(),
                _ => c.detail.clone(),
            };
            (c.model.reference.clone(), (c.excluded.unwrap_or_default(), detail))
        };
        let more = usize::try_from(decision.policy.max_fallbacks).unwrap_or(0);
        Choice {
            ranked: decision.ranked.iter().map(|c| c.model.reference.clone()).collect(),
            excluded: decision.excluded.iter().map(why).collect(),
            fallbacks: decision.ranked.len().saturating_sub(1).min(more),
            cost_micro: cost(100),
            cost_range_micro: range,
            bound: price.is_some_and(|p| p.is_maximum),
            latency_ms: first.and_then(|c| c.signal.latency_ms),
            samples: first.map_or(0, |c| c.signal.samples),
        }
    }
}

impl Case {
    fn traits<'a>(&'a self, images: &'a [Facts]) -> Traits<'a> {
        Traits {
            input_tokens: self.input_tokens,
            max_tokens: self.max_tokens,
            stream: self.stream,
            custom_temperature: self.custom_temperature,
            has_stop: self.has_stop,
            embedding: self.endpoint == "embeddings",
            tools: self.tools,
            forced_tool: self.forced_tool,
            single_tool_call: self.single_tool_call,
            parallel_tools: self.parallel_tools,
            strict_tools: self.strict_tools,
            strict_schema: self.strict_schema,
            foreign_calls: self.foreign_calls,
            json_format: json_format(self.json_format.as_deref()),
            largest_input: self.largest_input,
            dimensions: self.dimensions,
            responses: self.endpoint == "responses",
            messages: self.endpoint == "messages",
            messages_only: self.messages_only.as_deref(),
            cache: match self.cache.as_deref() {
                Some("short") => CacheUse::Short,
                Some("long") => CacheUse::Long,
                _ => CacheUse::None,
            },
            effort: self.effort.as_deref(),
            items_only: self.items_only,
            origin: None,
            mixed_origins: false,
            images,
            interleaved: self.interleaved,
            project: self.project.as_deref(),
        }
    }
}

pub fn json_format(name: Option<&str>) -> Option<&'static str> {
    match name {
        Some("json_object") => Some("json_object"),
        Some("json_schema") => Some("json_schema"),
        _ => None,
    }
}

fn facts((width, height, detail): &(u32, u32, String)) -> Facts {
    Facts {
        width: *width,
        height: *height,
        bytes: 0,
        media_type: "image/png",
        detail: Detail::parse(detail).unwrap_or_default(),
    }
}

/// Live traffic takes turns, which depends on what came before. Here each request falls to a
/// model with the chance that its weight gives it, always the same one for the same seed.
fn share(seed: &str, id: Uuid, decision: &Decision) -> Option<String> {
    let total: u64 = decision.ranked.iter().map(|c| c.weight.max(0) as u64).sum();
    if total == 0 {
        return None;
    }
    let digest = Sha256::new().chain_update(seed).chain_update(b"|").chain_update(id).finalize();
    let drawn = u64::from_be_bytes(digest[..8].try_into().ok()?);
    let mut point = ((u128::from(drawn) * u128::from(total)) >> 64) as u64;
    let picked = decision.ranked.iter().find(|c| {
        let weight = c.weight.max(0) as u64;
        let found = point < weight;
        point = point.saturating_sub(weight);
        found
    });
    picked.map(|c| c.model.reference.clone())
}

fn repriced(model: &Model, percent: i64) -> Model {
    let at = |rate: i64| {
        // Rounded up, like every other charge.
        let new = (i128::from(rate) * i128::from(percent.max(0)) + 99) / 100;
        i64::try_from(new).unwrap_or(i64::MAX)
    };
    let price = model.price.map(|p| Price {
        input_micro: at(p.input_micro),
        output_micro: at(p.output_micro),
        long_input_micro: p.long_input_micro.map(at),
        long_output_micro: p.long_output_micro.map(at),
        cached_micro: p.cached_micro.map(at),
        ..p
    });
    Model { price, ..model.clone() }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::routing::tests::rule;

    fn draft() -> Draft {
        serde_json::from_value(serde_json::json!({
            "alias": "relay/a", "strategy": "priority", "rules": [], "max_retries": 1,
            "weights": {}, "max_fallbacks": 2, "local_only": false,
        }))
        .unwrap()
    }

    fn policy(strategy: &str, rules: Vec<Rule>) -> Policy {
        Policy { alias: "relay/a".into(), strategy: strategy.into(), rules, ..Policy::default() }
    }

    fn case(n: u128) -> Case {
        Case {
            id: Uuid::from_u128(n),
            input_tokens: 100,
            max_tokens: 100,
            usage: Some(Used { input_tokens: 1_000_000, output_tokens: 0, cached_tokens: 0 }),
            ..Case::default()
        }
    }

    fn replay(baseline: Policy, candidate: Policy, cases: Vec<Case>) -> Replay {
        let question = Question {
            seed: "s".into(),
            baseline: draft(),
            candidate: draft(),
            signals: None,
            read_signals: false,
            outages: HashSet::new(),
            price_percent: HashMap::new(),
            output_percent: None,
            cases,
        };
        Replay { question, baseline, candidate, local_only: false, config_version: 1 }
    }

    fn first(choice: &Choice) -> &str {
        choice.ranked.first().map_or("", String::as_str)
    }

    #[test]
    fn the_same_policy_twice_changes_nothing() {
        for strategy in
            ["priority", "lowest_cost", "lowest_latency", "balanced", "weighted_round_robin"]
        {
            let rules = vec![rule("a", 0, 3, |_, _| ()), rule("b", 1, 2, |_, _| ())];
            let both = policy(strategy, rules);
            let answer = replay(both.clone(), both, (0..50).map(case).collect()).run(None);
            for r in answer.results {
                assert_eq!(r.baseline.ranked, r.candidate.ranked, "{strategy}");
                assert_eq!(r.baseline.cost_micro, r.candidate.cost_micro);
            }
        }
    }

    #[test]
    fn weights_give_each_request_its_own_model() {
        let weighted = |a, b| {
            let mut rules = vec![rule("a", 0, 1, |_, _| ()), rule("b", 1, 1, |_, _| ())];
            (rules[0].weight, rules[1].weight) = (a, b);
            policy("weighted_round_robin", rules)
        };
        let run = |cases: Vec<Case>| replay(weighted(70, 30), weighted(0, 1), cases).run(None);
        let answer = run((0..10_000).map(case).collect());
        let a = answer.results.iter().filter(|r| first(&r.baseline) == "a/m").count();
        assert!((6_850..7_150).contains(&a), "{a}");
        assert!(answer.results.iter().all(|r| first(&r.candidate) == "b/m"));
        // Neither the order nor the company of a request has a say.
        let again = run((0..10_000).rev().map(case).collect());
        for (x, y) in answer.results.iter().zip(again.results.iter().rev()) {
            assert_eq!((x.id, &x.baseline.ranked), (y.id, &y.baseline.ranked));
        }
    }

    #[test]
    fn an_outage_is_named_and_a_condition_still_counts() {
        let mut only_streams = rule("b", 1, 1, |_, _| ());
        only_streams.conditions = Some(Conditions { stream: Some(true), ..Conditions::default() });
        let two = policy("priority", vec![rule("a", 0, 1, |_, _| ()), only_streams]);
        let mut asked = replay(two.clone(), two, vec![case(1)]);
        asked.question.outages.insert("a".into());
        let answer = asked.run(None);
        let found = &answer.results[0].baseline;
        assert!(found.ranked.is_empty() && found.cost_micro.is_none());
        assert_eq!(found.excluded["a/m"], ("unhealthy", "Taken to be down".to_owned()));
        assert_eq!(found.excluded["b/m"].0, "condition");
    }

    #[test]
    fn signals_of_the_request_or_of_one_moment() {
        let both = policy("priority", vec![rule("a", 0, 1, |_, _| ()), rule("b", 1, 1, |_, _| ())]);
        let open = Signal { breaker: "open".into(), ..Signal::default() };
        let mut hit = case(1);
        hit.signals.insert("a/m".into(), open.clone());
        let answer = replay(both.clone(), both.clone(), vec![hit, case(2)]).run(None);
        let seen: Vec<_> = answer.results.iter().map(|r| first(&r.baseline)).collect();
        assert_eq!(seen, ["b/m", "a/m"]);
        let now = HashMap::from([(Arc::from("a/m"), open)]);
        let answer = replay(both.clone(), both, vec![case(1), case(2)]).run(Some(now));
        assert!(answer.results.iter().all(|r| first(&r.baseline) == "b/m"));
        assert_eq!(answer.signals.unwrap()["a/m"].breaker, "open");
    }

    #[test]
    fn shorter_and_longer_answers_are_priced_only_when_asked_for() {
        let one = policy("priority", vec![rule("a", 0, 3, |_, _| ())]);
        let mut wrote = case(1);
        wrote.usage = Some(Used { input_tokens: 0, output_tokens: 100_000_000, cached_tokens: 0 });
        let mut asked = replay(one.clone(), one, vec![wrote]);
        assert!(
            asked
                .decide(&asked.baseline, &asked.question.cases[0], &HashMap::new())
                .cost_range_micro
                .is_none()
        );
        asked.question.output_percent = Some(20);
        let found = &asked.run(None).results[0].candidate;
        let (cost, [less, more]) = (found.cost_micro.unwrap(), found.cost_range_micro.unwrap());
        assert!(cost > 0 && less < cost && cost < more, "{less} {cost} {more}");
    }

    #[test]
    fn a_price_change_is_rounded_up_and_stays_in_the_replay() {
        let original = rule("a", 0, 3, |_, _| ());
        let changed = repriced(&original.model, 50);
        assert_eq!(changed.price.unwrap().input_micro, 2);
        assert_eq!(original.model.price.unwrap().input_micro, 3);
        let mut dearer = original.clone();
        dearer.model = Arc::new(changed);
        let answer = replay(
            policy("priority", vec![original]),
            policy("priority", vec![dearer]),
            vec![case(1)],
        )
        .run(None);
        let r = &answer.results[0];
        assert_eq!((r.baseline.cost_micro, r.candidate.cost_micro), (Some(3), Some(2)));
    }
}
