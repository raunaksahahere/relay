//! Commands for a signed-in client: login, logout, and what its key may see and do.

use std::io::{IsTerminal, Read};
use std::process::{Command, Stdio};
use std::thread::sleep;
use std::time::{Duration, Instant};

use serde_json::{Value, json};

use crate::api::Client;
use crate::out::{self, Error, Exit, Result, clean, money, note, text};
use crate::store;

pub struct Account {
    pub server: String,
}

fn machine() -> String {
    let name = Command::new("hostname").output().ok().filter(|o| o.status.success());
    let name = name.map(|o| String::from_utf8_lossy(&o.stdout).trim().to_string());
    let name: String = name
        .unwrap_or_default()
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || "-.".contains(*c))
        .take(40)
        .collect();
    if name.is_empty() { "Relay CLI".into() } else { format!("Relay CLI on {name}") }
}

fn open_browser(url: &str) -> bool {
    let program = if cfg!(target_os = "macos") { "open" } else { "xdg-open" };
    Command::new(program)
        .arg(url) // holds the short user code, which is no credential
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .is_ok_and(|s| s.success())
}

impl Account {
    pub fn client(&self) -> Result<Client> {
        Ok(Client::new(&self.server, Some(store::key(&self.server)?)))
    }

    /// Signs in through the browser, or with a key given on standard input.
    pub fn login(&self, with_key: bool, browser: bool) -> Result<()> {
        if let Some(old) = store::login(&self.server)? {
            let still_works = store::saved_key(&self.server)?.is_some_and(|key| {
                Client::new(&self.server, Some(key)).get("/api/client/me").is_ok()
            });
            if still_works {
                return Err(Error::new(
                    Exit::Failed,
                    "signed_in",
                    format!("already signed in to {} for {}", self.server, old.team),
                    "Run `relay logout` first.",
                ));
            }
        }
        let (key, me) = if with_key { self.given_key()? } else { self.browser_key(browser)? };
        let field = |v: &Value| v.as_str().unwrap_or_default().to_string();
        let team = field(&me["team"]["name"]);
        let expires = me["key"]["expires_at"].as_str().map(str::to_string);
        let place = store::remember(&self.server, &key, &team, &field(&me["key"]["id"]), expires)?;
        let value = json!({
            "server": self.server, "team": me["team"], "key": me["key"], "stored_in": place,
        });
        out::result(&value, || {
            format!(
                "Signed in to {team}. The key is in {}.\nAccess: {}\nExpires: {}",
                place.describe(),
                list(&me["key"]["scopes"]),
                me["key"]["expires_at"].as_str().unwrap_or("never")
            )
        });
        Ok(())
    }

    fn given_key(&self) -> Result<(String, Value)> {
        if std::io::stdin().is_terminal() {
            return Err(Error::new(
                Exit::Failed,
                "no_input",
                "--with-key reads the key from standard input",
                "For example: relay login --with-key < key.txt",
            ));
        }
        let mut key = String::new();
        std::io::stdin().take(1000).read_to_string(&mut key)?;
        let key = key.trim().to_string();
        let me = Client::new(&self.server, Some(key.clone())).get("/api/client/me")?;
        Ok((key, me))
    }

    fn browser_key(&self, browser: bool) -> Result<(String, Value)> {
        let client = Client::new(&self.server, None);
        let started =
            client.call("POST", "/api/client/login", Some(&json!({"client": machine()})))?;
        let url = started["verification_uri_complete"].as_str().unwrap_or_default();
        note(format!(
            "Approve this sign-in in the dashboard:\n\n  {url}\n\nThe page must show the code {}.",
            text(&started["user_code"])
        ));
        // Only an address of the web kind goes to the system's opener.
        if browser && url.starts_with("http") && !open_browser(url) {
            note("No browser could be opened here. Open the address yourself, on any device.");
        }
        let wait = Duration::from_secs(started["interval"].as_u64().unwrap_or(2).clamp(1, 30));
        let end =
            Instant::now() + Duration::from_secs(started["expires_in"].as_u64().unwrap_or(600));
        while Instant::now() < end {
            sleep(wait);
            let body = json!({"device_code": started["device_code"]});
            let answer = client.send("POST", "/api/client/login/token", Some(&body))?;
            if answer.code() == "login_pending" {
                continue;
            }
            let given = answer.ok()?.body;
            let key = given["key"].as_str().unwrap_or_default().to_string();
            let me = Client::new(&self.server, Some(key.clone())).get("/api/client/me")?;
            return Ok((key, me));
        }
        Err(Error::new(
            Exit::SignedOut,
            "login_expired",
            "nobody approved the sign-in in time",
            "Run `relay login` again.",
        ))
    }

