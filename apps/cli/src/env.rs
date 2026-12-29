//! The installation's `.env`: created with new secrets, and never rewritten beyond what is asked.
//!
//! `scripts/setup_env.py` does the same for `make`. A test keeps their lists of secrets equal.

use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};

use base64::{Engine, engine::general_purpose::URL_SAFE, engine::general_purpose::URL_SAFE_NO_PAD};

use crate::out::{Error, Exit, Result};

/// Secrets, and whether an existing `.env` may simply lack them because an older version made it.
/// Inventing one of the others would lock the user out of their own data.
pub const SECRETS: [(&str, bool); 7] = [
    ("POSTGRES_PASSWORD", false),
    ("GRAFANA_ADMIN_PASSWORD", false),
    ("RELAY_SECRET_KEY", false),
    ("RELAY_SESSION_SECRET", true),
    ("RELAY_INTERNAL_KEY", true),
    ("RELAY_GATEWAY_DB_PASSWORD", true),
    ("RELAY_ENCRYPTION_KEYS", false),
];

fn random<const N: usize>() -> Result<[u8; N]> {
    let mut bytes = [0; N];
    getrandom::fill(&mut bytes).map_err(|e| Error::failed(format!("no random numbers: {e}")))?;
    Ok(bytes)
}

fn generate(name: &str) -> Result<String> {
    Ok(match name {
        // Part of a URL, so letters and digits only.
        "POSTGRES_PASSWORD" | "RELAY_GATEWAY_DB_PASSWORD" => {
            random::<24>()?.iter().map(|b| format!("{b:02x}")).collect()
        }
        "RELAY_ENCRYPTION_KEYS" => URL_SAFE.encode(random::<32>()?), // a Fernet key
        _ => URL_SAFE_NO_PAD.encode(random::<48>()?),
    })
}

#[derive(Clone, Debug)]
pub struct EnvFile {
    path: PathBuf,
    text: String,
}

impl EnvFile {
    pub fn path(root: &Path) -> PathBuf {
        root.join(".env")
    }

    pub fn read(root: &Path) -> Result<Option<Self>> {
        let path = Self::path(root);
        match fs::read_to_string(&path) {
            Ok(text) => Ok(Some(Self { path, text })),
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(None),
            Err(e) => Err(Error::failed(format!("cannot read {}: {e}", path.display()))),
        }
    }

    /// The setting, or None when it is missing or empty.
    pub fn get(&self, name: &str) -> Option<&str> {
        self.raw(name).filter(|v| !v.is_empty())
    }

    fn raw(&self, name: &str) -> Option<&str> {
        // The last one wins, as it does for Compose.
        self.text.lines().rev().find_map(|l| l.strip_prefix(name)?.strip_prefix('=')).map(str::trim)
    }

    pub fn is(&self, name: &str, value: &str) -> bool {
        self.get(name) == Some(value)
    }

    pub fn port(&self, name: &str, default: u16) -> u16 {
        self.get(name).and_then(|v| v.parse().ok()).unwrap_or(default)
    }

    pub fn has_profile(&self, profile: &str) -> bool {
        self.get("COMPOSE_PROFILES").is_some_and(|p| p.split(',').any(|p| p.trim() == profile))
    }

    fn set(&mut self, name: &str, value: &str) {
        let line = format!("{name}={value}");
        let is_it = |l: &str| l.strip_prefix(name).is_some_and(|rest| rest.starts_with('='));
        if self.text.lines().any(is_it) {
            let lines: Vec<&str> =
                self.text.lines().map(|l| if is_it(l) { line.as_str() } else { l }).collect();
            self.text = lines.join("\n") + "\n";
        } else {
            self.text = format!("{}\n{line}\n", self.text.trim_end());
        }
    }

    /// Values that must never appear in a report.
    pub fn secret_values(&self) -> Vec<String> {
        self.text
            .lines()
            .filter_map(|l| l.split_once('='))
            .filter(|(name, _)| {
                ["PASSWORD", "SECRET", "KEY", "TOKEN"].iter().any(|word| name.contains(word))
            })
            .flat_map(|(_, value)| value.split(','))
            .map(|v| v.trim().to_string())
            .filter(|v| v.len() >= 6)
            .collect()
    }

    fn write_new(&self) -> Result<()> {
        let mut options = OpenOptions::new();
        options.write(true).create_new(true);
        #[cfg(unix)]
        std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
        options.open(&self.path)?.write_all(self.text.as_bytes())?;
        Ok(())
    }

