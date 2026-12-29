//! Starts a coding agent that uses Relay, with settings that end with the process.
//!
//! The user's own configuration of the agent is never written. The key reaches the agent through its
//! environment only: arguments and files are visible to more than the agent.

use std::fs;
use std::io::IsTerminal;
use std::path::PathBuf;
use std::process::{Command, Stdio};

use clap::ValueEnum;
use serde_json::{Value, json};

use crate::account::{Account, budget_lines, costs, items, pick};
use crate::api::Client;
use crate::out::{self, Error, Exit, Result, money, note, text};
use crate::store;

const KEY: &str = "RELAY_API_KEY";
/// What the gateway allows by default (`MAX_OUTPUT_TOKENS`). Agents ask for more on their own.
const MOST_OUTPUT: u64 = 16_384;

#[derive(Clone, Copy, Debug, PartialEq, Eq, ValueEnum)]
pub enum Agent {
    #[value(name = "claude")]
    ClaudeCode,
    Codex,
    #[value(name = "opencode")]
    OpenCode,
    Pi,
}

/// The version whose format was read, and what is known to differ.
#[derive(Debug, PartialEq, Eq)]
enum Fit {
    Known,
    Unchecked(String),
    Unsupported(String),
}

type Version = (u32, u32, u32);

/// The first `1.2.3` of what `--version` printed.
fn version(printed: &str) -> Option<Version> {
    printed.split(|c: char| !(c.is_ascii_digit() || c == '.')).find_map(|word| {
        let mut parts = word.split('.').map(|p| p.parse::<u32>().ok());
        Some((parts.next()??, parts.next()??, parts.next()??))
    })
}

impl Agent {
    fn program(self) -> &'static str {
        match self {
            Self::ClaudeCode => "claude",
            Self::Codex => "codex",
            Self::OpenCode => "opencode",
            Self::Pi => "pi",
        }
    }

    fn name(self) -> &'static str {
        match self {
            Self::ClaudeCode => "Claude Code",
            Self::Codex => "Codex",
            Self::OpenCode => "OpenCode",
            Self::Pi => "pi",
        }
    }

    fn fit(self, found: Option<Version>) -> Fit {
        let Some(v) = found else {
            return Fit::Unchecked("its version could not be read".into());
        };
        let shown = format!("version {}.{}.{}", v.0, v.1, v.2);
        match self {
            Self::ClaudeCode if v < (2, 1, 181) => Fit::Unsupported(format!(
                "{shown} is older than 2.1.181, from which on its requests through a gateway stay \
                 the same within a conversation. Run `claude update`"
            )),
            Self::ClaudeCode if v.0 == 2 => Fit::Known,
            Self::Codex if v.0 == 0 && v.1 >= 179 => Fit::Known,
            Self::OpenCode if v.0 >= 2 => Fit::Unsupported(format!(
                "{shown} has another configuration format than 1.x. Install 1.18, or add Relay to \
                 its configuration yourself as docs/guides/coding-agents.md shows"
            )),
            Self::OpenCode if v >= (1, 18, 0) => Fit::Known,
            Self::Pi if v.0 == 1 && v.1 >= 12 => Fit::Known,
            _ => Fit::Unchecked(format!("{shown} is not one that Relay's settings were made for")),
        }
    }
}

