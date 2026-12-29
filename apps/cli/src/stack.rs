//! The Docker side: starting, stopping and examining an installation.

use std::collections::BTreeMap;
use std::env;
use std::net::{TcpStream, ToSocketAddrs};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::Duration;

use serde_json::{Value, json};

use crate::api::Client;
use crate::env::{EnvFile, SECRETS, Wanted, prepare};
use crate::out::{self, Error, Exit, Result, note, text};

pub struct Stack {
    pub root: PathBuf,
}

struct Ran {
    ok: bool,
    out: String,
    err: String,
}

impl Stack {
    /// The checkout: named by the user, or the closest one above the current folder.
    pub fn find(named: Option<&Path>) -> Result<Self> {
        let is_one =
            |p: &Path| p.join("docker-compose.yml").is_file() && p.join("apps/gateway").is_dir();
        let start = match named {
            Some(path) => path.canonicalize().unwrap_or_else(|_| path.to_path_buf()),
            None => env::current_dir()?,
        };
        let limit = if named.is_some() { 1 } else { usize::MAX };
        start
            .ancestors()
            .take(limit)
            .find(|p| is_one(p))
            .map(|p| Self { root: p.into() })
            .ok_or_else(|| {
                Error::new(
                    Exit::Prerequisite,
                    "no_checkout",
                    format!("{} is not in a checkout of Relay", start.display()),
                    "Run this in a clone of the repository, or name one with --dir.",
                )
            })
    }

    fn command(&self, args: &[&str]) -> Command {
        let mut command = Command::new("docker");
        command.current_dir(&self.root).args(args);
        command
    }

    fn quiet(&self, args: &[&str]) -> Ran {
        match self.command(args).stdin(Stdio::null()).output() {
            Ok(done) => Ran {
                ok: done.status.success(),
                out: String::from_utf8_lossy(&done.stdout).trim().into(),
                err: String::from_utf8_lossy(&done.stderr).trim().into(),
            },
            Err(e) => Ran { ok: false, out: String::new(), err: e.to_string() },
        }
    }

    /// Docker's own progress goes to stderr, so stdout holds only this program's result.
    fn show(&self, args: &[&str]) -> Result<bool> {
        let status = self
            .command(args)
            .stdin(Stdio::null())
            .stdout(std::io::stderr())
            .status()
            .map_err(|e| Error::failed(format!("cannot run docker: {e}")))?;
        Ok(status.success())
    }

    fn need_docker(&self) -> Result<()> {
        let missing = |what: &str, fix: &str| Error::new(Exit::Prerequisite, "docker", what, fix);
        if Command::new("docker").arg("--version").output().is_err() {
            return Err(missing(
                "Docker is not installed",
                "See https://docs.docker.com/get-docker/.",
            ));
        }
        if !self.quiet(&["info", "--format", "{{.ServerVersion}}"]).ok {
            return Err(missing(
                "Docker is installed but does not answer",
                "Start it, and check that you may use it: `docker info`.",
            ));
        }
        if !self.quiet(&["compose", "version"]).ok {
            return Err(missing(
                "Docker Compose v2 is missing",
                "See https://docs.docker.com/compose/install/.",
            ));
        }
        Ok(())
    }

    /// The containers of this installation by service, running or not.
    fn services(&self) -> BTreeMap<String, Value> {
        let ran = self.quiet(&["compose", "ps", "--all", "--format", "json"]);
        ran.out
            .lines()
            .filter_map(|l| serde_json::from_str::<Value>(l).ok())
            .filter_map(|s| Some((s["Service"].as_str()?.to_string(), s)))
            .collect()
    }

    fn ports(env: &EnvFile) -> Vec<(&'static str, u16, &'static str)> {
        let mut all = vec![("WEB_PORT", 3000, "web"), ("API_PORT", 8000, "edge")];
        if env.has_profile("observability") {
            all.extend([
                ("GRAFANA_PORT", 3001, "grafana"),
                ("PROMETHEUS_PORT", 9090, "prometheus"),
                ("JAEGER_PORT", 16686, "jaeger"),
            ]);
        }
        all.into_iter().map(|(name, port, service)| (name, env.port(name, port), service)).collect()
    }

    fn check_ports(env: &EnvFile, services: &BTreeMap<String, Value>) -> Vec<(u16, String, bool)> {
        Self::ports(env)
            .into_iter()
            .filter(|(_, _, service)| !running(services.get(*service)))
            .map(|(name, port, service)| {
                let what = format!("port {port} for {service} (set {name} in .env)");
                (port, what, !answers(port))
            })
            .collect()
    }
}

fn running(service: Option<&Value>) -> bool {
    service.is_some_and(|s| s["State"] == "running")
}

