//! Candidate filtering and ranking. Pure: the same inputs give the same explained decision.
//!
//! This is a transparent heuristic, not a learned model. For the balanced strategy every
//! component is scaled to 0..1 (higher is better) and combined as a weighted mean:
//!
//! ```text
//! cost         = cheapest_estimate / estimate
//! latency      = fastest / latency
//! errors       = 1 - error_rate
//! availability = share of recent health checks that passed
//! score        = sum(weight_i * component_i) / sum(weight_i)
//! ```
//!
//! With fewer than `MIN_SAMPLES` observations, latency is blended with the median of the other
//! candidates and the error rate with zero. A new provider therefore gets traffic, but one
//! lucky sample does not make it a favourite.

use std::{cmp::Ordering, collections::HashMap, sync::Arc};

use serde_json::{Value, json};

use crate::{
    images::Facts,
    messages::CacheUse,
    providers::{
        Wire,
        preset::{Profile, Protocol},
    },
    responses::MIN_OUTPUT_TOKENS,
    snapshot::{Conditions, Model, Policy, Rule},
};

const MIN_SAMPLES: i64 = 5;
const FALLBACK_LATENCY_MS: f64 = 1000.0;

/// What routing needs to know about a request; never its content.
#[derive(Clone, Copy, Debug, Default)]
pub struct Traits<'a> {
    pub input_tokens: i64,
    pub max_tokens: i64,
    pub stream: bool,
    pub custom_temperature: bool,
    pub has_stop: bool,
    pub embedding: bool,
    pub tools: bool,
    pub forced_tool: bool,
    pub single_tool_call: bool,
    pub parallel_tools: bool,
    /// A tool, or the output schema, has to be followed exactly.
    pub strict_tools: bool,
    pub strict_schema: bool,
    /// The conversation waits on tool calls that Gemini did not make and so did not sign.
    pub foreign_calls: bool,
    /// json_object or json_schema
    pub json_format: Option<&'static str>,
    /// Embeddings are limited per input, not by their total.
    pub largest_input: Option<i64>,
    pub dimensions: Option<i64>,
    /// The request came in on the Responses endpoint.
    pub responses: bool,
    /// It came in on the Messages endpoint.
    pub messages: bool,
    /// What about it only Anthropic's own API can serve.
    pub messages_only: Option<&'a str>,
    /// What it asks the provider to keep in its prompt cache.
    pub cache: CacheUse,
    pub effort: Option<&'a str>,
    /// The conversation holds something only a Responses deployment can read (a phase).
    pub items_only: bool,
    /// The deployment and model that wrote the encrypted reasoning in the conversation.
    pub origin: Option<&'a str>,
    pub mixed_origins: bool,
    pub images: &'a [Facts],
    /// Text follows an image within one message, so their order carries meaning.
    pub interleaved: bool,
    pub project: Option<&'a str>,
}

impl Traits<'_> {
    /// The model capabilities this request depends on, by column name.
    fn required(&self) -> Vec<&'static str> {
        [
            (self.stream, "supports_streaming"),
            (self.custom_temperature, "supports_temperature"),
            (self.has_stop, "supports_stop"),
            (self.tools, "supports_tools"),
            (self.tools && self.stream, "supports_streaming_tools"),
            (self.forced_tool, "supports_tool_choice"),
            (self.parallel_tools, "supports_parallel_tools"),
            (self.json_format == Some("json_object"), "supports_json_mode"),
            (self.json_format == Some("json_schema"), "supports_json_schema"),
            (self.strict_schema, "supports_strict"),
            (self.dimensions.is_some(), "supports_dimensions"),
            (!self.images.is_empty(), "supports_vision"),
            (
                self.effort.is_some() || self.items_only || self.origin.is_some(),
                "supports_responses",
            ),
            (self.effort.is_some(), "reasoning_efforts"),
        ]
        .into_iter()
        .filter_map(|(needed, name)| needed.then_some(name))
        .collect()
    }
}

/// The upstream API for a request. Chat Completions is kept wherever it can serve one that came
/// in on that endpoint; the other API is used for what only it can do.
fn wire(model: &Model, t: &Traits) -> Wire {
    if t.messages {
        // The Responses API returns reasoning that has no place in an Anthropic answer.
        return if model.speaks_messages() { Wire::Messages } else { Wire::Chat };
    }
    let chat_tools = t.tools && model.supports_tools && !model.supports_responses_tools;
    let responses_tools = t.tools && !model.supports_tools && model.supports_responses_tools;
    let native = model.speaks_responses()
        && !t.embedding
        && if t.responses {
            !chat_tools || t.items_only || t.origin.is_some() || t.effort.is_some()
        } else {
            responses_tools || t.origin.is_some()
        };
    if native { Wire::Responses } else { Wire::Chat }
}

