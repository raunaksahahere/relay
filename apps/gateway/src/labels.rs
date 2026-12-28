//! What a caller says about where a request belongs: a session, a project and an end user.
//!
//! These only group the requests of the team that the API key names. They never choose a team, and
//! they are never metric labels, because there is no limit to how many there are.

use axum::http::HeaderMap;
use uuid::Uuid;

use crate::{crypto::Secrets, error::RelayError};

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Labels {
    pub session: Option<String>,
    pub project: Option<String>,
    /// A keyed digest. What the caller sent is not kept anywhere.
    pub end_user: Option<String>,
}

const SESSION: &str = "x-relay-session-id";
const PROJECT: &str = "x-relay-project";
const END_USER: &str = "x-relay-end-user";
/// Sent by Claude Code on its own, so a value that does not fit is left out and not refused.
const CLAUDE_CODE: &str = "x-claude-code-session-id";

fn plain(value: &str, most: usize) -> bool {
    let ok = |c: char| c.is_ascii_alphanumeric() || "._:-".contains(c);
    value.len() <= most
        && value.starts_with(|c: char| c.is_ascii_alphanumeric())
        && value.chars().all(ok)
}

impl Labels {
    pub fn read(headers: &HeaderMap, team: Uuid, secrets: &Secrets) -> Result<Self, RelayError> {
        let given = |name: &'static str| match headers.get(name) {
            None => Ok(None),
            Some(v) => match v.to_str() {
                Ok(v) if !v.trim().is_empty() => Ok(Some(v.trim())),
                _ => Err(wrong(name, "must be visible ASCII text")),
            },
        };
        let name = |header, most| match given(header)? {
            Some(v) if !plain(v, most) => Err(wrong(
                header,
                &format!("takes up to {most} letters, digits and . _ : - after a letter or digit"),
            )),
            found => Ok(found.map(str::to_owned)),
        };
        let claude = || {
            let sent = headers.get(CLAUDE_CODE)?.to_str().ok()?;
            plain(sent, 80).then(|| sent.to_owned())
        };
        let end_user = match given(END_USER)? {
            Some(v) if v.len() > 256 => return Err(wrong(END_USER, "takes up to 256 characters")),
            found => found.map(|v| secrets.end_user(team, v)),
        };
        Ok(Self {
            session: name(SESSION, 80)?.or_else(claude),
            project: name(PROJECT, 60)?,
            end_user,
        })
    }

    /// A key made for a project or an end user speaks for nobody else.
    pub fn bind(
        &mut self,
        project: Option<String>,
        end_user: Option<String>,
    ) -> Result<(), RelayError> {
        let refused = |code, message: String, header| {
            RelayError::new(403, code, message).kind("permission_error").param(header)
        };
        if let Some(own) = project {
            if self.project.as_ref().is_some_and(|p| *p != own) {
                let message = format!("This key is for the project '{own}'");
                return Err(refused("project_not_allowed", message, PROJECT));
            }
            self.project = Some(own);
        }
        if let Some(own) = end_user {
            if self.end_user.as_ref().is_some_and(|u| *u != own) {
                let message = "This key is for another end user".to_owned();
                return Err(refused("end_user_not_allowed", message, END_USER));
            }
            self.end_user = Some(own);
        }
        Ok(())
    }
}

fn wrong(header: &'static str, why: &str) -> RelayError {
    RelayError::bad_request(format!("{header} {why}")).param(header)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn read(pairs: &[(&'static str, &str)], team: Uuid) -> Result<Labels, RelayError> {
        let key = fernet::Fernet::generate_key();
        let secrets = Secrets::new(&"s".repeat(32), &key, &"i".repeat(32)).unwrap();
        let headers = pairs.iter().map(|(k, v)| {
            (axum::http::HeaderName::from_static(k), v.parse::<axum::http::HeaderValue>().unwrap())
        });
        Labels::read(&headers.collect(), team, &secrets)
    }

    #[test]
    fn end_users_are_not_recognisable_and_differ_between_teams() {
        let (a, b) = (Uuid::new_v4(), Uuid::new_v4());
        let of = |team| read(&[(END_USER, "someone@example.com")], team).unwrap().end_user.unwrap();
        assert_eq!(of(a), of(a));
        assert_ne!(of(a), of(b));
        assert!(of(a).starts_with("eu_") && of(a).len() == 27);
    }

    #[test]
    fn names_are_checked_and_relays_own_header_wins() {
        let team = Uuid::nil();
        let found = read(&[(SESSION, "a-1"), (CLAUDE_CODE, "b"), (PROJECT, "web.app")], team);
        let found = found.unwrap();
        assert_eq!(
            (found.session.as_deref(), found.project.as_deref()),
            (Some("a-1"), Some("web.app"))
        );
        assert_eq!(read(&[(CLAUDE_CODE, "b")], team).unwrap().session.as_deref(), Some("b"));
        assert_eq!(read(&[(CLAUDE_CODE, "<b>")], team).unwrap(), Labels::default());
        for bad in ["<x>", "a b", "-x", &"x".repeat(81)] {
            assert_eq!(read(&[(SESSION, bad)], team).unwrap_err().param.as_deref(), Some(SESSION));
        }
    }
}