fn healthy(service: &Value) -> bool {
    match service["Service"].as_str() {
        Some("migrate") => service["State"] == "exited" && service["ExitCode"] == 0,
        _ => {
            service["State"] == "running"
                && matches!(service["Health"].as_str(), Some("healthy" | "") | None)
        }
    }
}

/// Whether something listens on a port of this machine, on either address family.
fn answers(port: u16) -> bool {
    ("localhost", port).to_socket_addrs().is_ok_and(|mut found| {
        found.any(|a| TcpStream::connect_timeout(&a, Duration::from_millis(500)).is_ok())
    })
}

pub fn local_server(env: &EnvFile) -> String {
    format!("http://localhost:{}", env.port("API_PORT", 8000))
}

fn dashboard(env: &EnvFile) -> String {
    env.get("RELAY_WEB_ORIGIN")
        .map(|o| o.trim_end_matches('/').to_string())
        .unwrap_or_else(|| format!("http://localhost:{}", env.port("WEB_PORT", 3000)))
}

pub fn init(stack: &Stack, want: Wanted) -> Result<()> {
    let (env, done) = prepare(&stack.root, want)?;
    let value = json!({
        "env_file": EnvFile::path(&stack.root),
        "changes": done,
        "demo": env.is("RELAY_DEMO_MODE", "true"),
        "observability": env.has_profile("observability"),
        "dashboard": dashboard(&env),
        "api": local_server(&env),
    });
    out::result(&value, || {
        let changes = if done.is_empty() {
            "Nothing to change: .env is complete.".into()
        } else {
            done.join("\n")
        };
        format!("{changes}\n\nNext: relay up")
    });
    Ok(())
}

pub fn up(stack: &Stack, want: Wanted, build: bool) -> Result<()> {
    stack.need_docker()?;
    let (env, done) = prepare(&stack.root, want)?;
    done.iter().for_each(note);
    let taken: Vec<String> = Stack::check_ports(&env, &stack.services())
        .into_iter()
        .filter(|(_, _, free)| !free)
        .map(|(_, what, _)| what)
        .collect();
    if !taken.is_empty() {
        return Err(Error::new(
            Exit::Prerequisite,
            "port_taken",
            format!("another program uses {}", taken.join(", ")),
            "Stop it, or choose other ports with --web-port and --api-port.",
        ));
    }
    if build {
        note(
            "Building and starting Relay. The first build takes several minutes; later ones reuse it.",
        );
    }
    let mut args = vec!["compose", "up", "-d", "--wait"];
    args.push(if build { "--build" } else { "--no-build" });
    if !stack.show(&args)? {
        let broken: Vec<String> = stack
            .services()
            .into_iter()
            .filter(|(_, s)| !healthy(s))
            .map(|(name, _)| name)
            .collect();
        let what = if broken.is_empty() {
            "Docker could not build or start Relay".into()
        } else {
            format!("these services did not start: {}", broken.join(", "))
        };
        return Err(Error::new(
            Exit::Failed,
            "start_failed",
            what,
            "Its output is above. Running `relay up` again continues; `relay doctor` examines it.",
        ));
    }
    if env.has_profile("observability") {
        // Reloads a changed configuration. A failure only leaves the old one in place.
        stack.quiet(&["compose", "kill", "-s", "HUP", "prometheus"]);
    }
    let demo = env.is("RELAY_DEMO_MODE", "true");
    if demo
        && !stack.show(&["compose", "exec", "-T", "api", "python", "-m", "app.services.demo"])?
    {
        return Err(Error::failed("Relay runs, but creating the demo data failed"));
    }
    let value = json!({
        "status": "ready",
        "demo": demo,
        "dashboard": dashboard(&env),
        "api": local_server(&env),
        "observability": env.has_profile("observability"),
    });
    out::result(&value, || {
        let mut lines = vec![
            String::from("Relay is ready."),
            String::new(),
            format!("  Dashboard  {}", dashboard(&env)),
            format!("  API        {}/v1", local_server(&env)),
        ];
        if env.has_profile("observability") {
            lines.push(format!("  Grafana    http://localhost:{}", env.port("GRAFANA_PORT", 3001)));
        }
        lines.push(String::new());
        lines.push(if demo {
            "Next: open the dashboard and choose the demo account. Then `relay login` and `relay test`.".into()
        } else {
            "Next: create an account in the dashboard, which guides you to a first request.".into()
        });
        lines.join("\n")
    });
    Ok(())
}