    /// Replaces the file in one step, so an interruption leaves the old or the new one.
    fn replace(&self) -> Result<()> {
        let draft = Self { path: self.path.with_extension("relay-tmp"), text: self.text.clone() };
        let _ = fs::remove_file(&draft.path);
        draft.write_new()?;
        fs::set_permissions(&draft.path, fs::metadata(&self.path)?.permissions())?;
        fs::rename(&draft.path, &self.path)?;
        Ok(())
    }
}

/// What `init` and `up` may be asked to change. None leaves a setting as it is.
#[derive(Clone, Copy, Debug, Default)]
pub struct Wanted {
    pub demo: bool,
    pub observability: Option<bool>,
    pub web_port: Option<u16>,
    pub api_port: Option<u16>,
}

/// Creates or completes `.env`. Returns it with a description of each change.
pub fn prepare(root: &Path, want: Wanted) -> Result<(EnvFile, Vec<String>)> {
    let mut done = Vec::new();
    let (mut env, fresh) = match EnvFile::read(root)? {
        Some(env) => (env, false),
        None => {
            let text = fs::read_to_string(root.join(".env.example"))
                .map_err(|e| Error::failed(format!("cannot read .env.example: {e}")))?;
            (EnvFile { path: EnvFile::path(root), text }, true)
        }
    };
    let before = env.text.clone();
    let lacking: Vec<&str> = SECRETS
        .iter()
        .filter(|(name, later)| env.get(name).is_none() && !fresh && !later)
        .map(|(name, _)| *name)
        .collect();
    if !lacking.is_empty() {
        return Err(Error::new(
            Exit::Failed,
            "secrets_missing",
            format!("the existing .env has no value for {}", lacking.join(", ")),
            "Restore them from a backup. New ones could not open the existing data.",
        ));
    }
    for (name, _) in SECRETS {
        if env.get(name).is_none() {
            env.set(name, &generate(name)?);
            if !fresh {
                done.push(format!("added {name}"));
            }
        }
    }
    // An install from before observability was optional has it running, and keeps it.
    if env.raw("COMPOSE_PROFILES").is_none() {
        env.set("COMPOSE_PROFILES", "observability");
        done.push("added COMPOSE_PROFILES".into());
    }
    match want.observability.or(fresh.then_some(false)) {
        Some(true) if !env.has_profile("observability") => {
            let others = env.get("COMPOSE_PROFILES").map(|p| format!("{p},")).unwrap_or_default();
            env.set("COMPOSE_PROFILES", &format!("{others}observability"));
            env.set("RELAY_OTEL_ENDPOINT", "http://otel-collector:4317");
            done.push("turned observability on".into());
        }
        Some(false) if env.has_profile("observability") => {
            let others: Vec<String> = env
                .get("COMPOSE_PROFILES")
                .unwrap_or_default()
                .split(',')
                .filter(|p| p.trim() != "observability")
                .map(str::to_string)
                .collect();
            env.set("COMPOSE_PROFILES", &others.join(","));
            env.set("RELAY_OTEL_ENDPOINT", "");
            if !fresh {
                done.push("turned observability off".into());
            }
        }
        _ => {}
    }
    if want.demo && !env.is("RELAY_DEMO_MODE", "true") {
        if env.is("RELAY_ENVIRONMENT", "production") {
            return Err(Error::failed("demo sign-in is not for a production .env"));
        }
        env.set("RELAY_DEMO_MODE", "true");
        done.push("turned demo mode on".into());
    }
    for (port, name, address) in [
        (want.web_port, "WEB_PORT", "RELAY_WEB_ORIGIN"),
        (want.api_port, "API_PORT", "RELAY_PUBLIC_API_URL"),
    ] {
        let Some(port) = port.filter(|p| !env.is(name, &p.to_string())) else { continue };
        env.set(name, &port.to_string());
        // A public address is the operator's own; only the default one follows the port.
        if env.get(address).is_none_or(|a| a.starts_with("http://localhost:")) {
            env.set(address, &format!("http://localhost:{port}"));
        }
        done.push(format!("set {name} to {port}"));
    }
    if fresh {
        env.write_new()?;
        done.insert(0, "created .env with new secrets".into());
    } else if env.text != before {
        env.replace()?;
    }
    Ok((env, done))
}

#[cfg(test)]
mod tests {
    use super::*;