fn supports(model: &Model, wire: Wire, capability: &str) -> bool {
    const TOOLS: [&str; 4] = [
        "supports_tools",
        "supports_streaming_tools",
        "supports_tool_choice",
        "supports_parallel_tools",
    ];
    if wire == Wire::Responses {
        if TOOLS.contains(&capability) {
            return model.supports_responses_tools;
        }
        if capability == "supports_stop" {
            return false; // the API has no such parameter
        }
    }
    match capability {
        "supports_vision" => model.supports_vision,
        "supports_responses" => model.speaks_responses(),
        "reasoning_efforts" => !model.reasoning_efforts.is_empty(),
        "supports_streaming" => model.supports_streaming,
        "supports_temperature" => model.supports_temperature,
        "supports_stop" => model.supports_stop,
        "supports_tools" => model.supports_tools,
        "supports_streaming_tools" => model.supports_streaming_tools,
        "supports_tool_choice" => model.supports_tool_choice,
        "supports_parallel_tools" => model.supports_parallel_tools,
        "supports_json_mode" => model.supports_json_mode,
        "supports_json_schema" => model.supports_json_schema,
        "supports_strict" => model.supports_strict,
        "supports_dimensions" => model.supports_dimensions,
        _ => false,
    }
}

/// Live health of one candidate, read from Redis just before the decision.
#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
#[serde(default)]
pub struct Signal {
    pub breaker: String,
    pub breaker_retry_in_ms: i64,
    /// healthy, down, or unknown (never checked, or stale)
    pub health: String,
    pub availability: Option<f64>,
    pub latency_ms: Option<f64>,
    pub error_rate: Option<f64>,
    pub samples: i64,
}

impl Default for Signal {
    fn default() -> Self {
        Self {
            breaker: "closed".into(),
            breaker_retry_in_ms: 0,
            health: "unknown".into(),
            availability: None,
            latency_ms: None,
            error_rate: None,
            samples: 0,
        }
    }
}

#[derive(Clone, Debug)]
pub struct Candidate {
    pub model: Arc<Model>,
    pub position: i32,
    pub weight: i32,
    pub signal: Signal,
    pub estimated_micro: i64,
    pub excluded: Option<&'static str>,
    pub detail: String,
    pub wire: Wire,
    /// What the request's images may cost on this model, in input tokens.
    pub image_tokens: i64,
    score: Option<f64>,
    parts: Vec<(&'static str, f64)>,
    rank: Option<usize>,
}

pub fn round(value: f64, digits: i32) -> f64 {
    let scale = 10f64.powi(digits);
    (value * scale).round() / scale
}

impl Candidate {
    pub fn provider(&self) -> &str {
        &self.model.provider.slug
    }