/// Stops and removes the containers. There is deliberately no way to remove the data from here.
pub fn down(stack: &Stack) -> Result<()> {
    stack.need_docker()?;
    let profiles = ["--profile", "observability", "--profile", "ollama"];
    let args: Vec<&str> = ["compose"].into_iter().chain(profiles).chain(["down"]).collect();
    if !stack.show(&args)? {
        return Err(Error::failed("Docker could not stop everything; its output is above"));
    }
    out::result(&json!({"status": "stopped", "data": "kept"}), || {
        "Relay is stopped. Its data is kept, and `relay up` starts it again.".into()
    });
    Ok(())
}

pub fn status(stack: &Stack) -> Result<()> {
    stack.need_docker()?;
    let Some(env) = EnvFile::read(&stack.root)? else {
        return Err(Error::new(
            Exit::Prerequisite,
            "not_set_up",
            "Relay is not set up here",
            "Run `relay up`.",
        ));
    };
    let services = stack.services();
    let ready = !services.is_empty() && ready(&env);
    let rows: Vec<Value> = services
        .iter()
        .map(|(name, s)| {
            json!({"service": name, "state": s["State"], "health": s["Health"], "ok": healthy(s)})
        })
        .collect();
    let value = json!({
        "status": if services.is_empty() { "stopped" } else if ready { "ready" } else { "not_ready" },
        "dashboard": dashboard(&env),
        "api": local_server(&env),
        "services": rows,
    });
    out::result(&value, || {
        if services.is_empty() {
            return "Relay is stopped. Start it with `relay up`.".into();
        }
        let rows: Vec<Vec<String>> = rows
            .iter()
            .map(|r| {
                let health = r["health"].as_str().filter(|h| !h.is_empty());
                let state = if r["service"] == "migrate" && r["ok"] == true {
                    "done".into()
                } else {
                    text(&r["state"])
                };
                vec![text(&r["service"]), state, health.unwrap_or("-").into()]
            })
            .collect();
        format!(
            "{}\n\n{}\n\nDashboard  {}\nAPI        {}/v1",
            if ready { "Relay is ready." } else { "Relay is not ready. `relay doctor` says why." },
            out::table(&["SERVICE", "STATE", "HEALTH"], &rows),
            dashboard(&env),
            local_server(&env)
        )
    });
    if services.is_empty() || ready { Ok(()) } else { std::process::exit(Exit::Failed as i32) }
}

fn ready(env: &EnvFile) -> bool {
    Client::new(&local_server(env), None)
        .send("GET", "/health/ready", None)
        .is_ok_and(|a| a.status == 200)
}

struct Checks(Vec<Value>);

impl Checks {
    fn add(&mut self, ok: bool, what: impl Into<String>, fix: &str) -> bool {
        self.push(if ok { "ok" } else { "fail" }, what.into(), fix);
        ok
    }

    fn push(&mut self, result: &str, what: String, fix: &str) {
        let mut check = json!({"result": result, "check": what});
        if result != "ok" && !fix.is_empty() {
            check["fix"] = json!(fix);
        }
        self.0.push(check);
    }
}

/// Examines an installation. `report` also returns recent log lines, without known secrets.
pub fn doctor(stack: &Stack, report: bool) -> Result<()> {
    let mut checks = Checks(Vec::new());
    let mut logs = Value::Null;
    match stack.need_docker() {
        Ok(()) => {
            checks.add(true, "Docker and Compose answer", "");
            let env = EnvFile::read(&stack.root)?;
            examine(stack, env.as_ref(), &mut checks);
            if report {
                logs = recent_logs(stack, env.as_ref());
            }
        }
        Err(e) => {
            checks.add(false, e.message, &e.fix);
        }
    }
    let failed = checks.0.iter().any(|c| c["result"] == "fail");
    let mut value = json!({
        "status": if failed { "problems" } else { "ok" },
        "cli": env!("CARGO_PKG_VERSION"),
        "system": format!("{}/{}", env::consts::OS, env::consts::ARCH),
        "checks": checks.0,
    });
    if report {
        value["docker"] = json!(stack.quiet(&["version", "--format", "{{.Server.Version}}"]).out);
        value["logs"] = logs;
    }
    out::result(&value, || {
        let mut lines = Vec::new();
        for c in &checks.0 {
            lines.push(format!("{:4}  {}", text(&c["result"]), text(&c["check"])));
            if let Some(fix) = c["fix"].as_str() {
                lines.push(format!("      {fix}"));
            }
        }
        if let Some(logs) = value["logs"].as_object() {
            for (service, log) in logs {
                lines.push(format!("\n--- {service} ---\n{}", text(log)));
            }
        }
        lines.join("\n")
    });
    if failed { std::process::exit(Exit::Failed as i32) } else { Ok(()) }
}

