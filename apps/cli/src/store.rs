//! Where the key of a signed-in client is kept: the system's credential store, or a private file.
//!
//! Keys reach the system tools through their standard input. Arguments are visible to every
//! process of the machine.

use std::collections::BTreeMap;
use std::env;
use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::PathBuf;
use std::process::{Command, Stdio};

use serde::{Deserialize, Serialize};

use crate::out::{Error, Exit, Result};

const SERVICE: &str = "relay-cli";

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Place {
    SecretService,
    Keychain,
    File,
}

impl Place {
    pub fn describe(self) -> &'static str {
        match self {
            Self::SecretService => "the system keyring",
            Self::Keychain => "the macOS keychain",
            Self::File => "a private file, because no system credential store answered",
        }
    }
}

/// What is known about a sign-in. No secret, except where the key itself had to go in here.
#[derive(Clone, Debug, Serialize, Deserialize)]
pub struct Login {
    pub place: Place,
    pub team: String,
    pub key_id: String,
    pub expires_at: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    key: Option<String>,
}

#[derive(Default, Serialize, Deserialize)]
struct Saved {
    #[serde(default)]
    logins: BTreeMap<String, Login>,
    #[serde(default)]
    last: Option<String>,
}

pub fn folder() -> Result<PathBuf> {
    let base = env::var_os("XDG_CONFIG_HOME")
        .map(PathBuf::from)
        .filter(|p| p.is_absolute())
        .or_else(|| env::home_dir().map(|home| home.join(".config")))
        .ok_or_else(|| Error::failed("there is no home folder to keep the sign-in in"))?;
    Ok(base.join("relay"))
}

fn load() -> Result<Saved> {
    let path = folder()?.join("logins.json");
    match fs::read_to_string(&path) {
        Ok(text) => serde_json::from_str(&text).map_err(|e| {
            Error::new(
                Exit::Failed,
                "logins_damaged",
                format!("{} cannot be read: {e}", path.display()),
                "Move it away and sign in again.",
            )
        }),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(Saved::default()),
        Err(e) => Err(Error::failed(format!("cannot read {}: {e}", path.display()))),
    }
}

fn save(saved: &Saved) -> Result<()> {
    let folder = folder()?;
    fs::create_dir_all(&folder)?;
    let (path, draft) = (folder.join("logins.json"), folder.join("logins.json.tmp"));
    let _ = fs::remove_file(&draft);
    let mut options = OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
    let text = serde_json::to_string_pretty(saved).map_err(|e| Error::failed(e.to_string()))?;
    options.open(&draft)?.write_all(text.as_bytes())?;
    fs::rename(&draft, &path)?;
    Ok(())
}

/// Runs a credential tool. None when it is absent or refuses.
fn tool(program: &str, args: &[&str], input: &str) -> Option<String> {
    let mut child = Command::new(program)
        .args(args)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .ok()?;
    child.stdin.take()?.write_all(input.as_bytes()).ok()?;
    let done = child.wait_with_output().ok()?;
    done.status.success().then(|| String::from_utf8_lossy(&done.stdout).trim().to_string())
}

/// For `security -i`, which reads commands with shell-like quoting.
fn quoted(text: &str) -> String {
    format!("\"{}\"", text.replace('\\', "\\\\").replace('"', "\\\""))
}

fn put(place: Place, server: &str, key: &str) -> bool {
    let stored = match place {
        Place::SecretService => tool(
            "secret-tool",
            &["store", "--label=Relay CLI", "service", SERVICE, "server", server],
            key,
        ),
        Place::Keychain => tool(
            "security",
            &["-i"],
            &format!(
                "add-generic-password -U -s {SERVICE} -a {} -w {}\n",
                quoted(server),
                quoted(key)
            ),
        ),
        Place::File => return true,
    };
    // Some of these tools succeed without a working store, so what counts is reading it back.
    stored.is_some() && take(place, server).as_deref() == Some(key)
}

fn take(place: Place, server: &str) -> Option<String> {
    match place {
        Place::SecretService => {
            tool("secret-tool", &["lookup", "service", SERVICE, "server", server], "")
        }
        Place::Keychain => {
            tool("security", &["find-generic-password", "-s", SERVICE, "-a", server, "-w"], "")
        }
        Place::File => None,
    }
    .filter(|key| !key.is_empty())
}

pub fn remember(
    server: &str,
    key: &str,
    team: &str,
    id: &str,
    expires: Option<String>,
) -> Result<Place> {
    let system = if cfg!(target_os = "macos") { Place::Keychain } else { Place::SecretService };
    let forced = env::var("RELAY_CREDENTIAL_STORE").is_ok_and(|v| v == "file");
    let place = if !forced && put(system, server, key) { system } else { Place::File };
    let mut saved = load()?;
    saved.logins.insert(
        server.into(),
        Login {
            place,
            team: team.into(),
            key_id: id.into(),
            expires_at: expires,
            key: (place == Place::File).then(|| key.to_string()),
        },
    );
    saved.last = Some(server.into());
    save(&saved)?;
    Ok(place)
}

pub fn login(server: &str) -> Result<Option<Login>> {
    Ok(load()?.logins.remove(server))
}

/// The server signed in to last, for calls from outside a checkout.
pub fn last_server() -> Result<Option<String>> {
    Ok(load()?.last)
}

/// The key for a server: from the environment, which suits CI, or from the sign-in.
pub fn key(server: &str) -> Result<String> {
    if let Some(key) = env::var("RELAY_API_KEY").ok().filter(|k| !k.trim().is_empty()) {
        return Ok(key.trim().into());
    }
    let signed_out = |message: String| {
        Error::new(Exit::SignedOut, "signed_out", message, "Sign in with `relay login`.")
    };
    let login = login(server)?.ok_or_else(|| signed_out(format!("not signed in to {server}")))?;
    let place = login.place.describe();
    saved_key(server)?.ok_or_else(|| signed_out(format!("{place} has no key for {server}")))
}

/// The key of the sign-in, whatever the environment says.
pub fn saved_key(server: &str) -> Result<Option<String>> {
    Ok(login(server)?.and_then(|login| login.key.or_else(|| take(login.place, server))))
}

pub fn forget(server: &str) -> Result<()> {
    let mut saved = load()?;
    if let Some(login) = saved.logins.remove(server) {
        match login.place {
            Place::SecretService => {
                tool("secret-tool", &["clear", "service", SERVICE, "server", server], "");
            }
            Place::Keychain => {
                tool("security", &["delete-generic-password", "-s", SERVICE, "-a", server], "");
            }
            Place::File => {}
        }
    }
    if saved.last.as_deref() == Some(server) {
        saved.last = saved.logins.keys().next().cloned();
    }
    save(&saved)
}