    fn as_json(&self, required: &[&'static str]) -> Value {
        let s = &self.signal;
        let capabilities: serde_json::Map<_, _> = required
            .iter()
            .map(|name| {
                let native = self.wire == Wire::Responses && *name == "supports_tools";
                let fact = if native { "supports_responses_tools" } else { *name };
                let source = self.model.capability_sources[fact]["source"].as_str();
                let known = json!({
                    "available": supports(&self.model, self.wire, name),
                    "source": source.unwrap_or("unknown"),
                });
                ((*name).to_owned(), known)
            })
            .collect();
        let parts: serde_json::Map<_, _> =
            self.parts.iter().map(|(k, v)| ((*k).to_owned(), json!(round(*v, 4)))).collect();
        let mut out = json!({
            "provider": self.provider(),
            "model": self.model.upstream_id,
            "rank": self.rank,
            "excluded": self.excluded,
            "detail": self.detail,
            "estimated_micro": self.estimated_micro,
            "score": self.score.map(|v| round(v, 4)),
            "parts": parts,
            "breaker": s.breaker,
            "health": s.health,
            "latency_ms": s.latency_ms.map(|v| round(v, 1)),
            "error_rate": s.error_rate.map(|v| round(v, 4)),
            "availability": s.availability.map(|v| round(v, 4)),
            "samples": s.samples,
            "deployment": self.model.provider.name,
            "protocol": self.model.provider.kind,
            "preset": self.model.provider.preset.as_ref().unwrap_or(&self.model.provider.kind),
            "capabilities": capabilities,
        });
        // Absent means the provider's ordinary API and no images.
        if self.wire != Wire::Chat && self.excluded.is_none() {
            out["upstream_api"] = json!(self.wire.name());
        }
        if let Some(rule) = self.model.image_rule.as_ref().filter(|_| self.image_tokens > 0) {
            out["image_tokens"] = json!(self.image_tokens);
            out["image_estimate"] = json!(rule.basis);
        }
        out
    }
}

#[derive(Clone, Debug)]
pub struct Decision {
    pub policy: Policy,
    pub ranked: Vec<Candidate>,
    pub excluded: Vec<Candidate>,
    pub notes: Vec<&'static str>,
    pub required: Vec<&'static str>,
}

impl Decision {
    pub fn as_json(&self) -> Value {
        let all = self.ranked.iter().chain(&self.excluded);
        json!({
            "alias": self.policy.alias,
            "strategy": self.policy.strategy,
            "weights": (self.policy.strategy == "balanced").then_some(self.policy.weights),
            "candidates": all.map(|c| c.as_json(&self.required)).collect::<Vec<_>>(),
            "selected": self.ranked.first().map(|c| &c.model.reference),
            "notes": self.notes,
            "required": self.required,
        })
    }
}

/// The first condition of a rule that the request does not meet.
fn unmet(conditions: Option<&Conditions>, t: &Traits) -> Option<String> {
    let Some(c) = conditions else { return Some("Its conditions cannot be read".into()) };
    if let Some(least) = c.min_input_tokens.filter(|n| t.input_tokens < *n) {
        return Some(format!("Only for {least} input tokens or more"));
    }
    if let Some(most) = c.max_input_tokens.filter(|n| t.input_tokens > *n) {
        return Some(format!("Only for {most} input tokens or fewer"));
    }
    let facts = [
        (c.stream, t.stream, "streamed requests"),
        (c.tools, t.tools, "requests with tools"),
        (c.images, !t.images.is_empty(), "requests with images"),
        (c.json, t.json_format.is_some(), "requests for JSON"),
    ];
    for (wanted, is, what) in facts {
        if let Some(wanted) = wanted.filter(|w| *w != is) {
            return Some(format!("{} {what}", if wanted { "Only for" } else { "Not for" }));
        }
    }
    let named = |p: &String| t.project == Some(p.as_str());
    let other = !c.projects.is_empty() && !c.projects.iter().any(named);
    other.then(|| format!("Only for the project {}", c.projects.join(" or ")))
}

/// The first reason a candidate cannot serve this request, or None.
fn exclusion(
    model: &Model,
    policy: &Policy,
    traits: &Traits,
    signal: &Signal,
    team_local_only: bool,
    wire: Wire,
    image_tokens: i64,
) -> Option<(&'static str, String)> {
    let provider = &model.provider;
    let dialect = provider.dialect.as_ref();
    let can = |capability| supports(model, wire, capability);
    let accepts = |f: fn(&Profile) -> bool| dialect.is_some_and(|d| f(&d.profile));
    let because = |code, detail: &str| Some((code, detail.to_owned()));
    if !provider.enabled {
        return because("provider_disabled", "Provider is disabled");
    }
    if !model.enabled {
        return because("model_disabled", "Model is disabled");
    }
    if !provider.configured() {
        return because("not_configured", "No credential is stored for this provider");
    }
    if (policy.local_only || team_local_only) && !provider.is_local {
        return because("local_only", "Policy allows local providers only");
    }
    if traits.embedding != (model.kind == "embedding") {
        let wanted = if traits.embedding { "embeddings" } else { "chat completions" };
        return Some(("wrong_kind", format!("Model does not serve {wanted}")));
    }
    if traits.embedding {
        // Vectors from different models cannot be compared, so falling back must not change
        // model. The first embedding model of the policy decides which one.
        let rules = policy.rules.iter().filter(|r| r.model.kind == "embedding");
        // The ID that is sent identifies a model; the name a team gave it could be anything.
        let anchor = rules.min_by_key(|r| r.position).map(|r| &r.model);
        let differs = |a: &&Arc<Model>| {
            let sizes = a.embedding_dimensions.zip(model.embedding_dimensions);
            a.wire_id() != model.wire_id() || sizes.is_some_and(|(a, b)| a != b)
        };
        if let Some(anchor) = anchor.filter(differs) {
            let detail = format!("Vectors would not be comparable with {}'s", anchor.upstream_id);
            return Some(("other_vector_space", detail));
        }
        if traits.dimensions.is_some() && !model.supports_dimensions {
            return because("unsupported_parameter", "Model does not accept dimensions");
        }
    }
    if model.price.is_none() {
        return because("no_pricing", "No price is configured, so its cost cannot be limited");
    }
    if traits.stream && !model.supports_streaming {
        return because("no_streaming", "Model does not support streaming");
    }
    if traits.custom_temperature && !model.supports_temperature {
        return because("unsupported_parameter", "Model does not accept a custom temperature");
    }
    if traits.has_stop && !can("supports_stop") {
        return because("unsupported_parameter", "Model does not accept stop sequences");
    }
    if traits.tools && !can("supports_tools") {
        return because("no_tools", "Model does not support tool calling");
    }
    if traits.forced_tool && !can("supports_tool_choice") {
        return because("no_tool_choice", "Model cannot be made to call a tool");
    }
    if traits.tools && traits.stream && !can("supports_streaming_tools") {
        return because("no_streaming_tools", "Model does not support streamed tool calls");
    }
    if traits.single_tool_call && !accepts(|p| p.parallel_tool_calls) {
        return because("unsupported_parameter", "Model does not accept parallel_tool_calls=false");
    }
    if traits.parallel_tools && !can("supports_parallel_tools") {
        return because("no_parallel_tools", "Model does not support parallel tool calls");
    }
    if traits.strict_tools && !accepts(|p| p.strict_tools) {
        return because("unsupported_parameter", "Provider does not accept strict tools");
    }
    if traits.foreign_calls && dialect.is_some_and(|d| d.protocol == Protocol::Gemini) {
        return because(
            "foreign_tool_calls",
            "Gemini cannot continue tool calls that another provider made",
        );
    }
    if traits.json_format == Some("json_object") && !model.supports_json_mode {
        return because("no_json_mode", "Model does not support JSON mode");
    }
    if traits.json_format == Some("json_schema") && !model.supports_json_schema {
        return because("no_json_schema", "Model does not support structured outputs");
    }
    if traits.strict_schema && !model.supports_strict {
        return because("no_strict_schema", "Model does not guarantee strict schemas");
    }
    if traits.json_format == Some("json_schema") {
        if traits.stream && !accepts(|p| p.schema_with_stream) {
            return because("incompatible_features", "Provider cannot stream structured outputs");
        }
        if traits.tools && !accepts(|p| p.schema_with_tools) {
            return because(
                "incompatible_features",
                "Provider cannot combine tools and structured outputs",
            );
        }
    }
    if let Some(reason) = responses_exclusion(model, traits, wire) {
        return Some(reason);
    }
    if let Some(reason) = image_exclusion(model, traits) {
        return Some(reason);
    }
    if traits.max_tokens > i64::from(model.max_output_tokens) {
        let limit = model.max_output_tokens;
        return Some(("output_limit", format!("max_tokens exceeds the model limit of {limit}")));
    }
    let largest = traits.largest_input.unwrap_or(traits.input_tokens + image_tokens);
    if largest + traits.max_tokens > i64::from(model.context_window) {
        let window = model.context_window;
        return Some(("context_window", format!("Request may not fit in {window} tokens")));
    }
    if signal.breaker == "open" {
        let wait = signal.breaker_retry_in_ms as f64 / 1000.0;
        return Some(("circuit_open", format!("Circuit open; next probe in {wait:.1}s")));
    }
    if signal.health == "down" {
        return because("unhealthy", "Last health check failed");
    }
    None
}

/// What only the Responses API can carry, and what it cannot.
fn responses_exclusion(
    model: &Model,
    traits: &Traits,
    wire: Wire,
) -> Option<(&'static str, String)> {
    let because = |code, detail: &str| Some((code, detail.to_owned()));
    if let Some(origin) = traits.origin {
        use crate::schema::Sealed;
        let own = Sealed::origin_of(model.provider.id, model.wire_id());
        if traits.mixed_origins || own != origin {
            return because(
                "foreign_reasoning",
                "Encrypted reasoning can be continued only by the deployment and model that wrote it",
            );
        }
    }
    if wire == Wire::Messages {
        return None;
    }
    if let Some(needs) = traits.messages_only {
        return because("no_messages", needs);
    }
    if wire == Wire::Chat {
        if traits.items_only || traits.origin.is_some() {
            return because("no_responses", "The conversation needs the provider's Responses API");
        }
        if traits.effort.is_some() {
            return because("no_responses", "reasoning.effort needs the provider's Responses API");
        }
        let gemini =
            model.provider.dialect.as_ref().is_some_and(|d| d.protocol == Protocol::Gemini);
        if (traits.responses || traits.messages) && traits.tools && gemini {
            return because(
                "incompatible_features",
                "Gemini's tool signatures cannot travel through this API",
            );
        }
        return None;
    }
    if let Some(effort) = traits.effort {
        if !model.reasoning_efforts.iter().any(|e| e == effort) {
            let known = &model.reasoning_efforts;
            let detail = if known.is_empty() {
                "Model has no known reasoning efforts".to_owned()
            } else {
                format!("Model accepts reasoning.effort {}", known.join(", "))
            };
            return Some(("no_reasoning_effort", detail));
        }
        if effort != "none" && traits.custom_temperature {
            return because(
                "incompatible_features",
                "A custom temperature needs reasoning.effort none",
            );
        }
    }
    if traits.max_tokens < MIN_OUTPUT_TOKENS {
        return because("output_limit", "The Responses API needs a limit of at least 16 tokens");
    }
    None
}

fn image_exclusion(model: &Model, traits: &Traits) -> Option<(&'static str, String)> {
    if traits.images.is_empty() {
        return None;
    }
    let because = |code, detail: &str| Some((code, detail.to_owned()));
    if !model.supports_vision {
        return because("no_vision", "Model does not accept images");
    }
    let dialect = model.provider.dialect.as_ref();
    let protocol = dialect.map(|d| d.protocol);
    if protocol == Some(Protocol::OpenAi) && !dialect.is_some_and(|d| d.profile.image_parts) {
        return because("no_vision", "Images are not enabled for this deployment");
    }
    if protocol == Some(Protocol::Ollama) && traits.interleaved {
        return because(
            "incompatible_features",
            "Ollama cannot keep the order of text after an image in one message",
        );
    }
    let rule = model.image_rule.as_ref();
    let accepted = |d: &str| d == "auto" || rule.is_some_and(|r| r.details.iter().any(|x| x == d));
    let asked = traits.images.iter().map(|i| i.detail.name());
    if let Some(detail) = asked.into_iter().find(|d| !accepted(d)) {
        return Some(("no_image_detail", format!("Model does not accept image detail '{detail}'")));
    }
    let Some(rule) = rule else {
        // Nothing to bound where nothing is charged.
        let free = model.price.is_some_and(|p| p.input_micro == 0 && p.output_micro == 0);
        return if free {
            None
        } else {
            because("no_image_bound", "No limit is configured for what an image may cost")
        };
    };
    if let Some(most) = rule.max_images.filter(|n| traits.images.len() > *n) {
        return Some(("image_limit", format!("Model accepts at most {most} images")));
    }
    let side = traits.images.iter().map(|i| i.width.max(i.height)).max().unwrap_or(0);
    if let Some(most) = rule.max_side.filter(|n| side > *n) {
        return Some(("image_limit", format!("Model accepts at most {most} pixels per side")));
    }
    None
}

/// The most the images may add to the input, as far as it is known.
pub fn image_tokens(model: &Model, images: &[Facts]) -> i64 {
    model.image_rule.as_ref().map_or(0, |rule| images.iter().map(|i| rule.tokens(i)).sum())
}

/// Filters candidates. Call `rank` afterwards, once any round-robin pick is known.
pub fn evaluate(
    policy: Policy,
    traits: &Traits,
    signals: &HashMap<Arc<str>, Signal>,
    team_local_only: bool,
) -> Decision {
    let (mut ranked, mut excluded) = (vec![], vec![]);
    for Rule { model, position, weight, conditions } in &policy.rules {
        let signal = signals.get(model.reference.as_str()).cloned().unwrap_or_default();
        let wire = wire(model, traits);
        let image_tokens = image_tokens(model, traits.images);
        // What the model cannot do says more than a condition that also fails.
        let reason =
            exclusion(model, &policy, traits, &signal, team_local_only, wire, image_tokens)
                .or_else(|| unmet(conditions.as_ref(), traits).map(|why| ("condition", why)));
        let mut candidate = Candidate {
            model: model.clone(),
            position: *position,
            weight: *weight,
            signal,
            estimated_micro: model.price.map_or(0, |p| {
                p.cost(traits.input_tokens + image_tokens, traits.max_tokens, traits.cache)
            }),
            excluded: None,
            detail: String::new(),
            wire,
            image_tokens,
            score: None,
            parts: vec![],
            rank: None,
        };
        if let Some((code, detail)) = reason {
            candidate.excluded = Some(code);
            candidate.detail = detail;
            excluded.push(candidate);
        } else {
            ranked.push(candidate);
        }
    }
    let mut notes = vec![];
    if !ranked.is_empty() && ranked.iter().all(|c| c.signal.samples == 0) {
        notes.push("No recent measurements: latency and error scores use priors");
    }
    Decision { policy, ranked, excluded, notes, required: traits.required() }
}

/// (latency in ms, error rate) after cold-start smoothing.
fn smoothed(candidates: &[Candidate]) -> Vec<(f64, f64)> {
    let measured = |c: &Candidate| c.signal.latency_ms.filter(|l| *l != 0.0);
    let mut known: Vec<f64> =
        candidates.iter().filter(|c| c.signal.samples != 0).filter_map(measured).collect();
    known.sort_by(f64::total_cmp);
    let prior = match known.len() {
        0 => FALLBACK_LATENCY_MS,
        n if n % 2 == 1 => known[n / 2],
        n => (known[n / 2 - 1] + known[n / 2]) / 2.0,
    };
    let full = MIN_SAMPLES as f64;
    candidates
        .iter()
        .map(|c| {
            let n = c.signal.samples.min(MIN_SAMPLES) as f64;
            let latency = measured(c).unwrap_or(prior);
            let errors = c.signal.error_rate.unwrap_or(0.0);
            // From the prior, so that a latency equal to it stays exactly equal. Adding two
            // rounded parts would let the last digit decide a tie instead of the policy's order.
            ((prior + n * (latency - prior) / full).max(1.0), n * errors / full)
        })
        .collect()
}

fn tiebreak(a: &Candidate, b: &Candidate) -> Ordering {
    (a.position, a.model.provider.priority, &a.model.reference).cmp(&(
        b.position,
        b.model.provider.priority,
        &b.model.reference,
    ))
}

/// Sorts candidates and records their scores. `first` is the round-robin pick.
pub fn rank(decision: &mut Decision, first: Option<&str>) {
    let policy = &decision.policy;
    let list = &mut decision.ranked;
    let smooth = smoothed(list);
    match policy.strategy.as_str() {
        "lowest_cost" => {
            list.iter_mut().for_each(|c| c.score = Some(c.estimated_micro as f64));
            list.sort_by(|a, b| a.estimated_micro.cmp(&b.estimated_micro).then(tiebreak(a, b)));
        }
        "lowest_latency" => {
            for (c, (latency, _)) in list.iter_mut().zip(&smooth) {
                c.score = Some(*latency);
            }
            list.sort_by(|a, b| {
                let (a_ms, b_ms) = (a.score.unwrap_or(0.0), b.score.unwrap_or(0.0));
                a_ms.total_cmp(&b_ms).then(tiebreak(a, b))
            });
        }
        "balanced" if !list.is_empty() => {
            let cheapest = list.iter().map(|c| c.estimated_micro).min().unwrap_or(0) as f64;
            let fastest = smooth.iter().map(|s| s.0).fold(f64::INFINITY, f64::min);
            let w = policy.weights;
            let sum = w.cost + w.latency + w.errors + w.availability;
            let total = if sum == 0.0 { 1.0 } else { sum };
            for (c, (latency, errors)) in list.iter_mut().zip(&smooth) {
                // +1 keeps the ratio defined for free local models.
                let cost = (cheapest + 1.0) / (c.estimated_micro as f64 + 1.0);
                let halved = if c.signal.breaker == "half_open" { 0.5 } else { 1.0 };
                let availability = c.signal.availability.unwrap_or(1.0) * halved;
                let (speed, reliability) = (fastest / latency, 1.0 - errors);
                c.score = Some(
                    (w.cost * cost
                        + w.latency * speed
                        + w.errors * reliability
                        + w.availability * availability)
                        / total,
                );
                c.parts = vec![
                    ("cost", cost),
                    ("latency", speed),
                    ("errors", reliability),
                    ("availability", availability),
                ];
            }
            list.sort_by(|a, b| {
                let (a_score, b_score) = (a.score.unwrap_or(0.0), b.score.unwrap_or(0.0));
                b_score.total_cmp(&a_score).then(tiebreak(a, b))
            });
        }
        "weighted_round_robin" => {
            list.iter_mut().for_each(|c| c.score = Some(f64::from(c.weight)));
            let picked = |c: &Candidate| Some(c.model.reference.as_str()) != first;
            list.sort_by(|a, b| {
                picked(a).cmp(&picked(b)).then(b.weight.cmp(&a.weight)).then(tiebreak(a, b))
            });
        }
        _ => list.sort_by(tiebreak), // priority and direct
    }
    for (i, c) in list.iter_mut().enumerate() {
        c.rank = Some(i + 1);
    }
}

#[cfg(test)]
pub mod tests {
    use super::*;
    use crate::{money::Price, providers::preset::Dialect, snapshot::Provider};
    use uuid::Uuid;