fn examine(stack: &Stack, env: Option<&EnvFile>, checks: &mut Checks) {
    if !checks.add(env.is_some(), ".env exists", "Run `relay init`, or `relay up --demo`.") {
        return;
    }
    let env = env.expect("checked above");
    let missing: Vec<&str> =
        SECRETS.iter().map(|(name, _)| *name).filter(|name| env.get(name).is_none()).collect();
    checks.add(
        missing.is_empty(),
        "all secrets are set",
        &format!("Missing: {}. Run `relay init`.", missing.join(", ")),
    );
    if env.is("RELAY_ENVIRONMENT", "production") {
        checks.add(
            !env.is("RELAY_DEMO_MODE", "true"),
            "demo sign-in is off in production",
            "Set RELAY_DEMO_MODE=false.",
        );
        checks.add(
            env.is("RELAY_COOKIE_SECURE", "true"),
            "secure cookies in production",
            "Set RELAY_COOKIE_SECURE=true.",
        );
        checks.add(
            env.get("RELAY_METRICS_TOKEN").is_some(),
            "metrics need a token in production",
            "Set RELAY_METRICS_TOKEN.",
        );
    }
    #[cfg(unix)]
    if let Ok(found) = std::fs::metadata(EnvFile::path(&stack.root)) {
        use std::os::unix::fs::PermissionsExt;
        if found.permissions().mode() & 0o077 != 0 {
            checks.push("warn", "other users can read .env".into(), "chmod 600 .env");
        }
    }
    checks.add(
        stack.quiet(&["compose", "config", "--quiet"]).ok,
        "the Compose configuration is valid",
        "Run `docker compose config`.",
    );
    let services = stack.services();
    for (_, what, free) in Stack::check_ports(env, &services) {
        checks.add(
            free,
            format!("free: {what}"),
            "Something else listens there. Stop it, or choose another port.",
        );
    }
    if services.is_empty() {
        checks.push("warn", "Relay is not running".into(), "Run `relay up`.");
        return;
    }
    for (name, service) in &services {
        let state = service["Health"]
            .as_str()
            .filter(|h| !h.is_empty())
            .map_or_else(|| text(&service["State"]), str::to_string);
        let state = if name == "migrate" { "the last migration succeeded".into() } else { state };
        checks.add(
            healthy(service),
            format!("{name}: {state}"),
            &format!("docker compose logs {name}"),
        );
    }
    let current = stack.quiet(&["compose", "exec", "-T", "api", "alembic", "current"]);
    checks.add(
        current.ok && current.out.contains("(head)"),
        "the database schema is current",
        "Run `relay up`.",
    );
    checks.add(ready(env), "the public address is ready", "docker compose logs edge gateway api");
}

/// The last lines of services that are not healthy. Every secret of `.env` is replaced, and so
/// is anything that looks like a key.
fn recent_logs(stack: &Stack, env: Option<&EnvFile>) -> Value {
    let secrets = env.map(EnvFile::secret_values).unwrap_or_default();
    let mut found = json!({});
    for (name, service) in stack.services() {
        if healthy(&service) {
            continue;
        }
        let ran = stack.quiet(&[
            "compose",
            "logs",
            "--no-color",
            "--no-log-prefix",
            "--tail",
            "40",
            &name,
        ]);
        found[name] = json!(redact(&format!("{}\n{}", ran.out, ran.err), &secrets));
    }
    found
}

pub fn redact(text: &str, secrets: &[String]) -> String {
    let mut text = text.to_string();
    for secret in secrets {
        text = text.replace(secret, "[redacted]");
    }
    // Then anything with the shape of a credential.
    let mut out = String::with_capacity(text.len());
    let word = |c: char| c.is_ascii_alphanumeric() || "_-.".contains(c);
    let mut rest = text.as_str();
    while let Some(start) = rest.find(word) {
        out.push_str(&rest[..start]);
        rest = &rest[start..];
        let end = rest.find(|c| !word(c)).unwrap_or(rest.len());
        let token = &rest[..end];
        let known = ["sk-", "sk_", "relay_sk_", "gsk_", "AIza", "eyJ", "ghp_", "xai-"];
        let hide = token.len() >= 12 && known.iter().any(|p| token.starts_with(p));
        out.push_str(if hide { "[redacted]" } else { token });
        rest = &rest[end..];
    }
    out + rest
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reports_hold_no_secrets() {
        let secrets = vec!["hunter2hunter2".to_string()];
        let log =
            "pw=hunter2hunter2 key=relay_sk_abcdefabcdef_secret, sk-proj-1234567890 sk-ip fine.";
        assert_eq!(redact(log, &secrets), "pw=[redacted] key=[redacted], [redacted] sk-ip fine.");
        let url = "postgresql://relay:hunter2hunter2@postgres";
        assert_eq!(redact(url, &secrets), "postgresql://relay:[redacted]@postgres");
    }
}