    /// Revokes the key at the server and forgets it here.
    pub fn logout(&self) -> Result<()> {
        if store::login(&self.server)?.is_none() {
            out::result(&json!({"status": "signed_out"}), || "Not signed in.".into());
            return Ok(());
        }
        // Without the environment's key: logging out must never revoke that one.
        let revoked = match store::saved_key(&self.server)? {
            None => true,
            Some(key) => {
                let sent =
                    Client::new(&self.server, Some(key)).send("DELETE", "/api/client/me", None);
                match sent {
                    Ok(answer) => matches!(answer.status, 204 | 401), // 401: already useless
                    Err(_) => false,
                }
            }
        };
        store::forget(&self.server)?;
        if !revoked {
            return Err(Error::new(
                Exit::Unreachable,
                "not_revoked",
                "the key is forgotten here, but the server did not confirm revoking it",
                "Revoke it in the dashboard under API keys.",
            ));
        }
        out::result(&json!({"status": "signed_out", "key": "revoked"}), || {
            format!("Signed out of {}. The key is revoked.", self.server)
        });
        Ok(())
    }

    pub fn whoami(&self) -> Result<()> {
        let me = self.client()?.get("/api/client/me")?;
        out::result(&me, || {
            let key = &me["key"];
            let mut lines = vec![
                format!("Server   {}", self.server),
                format!("Team     {}", text(&me["team"]["name"])),
                format!("Key      {}", text(&key["name"])),
                format!("Access   {}", list(&key["scopes"])),
                format!(
                    "Models   {}",
                    if key["allowed_models"] == json!([]) {
                        "all of the team".into()
                    } else {
                        list(&key["allowed_models"])
                    }
                ),
                format!("Expires  {}", key["expires_at"].as_str().unwrap_or("never")),
            ];
            lines.extend(budget_lines(&me));
            lines.join("\n")
        });
        Ok(())
    }

    pub fn providers(&self) -> Result<()> {
        let found = self.client()?.get("/api/client/providers")?;
        out::result(&found, || {
            let rows: Vec<Vec<String>> = items(&found)
                .map(|p| {
                    let kind = if p["simulated"] == true {
                        "simulated".into()
                    } else {
                        text(&p["provider_name"])
                    };
                    vec![
                        text(&p["slug"]),
                        kind,
                        text(&p["diagnosis"]["status"]),
                        text(&p["models"]),
                        text(&p["requests_24h"]),
                        money(&p["cost_micro_24h"]),
                    ]
                })
                .collect();
            if rows.is_empty() {
                return "No providers yet. Add one in the dashboard under Providers.".into();
            }
            out::table(&["PROVIDER", "TYPE", "STATUS", "MODELS", "REQUESTS 24H", "COST 24H"], &rows)
        });
        Ok(())
    }

    pub fn models(&self, all: bool) -> Result<()> {
        let mut found = self.client()?.get("/api/client/models")?;
        if !all && let Some(list) = found.as_array_mut() {
            list.retain(|m| m["callable"] == true);
        }
        out::result(&found, || {
            let rows: Vec<Vec<String>> = items(&found)
                .map(|m| {
                    let price = |name: &str| {
                        if m["kind"] == "alias" { "-".into() } else { money(&m[name]) }
                    };
                    vec![
                        text(&m["id"]),
                        text(&m["kind"]),
                        text(&m["context_window"]),
                        price("input_micro_per_mtok"),
                        price("output_micro_per_mtok"),
                        text(&m["callable"]),
                    ]
                })
                .collect();
            if rows.is_empty() {
                return "This key can call no model yet. `relay models --all` shows the team's."
                    .into();
            }
            out::table(
                &["MODEL", "KIND", "CONTEXT", "INPUT/MTOK", "OUTPUT/MTOK", "CALLABLE"],
                &rows,
            )
        });
        Ok(())
    }