    pub fn rule(
        slug: &str,
        position: i32,
        price: i64,
        change: impl Fn(&mut Model, &mut Provider),
    ) -> Rule {
        let mut provider = Provider {
            id: Uuid::new_v4(),
            slug: slug.into(),
            name: slug.into(),
            kind: "mock".into(),
            preset: None,
            auth: None,
            options: json!({}),
            dialect: Dialect::resolve("mock", None, None, &json!({})),
            connect_timeout_ms: 5000,
            max_retries: None,
            base_url: None,
            credential_ciphertext: None,
            enabled: true,
            is_local: false,
            priority: 100,
            timeout_ms: 1000,
            max_concurrency: 10,
            rpm: None,
            tpm: None,
            breaker_threshold: 5,
            breaker_open_ms: 1000,
            breaker_probes: 1,
        };
        let mut model = Model {
            id: Uuid::new_v4(),
            provider: Arc::new(provider.clone()),
            upstream_id: "m".into(),
            reference: format!("{slug}/m"),
            context_window: 10_000,
            max_output_tokens: 1_000,
            supports_streaming: true,
            supports_temperature: true,
            supports_stop: true,
            kind: "chat".into(),
            supports_tools: true,
            supports_tool_choice: true,
            supports_json_mode: true,
            supports_json_schema: true,
            provider_model: None,
            supports_streaming_tools: true,
            supports_parallel_tools: true,
            supports_strict: true,
            supports_dimensions: true,
            embedding_dimensions: None,
            supports_vision: false,
            supports_responses: false,
            supports_responses_tools: false,
            reasoning_efforts: vec![],
            image_rule: None,
            capability_sources: json!({}),
            enabled: true,
            price: Some(Price {
                version: 1,
                input_micro: price,
                output_micro: price,
                long_context_threshold: None,
                long_input_micro: None,
                long_output_micro: None,
                cached_micro: None,
                cache_write_percent: 100,
                cache_write_long_percent: 100,
                cache_on_request: false,
                is_maximum: false,
            }),
        };
        change(&mut model, &mut provider);
        model.provider = Arc::new(provider);
        Rule {
            model: Arc::new(model),
            position,
            weight: 1 + position,
            conditions: Some(Conditions::default()),
        }
    }