    const EXAMPLE: &str = include_str!("../../../.env.example");

    struct Folder(PathBuf);

    impl Folder {
        fn new() -> Self {
            let name: String = random::<8>().unwrap().iter().map(|b| format!("{b:02x}")).collect();
            let path = std::env::temp_dir().join(format!("relay-cli-{name}"));
            fs::create_dir(&path).unwrap();
            fs::write(path.join(".env.example"), EXAMPLE).unwrap();
            Self(path)
        }
    }

    impl Drop for Folder {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    #[test]
    fn a_new_file_is_complete_private_and_never_changed_again() {
        let dir = Folder::new();
        let (env, done) = prepare(&dir.0, Wanted::default()).unwrap();
        assert_eq!(done, ["created .env with new secrets"]);
        for (name, _) in SECRETS {
            assert!(env.get(name).unwrap().len() >= 24, "{name}");
        }
        assert!(!env.has_profile("observability"));
        assert_eq!(env.raw("RELAY_OTEL_ENDPOINT"), Some(""));
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            let mode = fs::metadata(dir.0.join(".env")).unwrap().permissions().mode();
            assert_eq!(mode & 0o777, 0o600);
        }
        let (again, done) = prepare(&dir.0, Wanted::default()).unwrap();
        assert!(done.is_empty());
        assert_eq!(again.text, env.text);
    }

    #[test]
    fn the_example_lists_the_same_secrets() {
        let section = EXAMPLE.split("# --- application").next().unwrap();
        let named: Vec<&str> = section.lines().filter_map(|l| l.strip_suffix('=')).collect();
        assert_eq!(named, SECRETS.map(|(name, _)| name));
        let script = include_str!("../../../scripts/setup_env.py");
        for (name, later) in SECRETS {
            let count = script.matches(&format!("\"{name}\"")).count();
            assert_eq!(count, if later { 2 } else { 1 }, "{name}");
        }
    }

    #[test]
    fn an_older_file_is_completed_and_keeps_what_it_has() {
        let dir = Folder::new();
        let old = "POSTGRES_PASSWORD=pw\nGRAFANA_ADMIN_PASSWORD=g\nRELAY_SECRET_KEY=s\n\
                   RELAY_ENCRYPTION_KEYS=k\n# mine\nWEB_PORT=3005\n";
        fs::write(dir.0.join(".env"), old).unwrap();
        let (env, _) = prepare(&dir.0, Wanted::default()).unwrap();
        assert!(env.text.starts_with(old));
        assert!(env.get("RELAY_INTERNAL_KEY").is_some());
        assert!(env.has_profile("observability"));
    }

    #[test]
    fn lost_secrets_are_not_invented() {
        let dir = Folder::new();
        fs::write(dir.0.join(".env"), "POSTGRES_PASSWORD=\nRELAY_SECRET_KEY=s\n").unwrap();
        let error = prepare(&dir.0, Wanted::default()).unwrap_err();
        assert_eq!(error.code, "secrets_missing");
        assert_eq!(
            fs::read_to_string(dir.0.join(".env")).unwrap(),
            "POSTGRES_PASSWORD=\nRELAY_SECRET_KEY=s\n"
        );
    }

    #[test]
    fn ports_move_the_default_addresses_only() {
        let dir = Folder::new();
        let want = Wanted { web_port: Some(3100), api_port: Some(8100), ..Default::default() };
        let (env, _) = prepare(&dir.0, want).unwrap();
        assert_eq!(env.get("RELAY_WEB_ORIGIN"), Some("http://localhost:3100"));
        assert_eq!(env.get("RELAY_PUBLIC_API_URL"), Some("http://localhost:8100"));
        let mut public = env.clone();
        public.set("RELAY_WEB_ORIGIN", "https://relay.example");
        public.replace().unwrap();
        let want = Wanted { web_port: Some(3200), ..Default::default() };
        let (env, _) = prepare(&dir.0, want).unwrap();
        assert_eq!(env.get("RELAY_WEB_ORIGIN"), Some("https://relay.example"));
    }

    #[test]
    fn demo_mode_is_refused_in_production() {
        let dir = Folder::new();
        let (mut env, _) = prepare(&dir.0, Wanted::default()).unwrap();
        env.set("RELAY_ENVIRONMENT", "production");
        env.replace().unwrap();
        assert!(prepare(&dir.0, Wanted { demo: true, ..Default::default() }).is_err());
    }
}