    pub fn usage(&self, range: &str, mine: bool) -> Result<()> {
        let found = self.client()?.get(&format!("/api/client/usage?range={range}&mine={mine}"))?;
        out::result(&found, || {
            let rows: Vec<Vec<String>> = items(&found["models"])
                .map(|m| {
                    vec![
                        format!("{}/{}", text(&m["provider"]), text(&m["model"])),
                        text(&m["input_tokens"]),
                        text(&m["output_tokens"]),
                        money(&m["cost_micro"]),
                        money(&m["unconfirmed_micro"]),
                    ]
                })
                .collect();
            format!(
                "{} of {}, last {range}: {} requests, {} successful, {}\n\n{}",
                "Usage",
                if mine { "this key" } else { "the team" },
                text(&found["requests"]),
                text(&found["successful"]),
                money(&found["cost_micro"]),
                if rows.is_empty() {
                    "Nothing was charged.".into()
                } else {
                    out::table(&["MODEL", "INPUT", "OUTPUT", "COST", "OF IT ESTIMATED"], &rows)
                }
            )
        });
        Ok(())
    }

    pub fn sessions(&self, range: &str) -> Result<()> {
        let found = self.client()?.get(&format!("/api/client/sessions?range={range}"))?;
        out::result(&found, || {
            let rows: Vec<Vec<String>> = items(&found)
                .map(|s| {
                    vec![
                        text(&s["name"]),
                        text(&s["last_at"]),
                        text(&s["requests"]),
                        text(&s["failed"]),
                        text(&s["models"]),
                        money(&s["cost_micro"]),
                    ]
                })
                .collect();
            if rows.is_empty() {
                return format!("No session in the last {range}.");
            }
            out::table(&["SESSION", "LAST REQUEST", "REQUESTS", "FAILED", "MODELS", "COST"], &rows)
        });
        Ok(())
    }

    /// One session in order, or its latest hundred requests with `--json`'s cursor for more.
    pub fn session(&self, id: &str, cursor: Option<&str>) -> Result<()> {
        let more = cursor.map(|c| format!("?cursor={}", escaped(c))).unwrap_or_default();
        let found = self.client()?.get(&format!("/api/client/sessions/{}{more}", escaped(id)))?;
        out::result(&found, || {
            let rows: Vec<Vec<String>> = items(&found["items"])
                .map(|r| {
                    vec![
                        text(&r["created_at"]),
                        text(&r["id"]),
                        text(&r["served_by"]),
                        text(&r["status"]),
                        items(&r["attempts"]).count().to_string(),
                        r["latency_ms"].as_f64().map_or("-".into(), |ms| format!("{ms:.0} ms")),
                        money(&r["cost_micro"]),
                    ]
                })
                .collect();
            let next = found["next_cursor"].as_str();
            format!(
                "Session {}: {} requests, {} failed, {} in, {} out, {}\n\n{}\n\n{}In the dashboard: {}",
                text(&found["session_id"]),
                text(&found["requests"]),
                text(&found["failed"]),
                text(&found["input_tokens"]),
                text(&found["output_tokens"]),
                money(&found["cost_micro"]),
                out::table(
                    &["TIME", "REQUEST", "ANSWERED BY", "STATUS", "ATTEMPTS", "LATENCY", "COST"],
                    &rows
                ),
                next.map(|c| format!("More: --cursor {c}\n")).unwrap_or_default(),
                text(&found["inspect"])
            )
        });
        Ok(())
    }

