//! `relay`: sets up, runs and uses a Relay installation. See docs/guides/cli.md.

mod account;
mod api;
mod costs;
mod env;
mod import;
mod launch;
mod out;
mod simulate;
mod stack;
mod store;

use std::path::{Path, PathBuf};
use std::process::ExitCode;

use clap::{Args, Parser, Subcommand};

use crate::account::Account;
use crate::env::{EnvFile, Wanted};
use crate::launch::Agent;
use crate::out::Result;
use crate::stack::Stack;

#[derive(Parser)]
#[command(name = "relay", version, about = "Sets up, runs and uses a Relay installation")]
#[command(after_help = "Exit codes: 0 done, 1 failed, 2 wrong arguments, 3 something is missing \
    (Docker, a free port, a model), 4 not signed in, 5 the server cannot be reached.")]
struct Cli {
    /// Print JSON on standard output. Progress stays on standard error.
    #[arg(long, global = true)]
    json: bool,
    /// The checkout of Relay. Default: the one around the current folder.
    #[arg(long, global = true, value_name = "PATH", env = "RELAY_DIR")]
    dir: Option<PathBuf>,
    /// The server to use. Default: this checkout's, else the one signed in to last.
    #[arg(long, global = true, value_name = "URL", env = "RELAY_URL")]
    server: Option<String>,
    #[command(subcommand)]
    command: Command,
}

#[derive(Args, Clone, Copy)]
struct Setup {
    /// Add a demo account with sample data and simulated providers
    #[arg(long)]
    demo: bool,
    /// Also run Prometheus, Grafana and Jaeger
    #[arg(long, overrides_with = "no_observability")]
    observability: bool,
    /// Stop running Prometheus, Grafana and Jaeger
    #[arg(long)]
    no_observability: bool,
    /// Port of the dashboard on this machine
    #[arg(long, value_name = "PORT", value_parser = clap::value_parser!(u16).range(1..))]
    web_port: Option<u16>,
    /// Port of the API on this machine
    #[arg(long, value_name = "PORT", value_parser = clap::value_parser!(u16).range(1..))]
    api_port: Option<u16>,
}

impl From<Setup> for Wanted {
    fn from(s: Setup) -> Self {
        Self {
            demo: s.demo,
            observability: match (s.observability, s.no_observability) {
                (true, _) => Some(true),
                (_, true) => Some(false),
                _ => None,
            },
            web_port: s.web_port,
            api_port: s.api_port,
        }
    }
}

#[derive(Subcommand)]
enum Command {
    /// Create .env with new secrets. An existing one keeps its values.
    Init(Setup),
    /// Build and start Relay with Docker. Can be repeated, and continues after an interruption.
    Up {
        #[command(flatten)]
        setup: Setup,
        /// Start the images that exist, without building
        #[arg(long)]
        no_build: bool,
    },
    /// Show what is running
    Status,
    /// Find problems of an installation and say how to fix them
    Doctor {
        /// Add versions and recent logs of unhealthy services, with secrets removed
        #[arg(long)]
        report: bool,
    },
    /// Stop Relay. The data is kept.
    Down,
    /// Sign in through the browser. The key is limited and expires.
    Login {
        /// Read an API key from standard input instead
        #[arg(long)]
        with_key: bool,
        /// Only print the address
        #[arg(long)]
        no_browser: bool,
    },
    /// Revoke the key of this sign-in and forget it
    Logout,
    /// Show the team, access and budget of the key in use
    Whoami,
    /// List the team's providers and how they are doing
    Providers,
    /// List the models this key can call
    Models {
        /// Include models this key cannot call
        #[arg(long)]
        all: bool,
    },
    /// Show requests, tokens and cost
    Usage {
        #[arg(long, default_value = "24h", value_parser = ["1h", "24h", "7d", "30d"])]
        range: String,
        /// Only this key
        #[arg(long)]
        mine: bool,
    },
    /// Show what the team spent on what, and why it changed
    Costs {
        #[arg(long, default_value = "30d", value_parser = ["1h", "24h", "7d", "30d"])]
        range: String,
        #[arg(long, default_value = "model", value_parser = ["provider", "model", "project",
            "end_user", "status", "endpoint", "workload", "session", "prompt", "source"])]
        by: String,
    },
    /// Show where spending is going: month end, budgets and unusual days
    Forecast,
    /// Show what the semantic cache (experimental) answered, saved and cost
    Cache {
        #[arg(long, default_value_t = 30, value_parser = clap::value_parser!(u8).range(1..=90))]
        days: u8,
    },
    /// Replay past requests under another routing policy. No model is called
    #[command(subcommand)]
    Simulate(simulate::Command),
    /// Send one small request and show what Relay recorded
    Test {
        /// Default: relay/auto, or a model this key can call
        #[arg(long)]
        model: Option<String>,
        /// Agree to a request that costs money
        #[arg(long)]
        yes: bool,
    },
    /// List sessions, or show one in order
    Sessions {
        id: Option<String>,
        #[arg(long, default_value = "24h", value_parser = ["1h", "24h", "7d", "30d"])]
        range: String,
        /// Continue a long session where the last answer ended
        #[arg(long, requires = "id")]
        cursor: Option<String>,
    },
    /// Show how one request was routed, tried and charged
    Request { id: String },
    /// Add usage from another tool's export. It is shown apart and never charged.
    ImportUsage {
        /// A CSV or JSONL file. Only the documented columns are read and sent.
        file: PathBuf,
        /// What produced the file. Together with a record's ID it finds duplicates.
        #[arg(long)]
        source: String,
        /// Check the file and count what is new, without adding it
        #[arg(long)]
        dry_run: bool,
    },
    /// Start a coding agent that uses Relay. Its own configuration stays as it is.
    Launch {
        #[arg(value_enum)]
        agent: Agent,
        /// Default: relay/auto, or a model this key can call
        #[arg(long)]
        model: Option<String>,
        /// Only show the settings, without the key
        #[arg(long, visible_alias = "dry-run")]
        preview: bool,
        /// Agree to a model that costs money with a key that has no budget
        #[arg(long)]
        yes: bool,
        /// Count this session towards a project
        #[arg(long, value_name = "NAME")]
        project: Option<String>,
        /// Arguments for the agent, after `--`
        #[arg(last = true)]
        args: Vec<String>,
    },
}

