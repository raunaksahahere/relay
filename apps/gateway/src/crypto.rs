//! API-key digests, provider-credential decryption and internal service tokens.
//!
//! The digest format and Fernet keys are those of the Python API's `security/crypto.py`, so
//! keys and credentials created there work here unchanged.

use anyhow::{Context, Result};
use fernet::{Fernet, MultiFernet};
use hmac::{Hmac, KeyInit, Mac};
use jsonwebtoken::{Algorithm, DecodingKey, Validation};
use serde::Deserialize;
use sha2::{Digest, Sha256};
use subtle::ConstantTimeEq;
use uuid::Uuid;

const API_KEY_PREFIX: &str = "relay_sk_";

pub struct Secrets {
    api_keys: Hmac<Sha256>,
    fernet: MultiFernet,
    internal: DecodingKey,
}

/// What the dashboard API vouches for. One token covers one operation on one exact body.
#[derive(Clone, Debug, Deserialize)]
pub struct InternalClaims {
    #[serde(rename = "sub")]
    pub user_id: Uuid,
    #[serde(rename = "team")]
    pub team_id: Uuid,
    pub op: String,
    #[serde(rename = "body")]
    pub body_sha256: String,
}

impl Secrets {
    pub fn new(secret_key: &str, encryption_keys: &str, internal_key: &str) -> Result<Self> {
        let keys = encryption_keys
            .split(',')
            .map(str::trim)
            .filter(|k| !k.is_empty())
            .map(|k| Fernet::new(k).context("RELAY_ENCRYPTION_KEYS holds an invalid Fernet key"))
            .collect::<Result<Vec<_>>>()?;
        anyhow::ensure!(!keys.is_empty(), "RELAY_ENCRYPTION_KEYS must contain at least one key");
        Ok(Self {
            api_keys: Hmac::new_from_slice(secret_key.as_bytes())?,
            fernet: MultiFernet::new(keys),
            internal: DecodingKey::from_secret(internal_key.as_bytes())?,
        })
    }

    fn api_key_digest(&self, full: &str) -> String {
        let mut mac = self.api_keys.clone();
        mac.update(b"api_key:");
        mac.update(full.as_bytes());
        hex::encode(mac.finalize().into_bytes())
    }

    pub fn verify_api_key(&self, full: &str, stored: &str) -> bool {
        self.api_key_digest(full).as_bytes().ct_eq(stored.as_bytes()).into()
    }

    /// A stable name for an end user that cannot be turned back, different in every team.
    pub fn end_user(&self, team: Uuid, value: &str) -> String {
        let mut mac = self.api_keys.clone();
        mac.update(format!("end_user:{team}:{value}").as_bytes());
        format!("eu_{}", &hex::encode(mac.finalize().into_bytes())[..24])
    }

    /// Names something in shared storage without saying what it is.
    pub fn keyed(&self, purpose: &str, value: &str) -> [u8; 32] {
        let mut mac = self.api_keys.clone();
        mac.update(format!("semantic:{purpose}:").as_bytes());
        mac.update(value.as_bytes());
        mac.finalize().into_bytes().into()
    }

    /// The indexed, public part of a key: `relay_sk_<12 characters>_<secret>`.
    pub fn api_key_lookup(full: &str) -> Option<&str> {
        let (lookup, secret) = full.strip_prefix(API_KEY_PREFIX)?.split_once('_')?;
        (!secret.is_empty() && lookup.chars().count() == 12).then_some(lookup)
    }

    pub fn decrypt(&self, token: &str) -> Option<String> {
        String::from_utf8(self.fernet.decrypt(token).ok()?).ok()
    }

    pub fn internal_claims(&self, token: &str, body: &[u8]) -> Option<InternalClaims> {
        let mut rules = Validation::new(Algorithm::HS256);
        rules.set_issuer(&["relay-api"]);
        rules.set_audience(&["relay-gateway"]);
        rules.set_required_spec_claims(&["exp", "iss", "aud", "sub"]);
        rules.leeway = 5;
        let claims =
            jsonwebtoken::decode::<InternalClaims>(token, &self.internal, &rules).ok()?.claims;
        let digest = hex::encode(Sha256::digest(body));
        bool::from(digest.as_bytes().ct_eq(claims.body_sha256.as_bytes())).then_some(claims)
    }
}

