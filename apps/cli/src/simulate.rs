//! What another routing policy would have decided about past requests.

use std::{fs, path::PathBuf, thread, time::Duration};

use clap::{Args, Subcommand};
use serde_json::{Value, json};

use crate::account::{Account, items};
use crate::out::{self, Error, Result, difference, money, text};

#[derive(Subcommand)]
pub enum Command {
    /// Start a simulation
    Start(Box<Start>),
    /// List simulations, or show how far one is
    Status { id: Option<String> },
    /// Show what a simulation found
    Results {
        id: String,
        /// List single requests instead
        #[arg(long, value_parser = ["all", "changed", "lost", "excluded"])]
        show: Option<String>,
        /// Continue a long list after this position
        #[arg(long, default_value_t = 0, requires = "show")]
        after: u32,
    },
    /// Stop a simulation
    Cancel { id: String },
}

#[derive(Args)]
pub struct Start {
    /// The alias whose past requests are replayed
    #[arg(long, default_value = "relay/auto")]
    alias: String,
    /// Try the saved policy with this strategy
    #[arg(long, value_parser = ["priority", "lowest_cost", "lowest_latency", "balanced",
        "weighted_round_robin"], required_unless_present = "policy")]
    strategy: Option<String>,
    /// Try a policy file, as the dashboard exports it. The alias has to be in it
    #[arg(long)]
    policy: Option<PathBuf>,
    /// How many days back
    #[arg(long, default_value_t = 7, value_parser = clap::value_parser!(u32).range(1..=90))]
    days: u32,
    /// Replay at most this many requests
    #[arg(long, default_value_t = 1000, value_parser = clap::value_parser!(u32).range(1..=5000))]
    sample: u32,
    /// The same seed takes the same sample
    #[arg(long, default_value = "relay")]
    seed: String,
    /// Which health and latency to assume
    #[arg(long, default_value = "recorded", value_parser = ["recorded", "current", "neutral"])]
    signals: String,
    /// Take a deployment or model to be down. Can be repeated
    #[arg(long)]
    down: Vec<String>,
    /// Change a price, such as openai/gpt-6-luna=150 for 150%. Can be repeated
    #[arg(long, value_name = "MODEL=PERCENT", value_parser = percent)]
    price: Vec<(String, u32)>,
    /// A spending limit in USD that starts with the first day
    #[arg(long)]
    budget: Option<String>,
    /// Also show the cost if other models wrote this many percent less, and more
    #[arg(long, value_name = "PERCENT", value_parser = clap::value_parser!(u32).range(1..=100))]
    output_change: Option<u32>,
    /// Wait until it is done and show the results
    #[arg(long)]
    wait: bool,
}

fn percent(given: &str) -> std::result::Result<(String, u32), String> {
    let (model, percent) = given.rsplit_once('=').ok_or("write MODEL=PERCENT")?;
    let percent =
        percent.trim_end_matches('%').parse().map_err(|_| "the percentage is a number")?;
    Ok((model.into(), percent))
}

/// The policy of one alias from a policy file.
fn from_file(path: &PathBuf, alias: &str) -> Result<Value> {
    let raw = fs::read_to_string(path)
        .map_err(|e| Error::failed(format!("cannot read {}: {e}", path.display())))?;
    let file: Value = serde_json::from_str(&raw)
        .map_err(|e| Error::failed(format!("{} is not JSON: {e}", path.display())))?;
    let found = items(&file["aliases"]).find(|a| a["alias"] == alias).cloned();
    found.ok_or_else(|| Error::failed(format!("{} has no alias {alias}", path.display())))
}

pub fn run(account: &Account, command: &Command) -> Result<()> {
    match command {
        Command::Start(options) => start(account, options),
        Command::Status { id: Some(id) } => {
            let found = get(account, id)?;
            out::result(&found, || state(&found));
            Ok(())
        }
        Command::Status { id: None } => list(account),
        Command::Results { id, show: None, .. } => {
            let found = get(account, id)?;
            out::result(&found, || report(&found));
            Ok(())
        }
        Command::Results { id, show: Some(show), after } => requests(account, id, show, *after),
        Command::Cancel { id } => {
            account.client()?.call("POST", &format!("{}/cancel", path(id)?), None)?;
            out::result(&json!({"id": id, "status": "cancelled"}), || "Cancelled.".into());
            Ok(())
        }
    }
}