    fn dialect(preset: &str) -> Option<Dialect> {
        Dialect::resolve("openai", Some(preset), None, &json!({}))
    }

    const PLAIN: Traits<'static> = Traits {
        input_tokens: 100,
        max_tokens: 100,
        stream: false,
        custom_temperature: false,
        has_stop: false,
        embedding: false,
        tools: false,
        forced_tool: false,
        single_tool_call: false,
        parallel_tools: false,
        strict_tools: false,
        strict_schema: false,
        foreign_calls: false,
        json_format: None,
        largest_input: None,
        dimensions: None,
        messages: false,
        messages_only: None,
        cache: CacheUse::None,
        responses: false,
        effort: None,
        items_only: false,
        origin: None,
        mixed_origins: false,
        images: &[],
        interleaved: false,
        project: None,
    };

    fn decide(
        strategy: &str,
        rules: Vec<Rule>,
        traits: Traits,
        signals: &[(&str, Signal)],
        first: Option<&str>,
    ) -> Decision {
        let signals =
            signals.iter().map(|(k, v)| (Arc::from(format!("{k}/m")), v.clone())).collect();
        let policy =
            Policy { alias: "a".into(), strategy: strategy.into(), rules, ..Policy::default() };
        let mut d = evaluate(policy, &traits, &signals, false);
        rank(&mut d, first);
        d
    }