/// Compares two secrets without revealing how much of them matches.
pub fn same(a: &str, b: &str) -> bool {
    a.as_bytes().ct_eq(b.as_bytes()).into()
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::Value;

    fn fixture() -> Value {
        serde_json::from_str(include_str!("../tests/fixtures/crypto.json")).unwrap()
    }

    fn secrets(keys: &str) -> Secrets {
        let f = fixture();
        Secrets::new(f["secret_key"].as_str().unwrap(), keys, &"i".repeat(32)).unwrap()
    }

    #[test]
    fn accepts_keys_issued_by_python() {
        let f = fixture();
        let s = secrets(f["encryption_keys"].as_str().unwrap());
        let (full, digest) =
            (f["api_key"]["full"].as_str().unwrap(), f["api_key"]["digest"].as_str().unwrap());
        assert!(s.verify_api_key(full, digest));
        assert!(!s.verify_api_key(&format!("{full}x"), digest));
        // A digest made for another purpose is not an API key.
        assert!(!s.verify_api_key(full, f["session_digest_of_same_value"].as_str().unwrap()));
    }

    #[test]
    fn finds_the_same_lookup_prefix() {
        for case in fixture()["lookups"].as_array().unwrap() {
            assert_eq!(
                Secrets::api_key_lookup(case[0].as_str().unwrap()),
                case[1].as_str(),
                "{case}"
            );
        }
    }

    #[test]
    fn decrypts_across_key_rotation() {
        let f = fixture();
        let (old, new) = (&f["encrypted_with_old_key"], &f["encrypted_with_new_key"]);
        let both = secrets(f["encryption_keys"].as_str().unwrap());
        assert_eq!(both.decrypt(old.as_str().unwrap()).unwrap(), "sk-disposable-old");
        assert_eq!(both.decrypt(new.as_str().unwrap()).unwrap(), "sk-disposable-new");
        let rotated = secrets(f["only_new_key"].as_str().unwrap());
        assert_eq!(rotated.decrypt(old.as_str().unwrap()), None);
    }

    #[test]
    fn internal_tokens_are_bound_to_issuer_audience_time_and_body() {
        use jsonwebtoken::{EncodingKey, Header, encode};
        let s = secrets(fixture()["only_new_key"].as_str().unwrap());
        let now = chrono::Utc::now().timestamp();
        let sign = |key: &str, change: &dyn Fn(&mut Value)| {
            let mut claims = serde_json::json!({
                "iss": "relay-api", "aud": "relay-gateway", "exp": now + 30,
                "sub": Uuid::nil(), "team": Uuid::nil(), "op": "playground",
                "body": hex::encode(Sha256::digest(b"{}")),
            });
            change(&mut claims);
            encode(&Header::default(), &claims, &EncodingKey::from_secret(key.as_bytes()).unwrap())
                .unwrap()
        };
        let key = "i".repeat(32);
        assert_eq!(s.internal_claims(&sign(&key, &|_| ()), b"{}").unwrap().op, "playground");
        assert!(s.internal_claims(&sign(&key, &|_| ()), b"{ }").is_none(), "another body");
        assert!(s.internal_claims(&sign(&"x".repeat(32), &|_| ()), b"{}").is_none(), "another key");
        assert!(s.internal_claims(&sign(&key, &|c| c["exp"] = (now - 60).into()), b"{}").is_none());
        assert!(s.internal_claims(&sign(&key, &|c| c["aud"] = "other".into()), b"{}").is_none());
        assert!(s.internal_claims(&sign(&key, &|c| c["iss"] = "other".into()), b"{}").is_none());
        assert!(s.internal_claims("", b"{}").is_none());
    }
}