fn path(id: &str) -> Result<String> {
    if id.is_empty() || !id.chars().all(|c| c.is_ascii_hexdigit() || c == '-') {
        return Err(Error::failed(format!("{id} is not the ID of a simulation")));
    }
    Ok(format!("/api/client/simulations/{id}"))
}

fn get(account: &Account, id: &str) -> Result<Value> {
    account.client()?.get(&path(id)?)
}

fn start(account: &Account, o: &Start) -> Result<()> {
    let policy = o.policy.as_ref().map(|p| from_file(p, &o.alias)).transpose()?;
    let prices: serde_json::Map<_, _> =
        o.price.iter().map(|(model, percent)| (model.clone(), json!(percent))).collect();
    let body = json!({
        "alias": o.alias, "strategy": o.strategy, "policy": policy, "days": o.days,
        "sample": o.sample, "seed": o.seed,
        "scenario": {
            "signals": o.signals, "outages": o.down, "price_percent": prices,
            "budget_usd": o.budget, "output_percent": o.output_change,
        },
    });
    let mut found = account.client()?.call("POST", "/api/client/simulations", Some(&body))?;
    if !o.wait {
        out::result(&found, || {
            let id = text(&found["id"]);
            format!("{}\nSee it with: relay simulate results {id}", state(&found))
        });
        return Ok(());
    }
    let id = text(&found["id"]);
    while matches!(found["status"].as_str(), Some("queued" | "running")) {
        out::note(format!("{} of {} requests", text(&found["done"]), text(&found["sampled"])));
        thread::sleep(Duration::from_secs(2));
        found = get(account, &id)?;
    }
    out::result(&found, || report(&found));
    if found["status"] == "completed" {
        return Ok(());
    }
    Err(Error::failed(format!("the simulation ended as {}", text(&found["status"]))))
}

fn list(account: &Account) -> Result<()> {
    let found = account.client()?.get("/api/client/simulations")?;
    out::result(&found, || {
        let rows: Vec<Vec<String>> = items(&found)
            .map(|s| {
                vec![
                    text(&s["id"]),
                    text(&s["name"]),
                    text(&s["status"]),
                    text(&s["sampled"]),
                    difference(&s["delta_micro"]),
                    text(&s["lost"]),
                ]
            })
            .collect();
        if rows.is_empty() {
            return "No simulations. Start one with: relay simulate start --strategy lowest_cost"
                .into();
        }
        out::table(&["ID", "NAME", "STATUS", "REQUESTS", "COST", "NOT SERVED"], &rows)
    });
    Ok(())
}

fn state(s: &Value) -> String {
    let mut shown = format!(
        "{}  {}\n{}: {} of {} requests replayed, from {} to {}, of {} sent to {}",
        text(&s["id"]),
        text(&s["name"]),
        text(&s["status"]),
        text(&s["done"]),
        text(&s["sampled"]),
        text(&s["window_start"]),
        text(&s["window_end"]),
        text(&s["population"]),
        text(&s["alias"]),
    );
    if let Some(reason) = s["stop_reason"].as_str() {
        shown += &format!("\nStopped: {}", reason.replace('_', " "));
    }
    shown
}

fn share(value: &Value) -> String {
    value.as_f64().map_or("-".into(), |s| format!("{:.1}%", s * 100.0))
}