    fn order(d: &Decision) -> Vec<&str> {
        d.ranked.iter().map(Candidate::provider).collect()
    }

    #[test]
    fn strategies_order_candidates() {
        let rules = || {
            vec![
                rule("a", 0, 9_000_000, |_, _| ()),
                rule("b", 1, 1_000_000, |_, _| ()),
                rule("c", 2, 5_000_000, |_, _| ()),
            ]
        };
        let signal = |ms| Signal { latency_ms: Some(ms), samples: 50, ..Signal::default() };
        let live = [("a", signal(300.0)), ("b", signal(200.0)), ("c", signal(100.0))];
        assert_eq!(order(&decide("priority", rules(), PLAIN, &live, None)), ["a", "b", "c"]);
        assert_eq!(order(&decide("lowest_cost", rules(), PLAIN, &live, None)), ["b", "c", "a"]);
        assert_eq!(order(&decide("lowest_latency", rules(), PLAIN, &live, None)), ["c", "b", "a"]);
        assert_eq!(order(&decide("balanced", rules(), PLAIN, &live, None)), ["b", "c", "a"]);
        let picked = decide("weighted_round_robin", rules(), PLAIN, &live, Some("a/m"));
        assert_eq!(order(&picked), ["a", "c", "b"]);
    }

    #[test]
    fn one_measured_model_ties_with_the_others() {
        for tenths in 10..5_000 {
            for samples in 1..=4 {
                let ms = f64::from(tenths) / 7.0;
                let signal = Signal { latency_ms: Some(ms), samples, ..Signal::default() };
                let rules = vec![rule("a", 0, 1, |_, _| ()), rule("b", 1, 1, |_, _| ())];
                let d = decide("lowest_latency", rules, PLAIN, &[("b", signal)], None);
                assert_eq!(order(&d), ["a", "b"], "{ms} ms, {samples} samples");
            }
        }
    }