/// Which server a command talks to.
fn server(named: Option<&str>, dir: Option<&Path>) -> Result<String> {
    if let Some(url) = named {
        return api::server(url);
    }
    if let Ok(stack) = Stack::find(dir)
        && let Some(env) = EnvFile::read(&stack.root)?
    {
        return Ok(stack::local_server(&env));
    }
    Ok(store::last_server()?.unwrap_or_else(|| "http://localhost:8000".into()))
}

fn run(cli: Cli) -> Result<()> {
    let dir = cli.dir.as_deref();
    let stack = || Stack::find(dir);
    let account = || Ok::<_, out::Error>(Account { server: server(cli.server.as_deref(), dir)? });
    match cli.command {
        Command::Init(setup) => stack::init(&stack()?, setup.into()),
        Command::Up { setup, no_build } => stack::up(&stack()?, setup.into(), !no_build),
        Command::Status => stack::status(&stack()?),
        Command::Doctor { report } => stack::doctor(&stack()?, report),
        Command::Down => stack::down(&stack()?),
        Command::Login { with_key, no_browser } => account()?.login(with_key, !no_browser),
        Command::Logout => account()?.logout(),
        Command::Whoami => account()?.whoami(),
        Command::Providers => account()?.providers(),
        Command::Models { all } => account()?.models(all),
        Command::Usage { range, mine } => account()?.usage(&range, mine),
        Command::Costs { range, by } => costs::costs(&account()?, &range, &by),
        Command::Cache { days } => costs::semantic(&account()?, days),
        Command::Forecast => costs::forecast(&account()?),
        Command::Simulate(command) => simulate::run(&account()?, &command),
        Command::Test { model, yes } => account()?.test(model.as_deref(), yes),
        Command::Sessions { id: Some(id), cursor, .. } => {
            account()?.session(&id, cursor.as_deref())
        }
        Command::Sessions { id: None, range, .. } => account()?.sessions(&range),
        Command::Request { id } => account()?.request(&id),
        Command::ImportUsage { file, source, dry_run } => {
            import::import(&account()?, &file, &source, dry_run)
        }
        Command::Launch { agent, model, preview, yes, project, args } => {
            let options = launch::Options { model, preview, yes, project, args };
            match launch::launch(&account()?, agent, &options)? {
                0 => Ok(()),
                code => std::process::exit(code.into()), // the agent's own
            }
        }
    }
}

fn main() -> ExitCode {
    let cli = Cli::parse();
    out::use_json(cli.json);
    match run(cli) {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            error.report();
            ExitCode::from(error.exit as u8)
        }
    }
}