fn report(s: &Value) -> String {
    let r = &s["report"];
    let mut shown = state(s);
    if r.is_null() {
        return shown;
    }
    let (cohort, cost) = (&r["cohort"], &r["cost"]);
    shown += "\n\nAn estimate from past requests. No model was called.";
    shown += match r["confidence"].as_str() {
        Some("insufficient") => " Too few requests to conclude anything.",
        Some("low") => " Few requests, so take it with care.",
        _ => "",
    };
    shown += &format!(
        "\n\nReplayed         {} ({} of the sample)\n\
         Served by neither {}\n\
         Other first model {} ({})\n\
         No longer served {} ({}), and {} newly served\n\
         Has a fallback   {} now, {} then\n",
        text(&cohort["replayed"]),
        share(&cohort["coverage"]),
        text(&r["routable"]["neither"]),
        text(&r["changed"]["requests"]),
        share(&r["changed"]["share"]),
        text(&r["lost"]["requests"]),
        share(&r["lost"]["share"]),
        text(&r["routable"]["only_candidate"]),
        share(&r["baseline"]["fallback_share"]),
        share(&r["candidate"]["fallback_share"]),
    );
    shown += &if cost["matched"].as_u64() == Some(0) {
        "Cost             nothing to compare".to_owned()
    } else {
        format!(
            "Cost             {} now, {} then: {} ({}) over the {} requests that both serve",
            money(&cost["baseline_micro"]),
            money(&cost["candidate_micro"]),
            difference(&cost["delta_micro"]),
            share(&cost["delta_share"]),
            text(&cost["matched"]),
        )
    };
    for s in items(&r["sensitivity"]).filter(|s| s["output_percent"] != 100) {
        shown += &format!(
            "\n  Scenario       {} now, {} then: {}, if other models write {}% of what was written",
            money(&s["baseline_micro"]),
            money(&s["candidate_micro"]),
            difference(&s["delta_micro"]),
            text(&s["output_percent"]),
        );
    }
    let moves: Vec<Vec<String>> = items(&r["changed"]["moves"])
        .take(10)
        .map(|m| {
            let name = |v: &Value| v.as_str().unwrap_or("(not served)").to_owned();
            vec![
                name(&m["from"]),
                name(&m["to"]),
                text(&m["requests"]),
                difference(&m["delta_micro"]),
            ]
        })
        .collect();
    if !moves.is_empty() {
        shown += "\n\n";
        shown += &out::table(&["FROM", "TO", "REQUESTS", "COST"], &moves);
    }
    for (title, list, key) in [
        ("Not served because", &r["lost"]["reasons"], "code"),
        ("Left out because", &cohort["excluded"], "reason"),
        ("Not known", &r["unknown"], "fact"),
    ] {
        let listed: Vec<String> = items(list)
            .map(|e| format!("{} ({})", text(&e[key]).replace('_', " "), text(&e["requests"])))
            .collect();
        if !listed.is_empty() {
            shown += &format!("\n\n{title}: {}", listed.join(", "));
        }
    }
    shown += "\n\nAssumed:";
    for line in items(&r["assumptions"]) {
        shown += &format!("\n- {}", text(line));
    }
    shown
}

fn requests(account: &Account, id: &str, show: &str, after: u32) -> Result<()> {
    let query = format!("{}/requests?show={show}&after={after}&limit=50", path(id)?);
    let found = account.client()?.get(&query)?;
    out::result(&found, || {
        let rows: Vec<Vec<String>> = items(&found["items"])
            .map(|r| {
                let first = |side: &str| match r[side]["ranked"][0].as_str() {
                    Some(model) => model.to_owned(),
                    None if r[side].is_null() => "-".into(),
                    None => "(not served)".into(),
                };
                let why = r["excluded"].as_str().map(|e| e.replace('_', " "));
                vec![
                    text(&r["request_id"]),
                    text(&r["observed"]["served"]),
                    first("baseline"),
                    first("candidate"),
                    money(&r["baseline"]["cost_micro"]),
                    money(&r["candidate"]["cost_micro"]),
                    why.unwrap_or_default(),
                ]
            })
            .collect();
        if rows.is_empty() {
            return "None.".into();
        }
        let head = ["REQUEST", "SERVED BY", "NOW", "THEN", "COST NOW", "THEN", "LEFT OUT"];
        let mut shown = out::table(&head, &rows);
        if !found["next"].is_null() {
            shown += &format!("\n\nMore with --after {}", found["next"]);
        }
        shown
    });
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_price_names_a_model_and_a_percentage() {
        assert_eq!(percent("a/b=150%").unwrap(), ("a/b".into(), 150));
        assert_eq!(percent("a/b=c=0").unwrap(), ("a/b=c".into(), 0));
        assert!(percent("a/b").is_err() && percent("a/b=x").is_err());
    }

    #[test]
    fn a_report_says_what_it_is_worth() {
        let empty = json!({"status": "running", "report": null});
        assert!(!report(&empty).contains("estimate"));
        let done = json!({"status": "completed", "report": {
            "confidence": "insufficient", "cost": {"matched": 0},
            "lost": {"requests": 3, "share": 1.0, "reasons": [{"code": "no_tools", "requests": 3}]},
            "sensitivity": [{"output_percent": 80, "baseline_micro": 9_000_000,
                "candidate_micro": 1_000_000, "delta_micro": -8_000_000}],
            "assumptions": ["Nothing was called."],
        }});
        let shown = report(&done);
        assert!(shown.contains("Too few requests") && shown.contains("nothing to compare"));
        assert!(shown.contains("no tools (3)") && !shown.contains("$0."));
        assert!(shown.contains("write 80% of what was written"));
    }
}