    /// Where one request went, what was tried, and what each attempt cost.
    pub fn request(&self, id: &str) -> Result<()> {
        let found = self.client()?.get(&format!("/api/client/requests/{}", escaped(id)))?;
        out::result(&found, || {
            let rows: Vec<Vec<String>> = items(&found["attempts"])
                .map(|a| {
                    vec![
                        text(&a["attempt_no"]),
                        format!("{}/{}", text(&a["provider"]), text(&a["model"])),
                        match a["error_class"].as_str() {
                            Some(why) => format!("{} ({why})", text(&a["status"])),
                            None => text(&a["status"]),
                        },
                        a["latency_ms"].as_f64().map_or("-".into(), |ms| format!("{ms:.0} ms")),
                        money(&a["cost_micro"]),
                        text(&a["cost_status"]),
                    ]
                })
                .collect();
            let attempts = if rows.is_empty() {
                "No provider was called.".into()
            } else {
                out::table(&["#", "TRIED", "RESULT", "LATENCY", "COST", "BASIS"], &rows)
            };
            format!(
                "Asked for {} ({}): {}{}, {}\n\n{attempts}\n\nIn the dashboard: {}",
                text(&found["requested_model"]),
                text(&found["strategy"]),
                text(&found["status"]),
                found["error_code"].as_str().map(|c| format!(" ({c})")).unwrap_or_default(),
                money(&found["cost_micro"]),
                text(&found["inspect"])
            )
        });
        Ok(())
    }

    /// One small request through the gateway, then what Relay recorded about it.
    pub fn test(&self, model: Option<&str>, yes: bool) -> Result<()> {
        let client = self.client()?;
        let me = client.get("/api/client/me")?;
        let known = client.get("/api/client/models")?;
        let model = pick(&known, model)?;
        if costs(&known, &model) && !yes {
            let question =
                format!("{model} is not free. Send one request of at most 32 output tokens?");
            if !std::io::stdin().is_terminal() || out::is_json() {
                return Err(Error::new(Exit::Failed, "confirm", question, "Add --yes to agree."));
            }
            note(format!("{question} [y/N]"));
            let mut answer = String::new();
            std::io::stdin().read_line(&mut answer)?;
            if !matches!(answer.trim(), "y" | "Y" | "yes") {
                return Err(Error::failed("nothing was sent"));
            }
        }
        let body = json!({
            "model": model, "max_tokens": 32,
            "messages": [{"role": "user", "content": "Reply with one short greeting."}],
        });
        let answer = client.send("POST", "/v1/chat/completions", Some(&body))?;
        let id = answer.request_id.clone();
        let link = id.as_ref().map(|id| format!("{}/app/requests?id={id}", text(&me["dashboard"])));
        let answer = answer.ok().map_err(|mut e| {
            if let Some(link) = &link {
                e.fix = format!(
                    "{}Inspect it: {link}",
                    if e.fix.is_empty() { String::new() } else { format!("{} ", e.fix) }
                );
            }
            e
        })?;
        let mut record = Value::Null;
        if let Some(id) = &id {
            // The record is written after the answer was sent.
            for _ in 0..20 {
                let found = client.send("GET", &format!("/api/client/requests/{id}"), None)?;
                if found.status == 200 && found.body["status"] != "in_progress" {
                    record = found.body;
                    break;
                }
                sleep(Duration::from_millis(100));
            }
        }
        let reply = text(&answer.body["choices"][0]["message"]["content"]);
        let value = json!({"model": model, "reply": reply, "request": record, "inspect": link});
        out::result(&value, || {
            let simulated =
                if record["simulated"] == true { " (simulated, not a real model)" } else { "" };
            format!(
                "{}\n\nAnswered by {}/{}{simulated} in {} ms for {} ({}).\nInspect it: {}",
                clean(reply.trim()),
                text(&record["provider"]),
                text(&record["model"]),
                record["latency_ms"].as_f64().map_or("?".into(), |ms| format!("{ms:.0}")),
                money(&record["cost_micro"]),
                text(&record["cost_status"]),
                link.unwrap_or_default()
            )
        });
        Ok(())
    }
}

pub fn budget_lines(me: &Value) -> Vec<String> {
    items(&me["budgets"])
        .map(|b| {
            format!(
                "Budget   {} of {} {}{} (resets {})",
                money(&b["spent_micro"]),
                money(&b["limit_micro"]),
                text(&b["period"]),
                if b["scope"] == "team" { ", whole team" } else { "" },
                text(&b["resets_at"])
            )
        })
        .collect()
}

/// For one part of a path. The server decides what an ID may be.
fn escaped(text: &str) -> String {
    let plain = |b: u8| b.is_ascii_alphanumeric() || b"-_.~".contains(&b);
    text.bytes()
        .map(|b| if plain(b) { char::from(b).to_string() } else { format!("%{b:02X}") })
        .collect()
}

