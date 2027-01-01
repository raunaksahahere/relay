//! What was spent, why it changed and where it is going. Only reads.

use serde_json::Value;

use crate::account::{Account, items};
use crate::out::{self, Result, difference, money, text};

fn percent(share: &Value) -> String {
    share.as_f64().map_or("-".into(), |s| format!("{:.1}%", s * 100.0))
}

const PARTS: [(&str, &str); 7] = [
    ("volume", "More or fewer requests"),
    ("models", "Other models"),
    ("input", "Input per request"),
    ("output", "Output per request"),
    ("prices", "Prices"),
    ("repeats", "Retries and fallbacks"),
    ("other", "Cache writes, long prompts, estimates"),
];

pub fn costs(account: &Account, range: &str, by: &str) -> Result<()> {
    let found = account.client()?.get(&format!("/api/client/costs?range={range}&by={by}"))?;
    out::result(&found, || {
        let now = &found["current"];
        let rows: Vec<Vec<String>> = items(&found["breakdown"]["rows"])
            .map(|r| {
                let name = match r["state"].as_str() {
                    Some("none") => "(not given)".into(),
                    Some("unavailable") => "(no longer in the log)".into(),
                    _ => text(&r["label"]),
                };
                let cells = [
                    name,
                    money(&r["cost_micro"]),
                    percent(&r["share"]),
                    money(&r["previous_micro"]),
                    text(&r["requests"]),
                    money(&r["unconfirmed_micro"]),
                ];
                cells.to_vec()
            })
            .collect();
        let mut shown = format!(
            "Last {range}: {} for {} requests ({} the period before)\n\
             Confirmed {}, estimated {}, unknown {}. Of it repeated {}, failed {}.\n",
            money(&now["cost_micro"]),
            text(&now["charged_requests"]),
            money(&found["previous"]["cost_micro"]),
            money(&now["metered_micro"]),
            money(&now["estimated_micro"]),
            money(&now["unknown_micro"]),
            money(&now["repeated_micro"]),
            money(&now["failed_micro"]),
        );
        if rows.is_empty() {
            return shown + "\nNothing was charged.";
        }
        let head =
            [by, "cost", "share", "before", "requests", "unconfirmed"].map(str::to_uppercase);
        shown += "\n";
        shown += &out::table(&head.each_ref().map(String::as_str), &rows);
        if found["breakdown"]["rest"]["values"].as_u64() > Some(0) {
            let rest = &found["breakdown"]["rest"];
            shown += &format!("\nand {} more, {}", rest["values"], money(&rest["cost_micro"]));
        }
        let change = &found["change"];
        shown += &format!("\n\nChange: {}", difference(&change["change_micro"]));
        if change["parts"].is_null() {
            return shown + ". Nothing was charged before, so everything is new.";
        }
        let parts: Vec<Vec<String>> = PARTS
            .iter()
            .filter(|(key, _)| change["parts"][key].as_i64() != Some(0))
            .map(|(key, name)| vec![(*name).into(), difference(&change["parts"][key])])
            .collect();
        if !parts.is_empty() {
            shown += "\n";
            shown += &out::table(&["CAUSE", "AMOUNT"], &parts);
        }
        shown
    });
    Ok(())
}

fn month_end(month: &Value) -> String {
    if month["state"] != "estimate" {
        let why = match month["reason"].as_str() {
            Some("no_spending") => "nothing was charged on a complete day",
            Some("few_days") => "there are fewer complete days than it needs",
            Some("few_active_days") => "too few of the last 28 days have charges",
            Some("sparse") => "charges come on fewer than half of the days",
            Some("unknown_charges") => "the real cost of much recent spending is unknown",
            Some("recent_change") => "spending changed abruptly in the last days",
            Some("recent_spike") => "the last week has days far above the usual",
            _ => "forecasts for past days were off by more than a third",
        };
        return format!("{} Reason: {why}.", text(&month["message"]));
    }
    let basis = match month["range_basis"].as_str() {
        Some("past_errors") => {
            "every forecast for a past day would have been within; new ones can fall outside"
        }
        _ => "a scenario from the last week's lower and higher days",
    };
    format!(
        "Month end: about {}, between {} and {} ({basis}).",
        money(&month["expected_micro"]),
        money(&month["low_micro"]),
        money(&month["high_micro"]),
    )
}

pub fn semantic(account: &Account, days: u8) -> Result<()> {
    let found = account.client()?.get(&format!("/api/client/semantic-caches?days={days}"))?;
    out::result(&found, || {
        let rows: Vec<Vec<String>> = items(&found["items"])
            .map(|c| {
                let s = &c["statistics"];
                let of = |name: &str| s["results"][name].as_i64().unwrap_or(0).to_string();
                let paid = |v: &serde_json::Value| if v.is_null() { "-".into() } else { money(v) };
                vec![
                    text(&c["alias"]),
                    text(&c["mode"]),
                    s["asked"].as_i64().unwrap_or(0).to_string(),
                    of("hit"),
                    of("would_hit"),
                    of("abstain"),
                    paid(&s["saved_micro"]),
                    paid(&s["lookup_micro"]),
                    paid(&s["net_micro"]),
                ]
            })
            .collect();
        if rows.is_empty() {
            return "No alias has a semantic cache. An administrator can allow one in Settings."
                .into();
        }
        let head =
            ["ALIAS", "MODE", "ASKED", "HITS", "WOULD HIT", "ABSTAINED", "SAVED", "LOOKUPS", "NET"];
        format!(
            "{}\n\nSavings are estimates: what the stored answers had cost. Whether they were right is not measured.",
            out::table(&head, &rows)
        )
    });
    Ok(())
}

pub fn forecast(account: &Account) -> Result<()> {
    let found = account.client()?.get("/api/client/forecast")?;
    out::result(&found, || {
        let past = &found["history"];
        let mut shown = format!(
            "This month: {}. The last {} complete days (UTC): {}, charged on {} of them.\n{}",
            money(&found["month"]["spent_micro"]),
            text(&past["days"]),
            money(&past["total_micro"]),
            text(&past["active_days"]),
            month_end(&found["month"]),
        );
        let rows: Vec<Vec<String>> = items(&found["budgets"])
            .flat_map(|b| {
                items(&b["thresholds"]).map(move |t| {
                    let when = match t["state"].as_str() {
                        Some("reached") => "reached".into(),
                        Some("expected") => text(&t["at"]),
                        Some("insufficient_history") => "too little history".into(),
                        _ => "not in this period".into(),
                    };
                    let mark = format!("{}% of {}", t["percent"], money(&b["limit_micro"]));
                    vec![text(&b["name"]), money(&b["spent_micro"]), mark, when]
                })
            })
            .collect();
        if !rows.is_empty() {
            shown += "\n\n";
            shown += &out::table(&["BUDGET", "SPENT", "THRESHOLD", "EXPECTED"], &rows);
        }
        for day in items(&found["anomalies"]["days"]) {
            shown += &format!(
                "\n\nUnusual: {} cost {}, usually about {}.",
                text(&day["day"]),
                money(&day["cost_micro"]),
                money(&day["typical_micro"])
            );
        }
        shown
    });
    Ok(())
}
