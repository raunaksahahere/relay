//! The commands that drive Docker, against a simulated `docker` that records its arguments.
#![cfg(unix)]

use std::fs;
use std::net::TcpListener;
use std::os::unix::fs::PermissionsExt;
use std::path::PathBuf;
use std::process::{Command, Output};
use std::sync::atomic::{AtomicU32, Ordering};

use serde_json::Value;

/// `$STATE` holds what the pretended daemon knows.
const DOCKER: &str = r#"#!/bin/sh
echo "$*" >> "$STATE/calls"
case "$*" in
  "info "*) [ ! -e "$STATE/no-daemon" ] ;;
  "compose ps "*) cat "$STATE/ps" 2>/dev/null || true ;;
  "compose up "*) [ ! -e "$STATE/broken" ] ;;
  "compose logs "*) echo "boom password=$(grep ^POSTGRES_PASSWORD= .env | cut -d= -f2)" ;;
  *) echo ok ;;
esac
"#;

struct Fake {
    dir: PathBuf,
    ports: (u16, u16),
}

fn free_port() -> u16 {
    TcpListener::bind("127.0.0.1:0").unwrap().local_addr().unwrap().port()
}

impl Fake {
    fn new() -> Self {
        static NEXT: AtomicU32 = AtomicU32::new(0);
        let n = NEXT.fetch_add(1, Ordering::Relaxed);
        let dir = std::env::temp_dir().join(format!("relay-cli-it-{}-{n}", std::process::id()));
        for folder in ["bin", "state", "checkout/apps/gateway", "config"] {
            fs::create_dir_all(dir.join(folder)).unwrap();
        }
        let docker = dir.join("bin/docker");
        fs::write(&docker, DOCKER).unwrap();
        fs::set_permissions(&docker, fs::Permissions::from_mode(0o755)).unwrap();
        fs::write(dir.join("checkout/docker-compose.yml"), "name: relay\n").unwrap();
        let example = include_str!("../../../.env.example");
        fs::write(dir.join("checkout/.env.example"), example).unwrap();
        Self { dir, ports: (free_port(), free_port()) }
    }

    fn run(&self, args: &[&str]) -> Output {
        let path = format!("{}:/usr/bin:/bin", self.dir.join("bin").display());
        Command::new(env!("CARGO_BIN_EXE_relay"))
            .args(args)
            .current_dir(self.dir.join("checkout/apps"))
            .env_clear()
            .env("PATH", path)
            .env("STATE", self.dir.join("state"))
            .env("XDG_CONFIG_HOME", self.dir.join("config"))
            .output()
            .unwrap()
    }

    fn up(&self, more: &[&str]) -> Output {
        let (web, api) = (self.ports.0.to_string(), self.ports.1.to_string());
        let mut args = vec!["--json", "up", "--web-port", &web, "--api-port", &api];
        args.extend(more);
        self.run(&args)
    }

    fn state(&self, name: &str, content: &str) {
        fs::write(self.dir.join("state").join(name), content).unwrap();
    }

    fn calls(&self) -> String {
        fs::read_to_string(self.dir.join("state/calls")).unwrap_or_default()
    }

    fn env(&self) -> String {
        fs::read_to_string(self.dir.join("checkout/.env")).unwrap()
    }
}

impl Drop for Fake {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.dir);
    }
}

/// Standard output must be exactly one JSON document.
fn json(output: &Output) -> Value {
    serde_json::from_slice(&output.stdout)
        .unwrap_or_else(|e| panic!("{e}: {}", String::from_utf8_lossy(&output.stdout)))
}

#[test]
fn one_command_starts_a_demo_and_can_be_repeated() {
    let fake = Fake::new();
    let first = fake.up(&["--demo"]);
    assert!(first.status.success(), "{first:?}");
    let value = json(&first);
    assert_eq!(value["dashboard"], format!("http://localhost:{}", fake.ports.0));
    assert_eq!((&value["demo"], &value["observability"]), (&true.into(), &false.into()));
    assert!(fake.calls().contains("compose up -d --wait --build"));
    assert!(fake.calls().contains("python -m app.services.demo"));
    let env = fake.env();
    assert!(env.contains("RELAY_DEMO_MODE=true"));
    assert!(fake.up(&["--demo"]).status.success());
    assert_eq!(fake.env(), env, "a second run changes nothing");
}

#[test]
fn an_interrupted_start_continues_with_the_same_secrets() {
    let fake = Fake::new();
    fake.state("broken", "");
    fake.state("ps", r#"{"Service":"gateway","State":"exited","ExitCode":1,"Health":""}"#);
    let failed = fake.up(&[]);
    assert_eq!(failed.status.code(), Some(1));
    assert_eq!(json(&failed)["error"]["code"], "start_failed");
    assert!(json(&failed)["error"]["message"].as_str().unwrap().contains("gateway"));
    let env = fake.env();
    fs::remove_file(fake.dir.join("state/broken")).unwrap();
    assert!(fake.up(&[]).status.success());
    assert_eq!(fake.env(), env);
}

#[test]
fn missing_prerequisites_are_explained() {
    let fake = Fake::new();
    fake.state("no-daemon", "");
    let answer = fake.up(&[]);
    assert_eq!(answer.status.code(), Some(3));
    assert_eq!(json(&answer)["error"]["code"], "docker");
    assert!(!fake.dir.join("checkout/.env").exists(), "nothing is written before the checks");
    fs::remove_file(fake.dir.join("state/no-daemon")).unwrap();

    let other = TcpListener::bind(("127.0.0.1", fake.ports.0)).unwrap();
    let answer = fake.up(&[]);
    assert_eq!(answer.status.code(), Some(3));
    let error = json(&answer)["error"].clone();
    assert_eq!(error["code"], "port_taken");
    assert!(error["message"].as_str().unwrap().contains("WEB_PORT"), "{error}");
    assert!(!fake.calls().contains("compose up"));
    drop(other);

    let elsewhere = fake.run(&["--dir", "/", "status"]);
    assert_eq!(elsewhere.status.code(), Some(3));
    assert_eq!(fake.run(&["nonsense"]).status.code(), Some(2));
}

#[test]
fn stopping_never_touches_the_data() {
    let fake = Fake::new();
    assert!(fake.run(&["down"]).status.success());
    let calls = fake.calls();
    let down = calls.lines().find(|l| l.ends_with(" down")).expect("a plain `down`, last");
    assert!(!down.contains("-v") && !down.contains("--volumes") && !down.contains("--rmi"));
    // Nor can the user ask for it here.
    for flag in ["-v", "--volumes"] {
        assert_eq!(fake.run(&["down", flag]).status.code(), Some(2));
    }
}

#[test]
fn reports_contain_no_secrets() {
    let fake = Fake::new();
    assert!(fake.up(&[]).status.success());
    fake.state("ps", r#"{"Service":"gateway","State":"exited","ExitCode":1,"Health":""}"#);
    for args in [&["--json", "doctor", "--report"][..], &["doctor", "--report"]] {
        let answer = fake.run(args);
        assert_eq!(answer.status.code(), Some(1));
        let text = String::from_utf8_lossy(&answer.stdout).to_string();
        assert!(text.contains("boom password=[redacted]"), "{text}");
        for line in fake.env().lines() {
            let Some((name, value)) = line.split_once('=') else { continue };
            if (name.contains("PASSWORD") || name.contains("KEY") || name.contains("SECRET"))
                && !value.is_empty()
            {
                assert!(!text.contains(value), "{name} is in the report");
            }
        }
    }
}