    #[test]
    fn every_filter_names_its_reason() {
        let open =
            Signal { breaker: "open".into(), breaker_retry_in_ms: 1500, ..Signal::default() };
        let down = Signal { health: "down".into(), ..Signal::default() };
        let strict = Traits { stream: true, custom_temperature: true, has_stop: true, ..PLAIN };
        type Change = fn(&mut Model, &mut Provider);
        let cases: Vec<(Change, Traits, Signal, &str)> = vec![
            (|_, p| p.enabled = false, PLAIN, Signal::default(), "provider_disabled"),
            (|m, _| m.enabled = false, PLAIN, Signal::default(), "model_disabled"),
            (|_, p| p.dialect = dialect("openai"), PLAIN, Signal::default(), "not_configured"),
            (|m, _| m.price = None, PLAIN, Signal::default(), "no_pricing"),
            (|m, _| m.supports_streaming = false, strict, Signal::default(), "no_streaming"),
            (
                |m, _| m.supports_temperature = false,
                strict,
                Signal::default(),
                "unsupported_parameter",
            ),
            (|m, _| m.supports_stop = false, strict, Signal::default(), "unsupported_parameter"),
            (|m, _| m.max_output_tokens = 99, PLAIN, Signal::default(), "output_limit"),
            (|m, _| m.context_window = 199, PLAIN, Signal::default(), "context_window"),
            (|_, _| (), PLAIN, open, "circuit_open"),
            (|_, _| (), PLAIN, down, "unhealthy"),
        ];
        for (change, traits, signal, reason) in cases {
            let d =
                decide("priority", vec![rule("a", 0, 1, change)], traits, &[("a", signal)], None);
            assert_eq!(d.excluded.first().and_then(|c| c.excluded), Some(reason));
        }
    }

    #[test]
    fn combinations_a_provider_cannot_serve_are_refused() {
        let schema = Traits { json_format: Some("json_schema"), ..PLAIN };
        type Change = fn(&mut Model, &mut Provider);
        let groq: Change = |_, p| {
            p.dialect = dialect("groq");
            p.credential_ciphertext = Some("x".into());
        };
        let gemini: Change = |_, p| {
            p.dialect = Dialect::resolve("gemini", None, None, &json!({}));
            p.credential_ciphertext = Some("x".into());
        };
        let cases: Vec<(Change, Traits, Option<&str>)> = vec![
            (groq, schema, None),
            (groq, Traits { stream: true, ..schema }, Some("incompatible_features")),
            (groq, Traits { tools: true, ..schema }, Some("incompatible_features")),
            (groq, Traits { strict_tools: true, ..PLAIN }, Some("unsupported_parameter")),
            (gemini, Traits { foreign_calls: true, ..PLAIN }, Some("foreign_tool_calls")),
            (groq, Traits { foreign_calls: true, ..PLAIN }, None),
            (
                |m, _| m.supports_streaming_tools = false,
                Traits { tools: true, stream: true, ..PLAIN },
                Some("no_streaming_tools"),
            ),
            (
                |m, _| m.supports_parallel_tools = false,
                Traits { tools: true, parallel_tools: true, ..PLAIN },
                Some("no_parallel_tools"),
            ),
            (
                |m, _| m.supports_strict = false,
                Traits { strict_schema: true, ..schema },
                Some("no_strict_schema"),
            ),
        ];
        for (i, (change, traits, reason)) in cases.into_iter().enumerate() {
            let d = decide("priority", vec![rule("a", 0, 1, change)], traits, &[], None);
            assert_eq!(d.excluded.first().and_then(|c| c.excluded), reason, "case {i}");
        }
    }

    #[test]
    fn vectors_are_matched_by_the_id_that_is_sent() {
        let embedding = |sent: &'static str, size: Option<i32>| {
            move |m: &mut Model, _: &mut Provider| {
                m.kind = "embedding".into();
                m.provider_model = Some(sent.into());
                m.embedding_dimensions = size;
            }
        };
        let traits = Traits { embedding: true, ..PLAIN };
        let rules = vec![
            rule("a", 0, 1, embedding("e5", Some(768))),
            rule("b", 1, 1, embedding("e5", None)),
            // Same name in Relay, but another model behind it.
            rule("c", 2, 1, embedding("bge", Some(768))),
            rule("d", 3, 1, embedding("e5", Some(1024))),
        ];
        let d = decide("priority", rules, traits, &[], None);
        assert_eq!(order(&d), ["a", "b"]);
        assert!(d.excluded.iter().all(|c| c.excluded == Some("other_vector_space")));
    }