pub fn items(value: &Value) -> impl Iterator<Item = &Value> {
    value.as_array().into_iter().flatten()
}

fn list(value: &Value) -> String {
    items(value).map(text).collect::<Vec<_>>().join(", ")
}

/// The model to try: the one named, else an alias, else any chat model.
pub fn pick(known: &Value, wanted: Option<&str>) -> Result<String> {
    let usable: Vec<&Value> =
        items(known).filter(|m| m["callable"] == true && m["kind"] != "embedding").collect();
    let id = |m: &&Value| m["id"].as_str().unwrap_or_default().to_string();
    if let Some(wanted) = wanted {
        return usable.iter().find(|m| m["id"] == wanted).map(id).ok_or_else(|| {
            Error::new(
                Exit::Failed,
                "model_not_callable",
                format!("this key cannot call {wanted}"),
                "`relay models` lists what it can.",
            )
        });
    }
    let direct = |m: &&&Value| m["kind"] == "chat";
    // An alias without a usable target would only produce a routing error.
    let filled = |m: &&&Value| {
        m["kind"] == "alias"
            && items(&m["models"])
                .any(|t| items(known).any(|d| &d["id"] == t && d["available"] == true))
    };
    let auto = usable.iter().filter(filled).find(|m| m["id"] == "relay/auto");
    auto.or_else(|| usable.iter().find(filled))
        .or_else(|| usable.iter().find(direct))
        .map(id)
        .ok_or_else(|| {
            Error::new(
                Exit::Prerequisite,
                "no_model",
                "this key can call no chat model yet",
                "Connect a provider and enable a model in the dashboard, under Providers.",
            )
        })
}

/// Whether a call could be charged: for an alias, by any target that it can reach.
pub fn costs(known: &Value, model: &str) -> bool {
    let Some(found) = items(known).find(|m| m["id"] == model) else { return true };
    if found["kind"] == "alias" {
        let reachable =
            |t: &&Value| !items(known).any(|d| &d["id"] == *t && d["available"] == false);
        return items(&found["models"])
            .filter(reachable)
            .filter_map(Value::as_str)
            .any(|m| costs(known, m));
    }
    let free = |name: &str| found[name] == 0;
    found["simulated"] != true && !(free("input_micro_per_mtok") && free("output_micro_per_mtok"))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn known() -> Value {
        json!([
            {"id": "relay/auto", "kind": "alias", "models": ["sim/a", "real/b"], "callable": true},
            {"id": "relay/empty", "kind": "alias", "models": ["off/d"], "callable": true},
            {"id": "relay/free", "kind": "alias", "models": ["sim/a", "off/d"], "callable": true},
            {"id": "sim/a", "kind": "chat", "simulated": true, "input_micro_per_mtok": 9,
             "available": true, "callable": true},
            {"id": "real/b", "kind": "chat", "input_micro_per_mtok": 1,
             "output_micro_per_mtok": 0, "available": true, "callable": false},
            {"id": "local/c", "kind": "chat", "input_micro_per_mtok": 0,
             "output_micro_per_mtok": 0, "available": true, "callable": true},
            {"id": "off/d", "kind": "chat", "input_micro_per_mtok": 5, "available": false,
             "callable": false},
            {"id": "local/e", "kind": "embedding", "available": true, "callable": true},
        ])
    }

    #[test]
    fn paid_models_need_a_yes() {
        let known = known();
        for (model, paid) in [
            ("relay/auto", true),
            ("relay/free", false),
            ("sim/a", false),
            ("real/b", true),
            ("local/c", false),
            ("unknown", true),
        ] {
            assert_eq!(costs(&known, model), paid, "{model}");
        }
    }

    #[test]
    fn a_model_that_works_is_picked() {
        let mut known = known();
        assert_eq!(pick(&known, None).unwrap(), "relay/auto");
        assert!(pick(&known, Some("real/b")).is_err());
        assert!(pick(&known, Some("local/e")).is_err());
        known[0]["callable"] = json!(false);
        assert_eq!(pick(&known, None).unwrap(), "relay/free");
        known[2]["callable"] = json!(false);
        assert_eq!(pick(&known, None).unwrap(), "sim/a");
        assert_eq!(pick(&json!([]), None).unwrap_err().code, "no_model");
    }
}
