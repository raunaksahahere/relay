//! Calls to a Relay server. Nothing is retried, so a request can never be sent twice.

use std::sync::Arc;
use std::time::Duration;

use serde_json::{Value, json};
use ureq::Agent;
use ureq::http::Response;
use ureq::tls::{RootCerts, TlsConfig};

use crate::out::{Error, Exit, Result};

pub struct Client {
    agent: Agent,
    pub server: String,
    key: Option<String>,
}

pub struct Answer {
    pub status: u16,
    pub request_id: Option<String>,
    pub body: Value,
}

/// `http://host` of a server address, checked: a key must not cross a network in clear text.
pub fn server(address: &str) -> Result<String> {
    let wrong = |why: &str| {
        Error::new(Exit::Failed, "server_address", format!("{address}: {why}"), "Use https://host.")
    };
    let trimmed = address.trim_end_matches('/');
    let trimmed = trimmed.strip_suffix("/v1").unwrap_or(trimmed);
    let (scheme, rest) = trimmed.split_once("://").ok_or_else(|| wrong("not a URL"))?;
    if rest.is_empty() || rest.contains(['@', '?', '#', ' ']) {
        return Err(wrong("not a plain server address"));
    }
    let host = rest.split('/').next().unwrap_or_default();
    let name = if host.starts_with('[') {
        host.split(']').next().unwrap_or_default().trim_start_matches('[')
    } else {
        host.split(':').next().unwrap_or_default()
    };
    let local = name == "localhost"
        || name.parse::<std::net::IpAddr>().is_ok_and(|address| address.is_loopback());
    match scheme {
        "https" => Ok(trimmed.into()),
        "http" if local => Ok(trimmed.into()),
        "http" => Err(wrong("plain HTTP would show your key to the network")),
        _ => Err(wrong("not an HTTP address")),
    }
}

impl Client {
    pub fn new(server: &str, key: Option<String>) -> Self {
        let tls = TlsConfig::builder()
            .unversioned_rustls_crypto_provider(Arc::new(
                rustls::crypto::aws_lc_rs::default_provider(),
            ))
            .root_certs(RootCerts::PlatformVerifier)
            .build();
        let agent = Agent::config_builder()
            .tls_config(tls)
            .timeout_global(Some(Duration::from_secs(120)))
            .timeout_connect(Some(Duration::from_secs(5)))
            .http_status_as_error(false)
            .max_redirects(0) // a redirect could take the key elsewhere
            .max_redirects_will_error(false)
            .user_agent(concat!("relay-cli/", env!("CARGO_PKG_VERSION")))
            .build()
            .new_agent();
        Self { agent, server: server.into(), key }
    }

    pub fn send(&self, method: &str, path: &str, body: Option<&Value>) -> Result<Answer> {
        let url = format!("{}{path}", self.server);
        let auth = self.key.as_ref().map(|key| format!("Bearer {key}"));
        macro_rules! signed {
            ($request:expr) => {{
                let request = $request;
                match &auth {
                    Some(value) => request.header("authorization", value),
                    None => request,
                }
            }};
        }
        let sent = match (method, body) {
            ("POST", body) => signed!(self.agent.post(&url)).send_json(body.unwrap_or(&json!({}))),
            ("DELETE", _) => signed!(self.agent.delete(&url)).call(),
            _ => signed!(self.agent.get(&url)).call(),
        };
        self.answer(sent)
    }

    fn answer(
        &self,
        sent: std::result::Result<Response<ureq::Body>, ureq::Error>,
    ) -> Result<Answer> {
        let mut response = sent.map_err(|e| {
            Error::new(
                Exit::Unreachable,
                "unreachable",
                format!("cannot reach Relay at {}: {e}", self.server),
                "Start it with `relay up`, or name another server with --server.",
            )
        })?;
        let status = response.status().as_u16();
        let request_id = response
            .headers()
            .get("x-relay-request-id")
            .and_then(|v| v.to_str().ok())
            .map(str::to_string);
        let text = response.body_mut().with_config().limit(20_000_000).read_to_string();
        let parsed = text.ok().and_then(|t| serde_json::from_str::<Value>(&t).ok());
        // A failure needs no body to be a failure. A success without one is not Relay's.
        if parsed.is_none() && (200..300).contains(&status) && status != 204 {
            return Err(Error::new(
                Exit::Failed,
                "http_error",
                format!("{} answered with status {status}, not as Relay does", self.server),
                "Check the server address.",
            ));
        }
        let body = parsed.unwrap_or(Value::Null);
        Ok(Answer { status, request_id, body })
    }

    pub fn call(&self, method: &str, path: &str, body: Option<&Value>) -> Result<Value> {
        Ok(self.send(method, path, body)?.ok()?.body)
    }

    pub fn get(&self, path: &str) -> Result<Value> {
        self.call("GET", path, None)
    }
}

impl Answer {
    pub fn code(&self) -> &str {
        self.body["error"]["code"].as_str().unwrap_or("")
    }

    pub fn ok(self) -> Result<Self> {
        if (200..300).contains(&self.status) {
            return Ok(self);
        }
        let message = self.body["error"]["message"].as_str();
        let message = message.map_or_else(
            || format!("the server answered with status {}, not as Relay does", self.status),
            str::to_string,
        );
        let (exit, fix) = match (self.status, self.code()) {
            (401, _) => (Exit::SignedOut, "Sign in with `relay login`."),
            (403, "scope_missing") => (Exit::SignedOut, "Sign in again and allow this access."),
            (502..=504, "") => (Exit::Unreachable, "See `relay doctor`."),
            _ => (Exit::Failed, ""),
        };
        let code = if self.code().is_empty() { "http_error" } else { self.code() };
        Err(Error::new(exit, code, message, fix))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn keys_do_not_travel_in_clear_text() {
        for good in ["https://relay.example", "http://localhost:8000", "http://[::1]:80"] {
            assert_eq!(server(good).unwrap(), good);
        }
        assert_eq!(server("http://127.0.0.1:8000/v1/").unwrap(), "http://127.0.0.1:8000");
        for bad in [
            "relay.example",
            "http://relay.example",
            "http://localhost.evil.example",
            "http://localhost@evil.example",
            "http://127.0.0.1.evil.example",
            "https://user:pw@relay.example",
            "ftp://localhost",
            "http://",
        ] {
            assert!(server(bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn a_page_that_is_not_relay_is_not_a_success() {
        use std::io::{Read, Write};
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let address = format!("http://{}", listener.local_addr().unwrap());
        std::thread::spawn(move || {
            let (mut peer, _) = listener.accept().unwrap();
            let _ = peer.read(&mut [0; 4096]);
            peer.write_all(b"HTTP/1.1 200 OK\r\ncontent-length: 6\r\n\r\n<html>").unwrap();
        });
        let refused = Client::new(&address, None).send("GET", "/api/client/me", None);
        assert_eq!(refused.err().map(|e| e.code), Some("http_error".to_owned()));
    }
}