    #[test]
    fn one_lucky_sample_does_not_win() {
        let rules = vec![rule("known", 0, 1, |_, _| ()), rule("new", 1, 1, |_, _| ())];
        let known = Signal { latency_ms: Some(100.0), samples: 100, ..Signal::default() };
        let lucky = Signal { latency_ms: Some(1.0), samples: 1, ..Signal::default() };
        let d = decide("lowest_latency", rules, PLAIN, &[("known", known), ("new", lucky)], None);
        // (1 * 1 + 4 * 50.5) / 5 = 40.6, not 1.
        assert_eq!(round(d.ranked[0].score.unwrap(), 1), 40.6);
    }

    /// Prints what each step of a decision costs. Needs Redis and the gateway's settings:
    /// `make bench-routing`.
    #[tokio::test]
    #[ignore = "a measurement, not a check"]
    async fn cost_by_step() {
        use std::time::Instant;
        let settings = crate::config::Settings::from_env().unwrap();
        let store = crate::state::Store::connect(&settings).unwrap();
        store.ping().await.unwrap();
        let median = |mut v: Vec<f64>| {
            v.sort_by(f64::total_cmp);
            v[v.len() / 2]
        };
        println!(
            "models deployments  redis_us redis_x50_us evaluate_us rank_us json_us json_bytes"
        );
        for (count, shared) in [1, 5, 10, 25, 50, 100].into_iter().flat_map(|n| [(n, 1), (n, 6)]) {
            let mut rules: Vec<Rule> = vec![];
            for i in 0..count {
                let mut next = rule(&format!("p{}", i / shared), i, 1, |_, _| ());
                if i % shared != 0 {
                    let provider = rules[(i / shared * shared) as usize].model.provider.clone();
                    Arc::get_mut(&mut next.model).unwrap().provider = provider;
                }
                let model = Arc::get_mut(&mut next.model).unwrap();
                model.reference = format!("p{}/m{i}", i / shared);
                rules.push(next);
            }
            let models: Vec<_> = rules.iter().map(|r| r.model.clone()).collect();
            for m in &models {
                store.observe(m.id, Some(50.0), false).await.unwrap();
            }
            let (mut redis, mut busy) = (vec![], vec![]);
            for _ in 0..300 {
                let t = Instant::now();
                store.signals(&models, None).await.unwrap();
                redis.push(t.elapsed().as_secs_f64() * 1e6);
            }
            let mut tasks = tokio::task::JoinSet::new();
            for _ in 0..50 {
                let (store, models) = (store.clone(), models.clone());
                tasks.spawn(async move {
                    let mut out = vec![];
                    for _ in 0..20 {
                        let t = Instant::now();
                        store.signals(&models, None).await.unwrap();
                        out.push(t.elapsed().as_secs_f64() * 1e6);
                    }
                    out
                });
            }
            while let Some(out) = tasks.join_next().await {
                busy.extend(out.unwrap());
            }
            let signals = store.signals(&models, None).await.unwrap();
            let policy = Policy { strategy: "balanced".into(), rules, ..Policy::default() };
            let (mut evaluated, mut ranked, mut written, mut bytes) = (vec![], vec![], vec![], 0);
            for _ in 0..300 {
                let t = Instant::now();
                let mut d = evaluate(policy.clone(), &PLAIN, &signals, false);
                evaluated.push(t.elapsed().as_secs_f64() * 1e6);
                let t = Instant::now();
                rank(&mut d, None);
                ranked.push(t.elapsed().as_secs_f64() * 1e6);
                let t = Instant::now();
                bytes = d.as_json().to_string().len();
                written.push(t.elapsed().as_secs_f64() * 1e6);
            }
            println!(
                "{count:6} {:11} {:9.0} {:12.0} {:11.1} {:7.1} {:7.1} {bytes:10}",
                (count + shared - 1) / shared,
                median(redis),
                median(busy),
                median(evaluated),
                median(ranked),
                median(written),
            );
        }
    }

    #[test]
    fn a_rule_applies_only_when_its_conditions_hold() {
        let plain = Conditions::default();
        assert_eq!(unmet(Some(&plain), &PLAIN), None);
        assert!(unmet(None, &PLAIN).is_some()); // unreadable never applies
        let long = Conditions { min_input_tokens: Some(100), ..plain.clone() };
        assert!(unmet(Some(&long), &Traits { input_tokens: 99, ..PLAIN }).is_some());
        assert!(unmet(Some(&long), &Traits { input_tokens: 100, ..PLAIN }).is_none());
        let no_tools = Conditions { tools: Some(false), ..plain.clone() };
        assert!(unmet(Some(&no_tools), &Traits { tools: true, ..PLAIN }).is_some());
        let web = Conditions { projects: vec!["web".into()], ..plain };
        assert!(unmet(Some(&web), &PLAIN).is_some());
        assert!(unmet(Some(&web), &Traits { project: Some("web"), ..PLAIN }).is_none());
        assert!(serde_json::from_value::<Conditions>(json!({"colour": 1})).is_err());
    }
}