/// What the child gets beyond what this process has.
#[derive(Debug, Default, PartialEq, Eq)]
struct Plan {
    env: Vec<(&'static str, String)>,
    /// Variables of the user that would send the agent, or its credentials, elsewhere.
    without: Vec<&'static str>,
    args: Vec<String>,
    /// A file in Relay's own folder.
    file: Option<(PathBuf, String)>,
}

struct Limits {
    context: Option<u64>,
    output: u64,
    /// Every model that may answer is called through Anthropic's API.
    anthropic: bool,
}

/// The smallest limits of the models that may answer.
fn limits(known: &Value, model: &str) -> Limits {
    let entry = items(known).find(|m| m["id"] == model);
    let targets: Vec<&Value> = match entry {
        Some(m) if m["kind"] == "alias" => items(&m["models"])
            .filter_map(|t| items(known).find(|d| &d["id"] == t && d["available"] == true))
            .collect(),
        other => other.into_iter().collect(),
    };
    let least = |name: &str| targets.iter().filter_map(|m| m[name].as_u64()).min();
    Limits {
        context: least("context_window"),
        output: least("max_output_tokens").unwrap_or(MOST_OUTPUT).min(MOST_OUTPUT),
        anthropic: !targets.is_empty() && targets.iter().all(|m| m["protocol"] == "anthropic"),
    }
}

/// What the agent's requests are marked with, so that they can be found together.
type Marks = Vec<(&'static str, String)>;

fn marks(project: Option<&str>) -> Result<Marks> {
    let mut bytes = [0; 6];
    getrandom::fill(&mut bytes).map_err(|e| Error::failed(format!("no random numbers: {e}")))?;
    let id: String = bytes.iter().map(|b| format!("{b:02x}")).collect();
    let mut marks = vec![("X-Relay-Session-Id", format!("launch-{id}"))];
    marks.extend(project.map(|p| ("X-Relay-Project", p.to_string())));
    Ok(marks)
}

/// `key` is the credential, or its placeholder in a preview.
fn plan(
    agent: Agent,
    server: &str,
    model: &str,
    limits: &Limits,
    marks: &Marks,
    key: &str,
) -> Result<Plan> {
    let headers: Value = marks.iter().map(|(k, v)| (k.to_string(), json!(v))).collect();
    let api = format!("{server}/v1");
    let mut plan = Plan { env: vec![(KEY, key.into())], ..Plan::default() };
    match agent {
        Agent::ClaudeCode => {
            // Its own profile: the settings of the usual one win over the environment, and its
            // claude.ai sign-in has no business here.
            let home = store::folder()?.join("agents/claude");
            plan.env = vec![
                ("CLAUDE_CONFIG_DIR", home.display().to_string()),
                ("ANTHROPIC_BASE_URL", server.into()),
                ("ANTHROPIC_AUTH_TOKEN", key.into()),
                (
                    "ANTHROPIC_CUSTOM_HEADERS",
                    marks.iter().map(|(k, v)| format!("{k}: {v}")).collect::<Vec<_>>().join("\n"),
                ),
            ];
            for name in [
                "ANTHROPIC_MODEL",
                "ANTHROPIC_DEFAULT_OPUS_MODEL",
                "ANTHROPIC_DEFAULT_SONNET_MODEL",
                "ANTHROPIC_DEFAULT_HAIKU_MODEL",
                "ANTHROPIC_DEFAULT_FABLE_MODEL",
                "CLAUDE_CODE_SUBAGENT_MODEL",
            ] {
                plan.env.push((name, model.into()));
            }
            plan.env.push(("CLAUDE_CODE_MAX_OUTPUT_TOKENS", limits.output.to_string()));
            if let Some(context) = limits.context {
                plan.env.push(("CLAUDE_CODE_MAX_CONTEXT_TOKENS", context.to_string()));
            }
            plan.env.push(("CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS", "1".into()));
            plan.env.push(("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1".into()));
            // Only Anthropic's API takes these two. Sent to another model, the request is refused.
            if !limits.anthropic {
                plan.env.push(("CLAUDE_CODE_EFFORT_LEVEL", "unset".into()));
                plan.env.push(("CLAUDE_CODE_DISABLE_THINKING", "1".into()));
            }
            plan.without = vec![
                "ANTHROPIC_API_KEY",
                "ANTHROPIC_BETAS",
                "CLAUDE_CODE_OAUTH_TOKEN",
                "CLAUDE_CODE_USE_BEDROCK",
                "CLAUDE_CODE_USE_VERTEX",
                "CLAUDE_CODE_USE_FOUNDRY",
                KEY,
            ];
        }
        Agent::Codex => {
            // Values are TOML. JSON strings are valid there.
            let mut set = |name: &str, value: Value| {
                plan.args.extend(["-c".into(), format!("{name}={value}")]);
            };
            set("model_provider", json!("relay"));
            set("model", json!(model));
            set("model_providers.relay.name", json!("Relay"));
            set("model_providers.relay.base_url", json!(api));
            set("model_providers.relay.env_key", json!(KEY));
            set("model_providers.relay.wire_api", json!("responses"));
            for (name, value) in marks {
                set(&format!("model_providers.relay.http_headers.{name}"), json!(value));
            }
            // A repeated request could be charged twice, so Codex must not send one by itself.
            set("model_providers.relay.request_max_retries", json!(0));
            set("model_providers.relay.stream_max_retries", json!(0));
            set("web_search", json!("disabled")); // runs at OpenAI, which Relay does not offer
            // What Relay cannot carry: summaries of reasoning, and tools grouped by namespace.
            set("model_reasoning_summary", json!("none"));
            set("features.multi_agent", json!(false));
            set("features.goals", json!(false));
            set("tools.experimental_request_user_input.enabled", json!(false));
            if let Some(context) = limits.context {
                set("model_context_window", json!(context));
            }
        }
        Agent::OpenCode => {
            let mut entry = json!({"name": model});
            if let Some(context) = limits.context {
                entry["limit"] = json!({"context": context, "output": limits.output});
            }
            let config = json!({
                "$schema": "https://opencode.ai/config.json",
                "model": format!("relay/{model}"),
                "small_model": format!("relay/{model}"),
                "enabled_providers": ["relay"],
                "provider": {"relay": {
                    "npm": "@ai-sdk/openai-compatible",
                    "name": "Relay",
                    "options": {"baseURL": api, "apiKey": format!("{{env:{KEY}}}"),
                                "headers": headers},
                    "models": {model: entry},
                }},
            });
            plan.env.push(("OPENCODE_CONFIG_CONTENT", config.to_string()));
        }
        Agent::Pi => {
            let home = store::folder()?.join("agents/pi");
            let mut entry = json!({"id": model, "maxTokens": limits.output});
            if let Some(context) = limits.context {
                entry["contextWindow"] = json!(context);
            }
            let models = json!({"providers": {"relay": {
                "name": "Relay",
                "baseUrl": api,
                "api": "openai-completions",
                "apiKey": format!("${KEY}"),
                "headers": headers,
                "compat": {"supportsStore": false}, // Relay keeps no conversations
                "models": [entry],
            }}});
            plan.env.push(("PI_CODING_AGENT_DIR", home.display().to_string()));
            let pretty = serde_json::to_string_pretty(&models).unwrap_or_default();
            plan.file = Some((home.join("models.json"), pretty));
            plan.args =
                vec!["--provider".into(), "relay".into(), "--model".into(), model.to_string()];
        }
    }
    Ok(plan)
}

pub struct Options {
    pub model: Option<String>,
    pub preview: bool,
    pub yes: bool,
    pub project: Option<String>,
    pub args: Vec<String>,
}

/// Why this sign-in cannot serve an agent, before the agent finds out.
fn refuse_early(me: &Value) -> Result<()> {
    if !items(&me["key"]["scopes"]).any(|s| s == "chat") {
        return Err(Error::new(
            Exit::SignedOut,
            "scope_missing",
            "this key may not send requests to models",
            "Sign in again and allow chat.",
        ));
    }
    for b in items(&me["budgets"]) {
        let used =
            b["spent_micro"].as_u64().unwrap_or(0) + b["reserved_micro"].as_u64().unwrap_or(0);
        if used >= b["limit_micro"].as_u64().unwrap_or(u64::MAX) {
            return Err(Error::new(
                Exit::Failed,
                "budget_exceeded",
                format!("the {} budget of this key is used up", text(&b["period"])),
                format!("It resets {}.", text(&b["resets_at"])),
            ));
        }
    }
    Ok(())
}

/// A key that the agent gets instead of the one of this sign-in. It can call this one model and
/// ends with the agent, or a day later if this program is killed.
struct Task {
    client: Client,
    key: String,
    expires: String,
}

impl Task {
    fn start(
        server: &str,
        client: &Client,
        me: &Value,
        agent: &str,
        model: &str,
    ) -> Result<Option<Self>> {
        // Sign-ins from before 0.5, and those where it was not allowed.
        if !items(&me["key"]["scopes"]).any(|s| s == "keys") {
            return Ok(None);
        }
        let body = json!({
            "name": format!("{agent} launch"), "scopes": ["chat"], "allowed_models": [model],
            "expires_in_minutes": 1440,
        });
        let made = client.call("POST", "/api/client/keys", Some(&body))?;
        let key = text(&made["key"]);
        let client = Client::new(server, Some(key.clone()));
        Ok(Some(Self { client, key, expires: text(&made["expires_at"]) }))
    }
}

/// However the launch ends, also where the agent could not be started.
impl Drop for Task {
    fn drop(&mut self) {
        let done = self.client.send("DELETE", "/api/client/me", None);
        if !done.is_ok_and(|a| a.status == 204) {
            note(format!("The key of this launch could not be revoked. It ends {}.", self.expires));
        }
    }
}

/// Runs the agent and returns its exit code.
pub fn launch(account: &Account, agent: Agent, options: &Options) -> Result<u8> {
    let client = account.client()?;
    let me = client.get("/api/client/me")?;
    refuse_early(&me)?;
    let known = client.get("/api/client/models")?;
    let model = pick(&known, options.model.as_deref())?;
    let limits = limits(&known, &model);
    let marks = marks(options.project.as_deref())?;
    let (program, name) = (agent.program(), agent.name());

    let answer = Command::new(program).arg("--version").stdin(Stdio::null()).output();
    let found = answer.as_ref().ok().filter(|o| o.status.success());
    let found = found.and_then(|o| version(&String::from_utf8_lossy(&o.stdout)));
    let fit = if answer.is_err() { None } else { Some(agent.fit(found)) };

    if options.preview {
        let plan =
            plan(agent, &account.server, &model, &limits, &marks, "<a key for this launch>")?;
        let env: Value = plan.env.iter().map(|(k, v)| (k.to_string(), json!(v))).collect();
        let (state, detail) = match &fit {
            None => ("not_installed", String::new()),
            Some(Fit::Known) => ("known", String::new()),
            Some(Fit::Unchecked(why)) => ("unchecked", why.clone()),
            Some(Fit::Unsupported(why)) => ("unsupported", why.clone()),
        };
        let file = plan.file.as_ref().map(|(path, text)| json!({"path": path, "content": text}));
        let command = [&[program.to_string()][..], &plan.args, &options.args].concat();
        let value = json!({
            "agent": name, "model": model, "version": {"status": state, "detail": detail},
            "command": command,
            "environment": env, "removed": plan.without, "file": file,
        });
        out::result(&value, || {
            let mut lines = vec![
                format!("Would start {name} ({state}) with {model}. Nothing was changed."),
                String::new(),
                "Environment of the program only:".into(),
            ];
            lines.extend(plan.env.iter().map(|(k, v)| format!("  {k}={v}")));
            if !plan.without.is_empty() {
                lines.push(format!("Left out of it: {}", plan.without.join(", ")));
            }
            if let Some((path, text)) = &plan.file {
                lines.push(format!("File in Relay's folder, {}:\n{text}", path.display()));
            }
            lines.push(format!("Command:\n  {program} {}", plan.args.join(" ")));
            if !detail.is_empty() {
                lines.push(format!("Note: {detail}."));
            }
            lines.join("\n")
        });
        return Ok(0);
    }
    if out::is_json() {
        let fix = "Add --preview, or leave --json out.";
        return Err(Error::new(Exit::Failed, "not_json", "an agent does not print JSON", fix));
    }
    match fit {
        None => {
            return Err(Error::new(
                Exit::Prerequisite,
                "agent_missing",
                format!("{name} is not installed: there is no `{program}` on the PATH"),
                "Install it, or see the settings with --preview.",
            ));
        }
        Some(Fit::Unsupported(why)) => {
            let message = format!("this {name} cannot be used: {why}");
            return Err(Error::new(Exit::Prerequisite, "agent_version", message, ""));
        }
        Some(Fit::Unchecked(why)) => note(format!("{name}: {why}. It may not work.")),
        Some(Fit::Known) => {}
    }
    let budgets = budget_lines(&me);
    let own = items(&me["budgets"]).any(|b| b["scope"] != "team");
    if !own && costs(&known, &model) && !options.yes {
        let question = format!(
            "{model} is not free and this key has no budget of its own. Agents send many requests. Go on?"
        );
        if !std::io::stdin().is_terminal() {
            return Err(Error::new(Exit::Failed, "confirm", question, "Add --yes to agree."));
        }
        note(format!("{question} [y/N]"));
        let mut answer = String::new();
        std::io::stdin().read_line(&mut answer)?;
        if !matches!(answer.trim(), "y" | "Y" | "yes") {
            return Err(Error::failed("nothing was started"));
        }
    }

    let task = Task::start(&account.server, &client, &me, name, &model)?;
    let key = match &task {
        Some(task) => task.key.clone(),
        None => store::key(&account.server)?,
    };
    let plan = plan(agent, &account.server, &model, &limits, &marks, &key)?;
    // Agents write transcripts into these folders.
    for (_, path) in plan.env.iter().filter(|(k, _)| k.ends_with("_DIR")) {
        private_folder(path.as_ref())?;
    }
    if let Some((path, text)) = &plan.file {
        fs::write(path, text)?;
    }
    note(format!(
        "{name} uses {model} through {} ({}).",
        account.server,
        text(&me["team"]["name"])
    ));
    match &task {
        Some(task) => note(format!("Its key works for this launch only, until {}.", task.expires)),
        None => {
            note(format!("Key expires {}", me["key"]["expires_at"].as_str().unwrap_or("never")));
        }
    }
    budgets.iter().for_each(note);

    // Ctrl-C belongs to the agent. Without this it would end this program and orphan the agent.
    ctrlc::set_handler(|| {}).map_err(|e| Error::failed(e.to_string()))?;
    let mut command = Command::new(program);
    plan.without.iter().for_each(|name| {
        command.env_remove(name);
    });
    let status = command
        .envs(plan.env.iter().map(|(k, v)| (k, v)))
        .args(&plan.args)
        .args(&options.args)
        .status()?;

    // The agent has ended. Not being able to add up is no failure of its work.
    let session = &marks[0].1;
    match client.send("GET", &format!("/api/client/sessions/{session}"), None) {
        Ok(found) if found.status == 404 => note("\nThis session sent no request through Relay."),
        Ok(found) if found.status == 200 => note(format!(
            "\nThis session: {} requests, {} failed, {}. Details: {}",
            text(&found.body["requests"]),
            text(&found.body["failed"]),
            money(&found.body["cost_micro"]),
            text(&found.body["inspect"])
        )),
        _ => note(format!("\nThe usage could not be read. Try `relay sessions {session}`.")),
    }
    if task.is_none() {
        note("The key stays valid for the next start. `relay logout` revokes it.");
    }
    Ok(u8::try_from(status.code().unwrap_or(1)).unwrap_or(1))
}

fn private_folder(path: &std::path::Path) -> Result<()> {
    let mut folder = fs::DirBuilder::new();
    folder.recursive(true);
    #[cfg(unix)]
    std::os::unix::fs::DirBuilderExt::mode(&mut folder, 0o700);
    Ok(folder.create(path)?)
}

#[cfg(test)]
mod tests {
    use super::*;

    const ALL: [Agent; 4] = [Agent::ClaudeCode, Agent::Codex, Agent::OpenCode, Agent::Pi];

    #[test]
    fn versions_are_read_and_judged() {
        assert_eq!(version("2.1.358 (Claude Code)"), Some((2, 1, 358)));
        assert_eq!(version("codex-cli 0.179.0\n"), Some((0, 179, 0)));
        assert_eq!(version("v1.18.34-beta.1"), Some((1, 18, 34)));
        assert_eq!(version("unknown"), None);
        let old = Agent::ClaudeCode.fit(Some((2, 1, 180)));
        assert!(matches!(old, Fit::Unsupported(why) if why.contains("claude update")));
        assert_eq!(Agent::ClaudeCode.fit(Some((2, 1, 358))), Fit::Known);
        assert_eq!(Agent::OpenCode.fit(Some((1, 18, 34))), Fit::Known);
        assert_eq!(Agent::Pi.fit(Some((1, 12, 0))), Fit::Known);
        assert!(matches!(Agent::OpenCode.fit(Some((2, 0, 0))), Fit::Unsupported(_)));
        for agent in ALL {
            assert!(matches!(agent.fit(None), Fit::Unchecked(_)));
        }
    }

    #[test]
    fn the_key_is_in_the_environment_and_nowhere_else() {
        let limits = Limits { context: Some(200_000), output: 8000, anthropic: false };
        for agent in ALL {
            let marks = marks(Some("web")).unwrap();
            let plan = plan(agent, "https://r.example", "a/b", &limits, &marks, "SECRET").unwrap();
            let file = plan.file.as_ref().map(|(_, text)| text.as_str()).unwrap_or_default();
            let all = format!("{:?} {} {file}", plan.env, plan.args.join(" "));
            assert!(all.contains("X-Relay-Session-Id") && all.contains("web"), "{agent:?}");
            let holders: Vec<_> = plan.env.iter().filter(|(_, v)| v.contains("SECRET")).collect();
            assert_eq!(holders.len(), 1, "{agent:?}");
            assert_eq!(holders[0].1, "SECRET");
            assert!(!plan.args.join(" ").contains("SECRET"));
            assert!(!plan.file.is_some_and(|(_, text)| text.contains("SECRET")));
        }
    }

    #[test]
    fn effort_and_thinking_are_left_to_anthropics_api() {
        for anthropic in [true, false] {
            let limits = Limits { context: None, output: 8000, anthropic };
            let marks = marks(None).unwrap();
            let url = "https://r.example";
            let plan = plan(Agent::ClaudeCode, url, "a/b", &limits, &marks, "k").unwrap();
            let off = plan.env.iter().any(|(name, _)| *name == "CLAUDE_CODE_DISABLE_THINKING");
            assert_eq!(off, !anthropic);
        }
    }

    #[test]
    fn an_alias_has_the_limits_of_its_smallest_model() {
        let known = json!([
            {"id": "relay/auto", "kind": "alias", "models": ["a/x", "b/y", "c/off"]},
            {"id": "a/x", "context_window": 200_000, "max_output_tokens": 64_000, "available": true},
            {"id": "b/y", "context_window": 32_000, "max_output_tokens": 8000, "available": true},
            {"id": "c/off", "context_window": 1000, "max_output_tokens": 10, "available": false},
        ]);
        let of = |model| {
            let found = limits(&known, model);
            (found.context, found.output)
        };
        assert_eq!(of("relay/auto"), (Some(32_000), 8000));
        assert_eq!(of("a/x"), (Some(200_000), MOST_OUTPUT));
        assert_eq!(of("none"), (None, MOST_OUTPUT));
    }
}
