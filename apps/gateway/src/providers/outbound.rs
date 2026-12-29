//! Which addresses provider calls may reach.
//!
//! The operator decides (environment variables); a team can only pick among what is allowed.
//! Names on the allowlist may resolve to private addresses, because that is how local model
//! servers are reached. A `*` in an entry stands for one label of a name, for providers that give
//! every customer an address; such a name has to lead to the public internet. Any other host
//! needs `RELAY_CUSTOM_ENDPOINTS=public`, HTTPS on the standard port, and public addresses. Addresses are checked when the
//! connection is made, so a name cannot change its answer after it was approved.

use std::{
    collections::HashSet,
    net::{IpAddr, Ipv4Addr, SocketAddr},
    sync::Arc,
};

use reqwest::{
    Url,
    dns::{Addrs, Name, Resolve, Resolving},
};

use crate::config::Settings;

/// Hosts that may be reached without TLS when they are on the allowlist.
const LOCAL: [&str; 4] = ["localhost", "127.0.0.1", "host.docker.internal", "ollama"];

#[derive(Clone, Debug, Default)]
pub struct Outbound {
    /// `host` or `host:port`.
    hosts: HashSet<String>,
    /// Entries of the same list with a `*`.
    patterns: Vec<String>,
    /// Approved by the operator for plain HTTP as well.
    local: HashSet<String>,
    public: bool,
}

impl Outbound {
    pub fn new(settings: &Settings) -> Self {
        let (patterns, hosts): (Vec<_>, Vec<_>) =
            settings.provider_hosts.iter().cloned().partition(|h| h.contains('*'));
        Self {
            hosts: hosts.into_iter().collect(),
            patterns,
            local: settings.provider_local_hosts.clone(),
            public: settings.public_endpoints,
        }
    }

    fn listed(set: &HashSet<String>, host: &str, port: u16) -> bool {
        set.contains(host) || set.contains(&format!("{host}:{port}"))
    }

    pub fn allows(&self, url: &Url) -> bool {
        let Some(host) = url.host_str().map(str::to_lowercase) else { return false };
        let port = url.port_or_known_default().unwrap_or(0);
        // A literal address never passes the resolver.
        let literal = host.trim_matches(['[', ']']).parse().is_ok_and(is_link_local);
        if literal || !url.username().is_empty() || url.password().is_some() {
            return false;
        }
        let local = Self::listed(&self.local, &host, port);
        if local || Self::listed(&self.hosts, &host, port) {
            return url.scheme() == "https"
                || (url.scheme() == "http" && (local || LOCAL.contains(&host.as_str())));
        }
        let named = matches!(url.host(), Some(url::Host::Domain(_)));
        if named && self.patterns.iter().any(|p| matches(p, &host, port)) {
            return url.scheme() == "https";
        }
        self.public && named && url.scheme() == "https" && port == 443
    }

    fn trusts(&self, host: &str) -> bool {
        let named = |entry: &String| entry.split(':').next() == Some(host);
        self.hosts.iter().chain(&self.local).any(named)
    }
}

/// Whether an allowlist entry with a `*` covers this name.
fn matches(pattern: &str, host: &str, port: u16) -> bool {
    let (name, only) = pattern.split_once(':').map_or((pattern, None), |(n, p)| (n, Some(p)));
    let label =
        |l: &str| !l.is_empty() && l.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-');
    only.is_none_or(|p| p == port.to_string())
        && name.split('.').count() == host.split('.').count()
        && name.split('.').zip(host.split('.')).all(|(w, g)| w == g || (w == "*" && label(g)))
}

fn v4_public(ip: Ipv4Addr) -> bool {
    let [a, b, c, _] = ip.octets();
    !(ip.is_private()
        || ip.is_loopback()
        || ip.is_link_local()
        || ip.is_multicast()
        || ip.is_documentation()
        || a == 0
        || a >= 240
        || (a == 100 && (64..128).contains(&b))
        || (a == 192 && b == 0 && c == 0)
        || (a == 198 && (b == 18 || b == 19)))
}

/// True only for addresses on the public internet.
fn is_public(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(ip) => v4_public(ip),
        IpAddr::V6(ip) => {
            if let Some(v4) = ip.to_ipv4_mapped() {
                return v4_public(v4);
            }
            let s = ip.segments();
            // Global unicast is 2000::/3. Inside it, skip documentation and the ranges that
            // embed an IPv4 address (Teredo and 6to4). NAT64 lies outside it.
            (s[0] & 0xe000) == 0x2000
                && !(s[0] == 0x2001 && (s[1] == 0x0db8 || s[1] == 0))
                && s[0] != 0x2002
        }
    }
}

/// Cloud metadata services live here. Never a model server, whatever the allowlist says.
fn is_link_local(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(ip) => ip.is_link_local(),
        IpAddr::V6(ip) => {
            ip.to_ipv4_mapped().is_some_and(|v4| v4.is_link_local())
                || (ip.segments()[0] & 0xffc0) == 0xfe80
        }
    }
}

/// Resolves names and drops the addresses the policy forbids.
pub struct Resolver(pub Arc<Outbound>);

impl Resolve for Resolver {
    fn resolve(&self, name: Name) -> Resolving {
        let policy = self.0.clone();
        Box::pin(async move {
            let host = name.as_str().to_lowercase();
            let trusted = policy.trusts(&host);
            let found = tokio::net::lookup_host((host.as_str(), 0)).await?;
            let allowed: Vec<SocketAddr> = found
                .filter(|a| !is_link_local(a.ip()) && (trusted || is_public(a.ip())))
                .collect();
            if allowed.is_empty() {
                return Err("the host has no address that may be called".into());
            }
            Ok(Box::new(allowed.into_iter()) as Addrs)
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn policy(public: bool) -> Outbound {
        let set = |items: &[&str]| items.iter().map(|s| (*s).to_owned()).collect();
        Outbound {
            hosts: set(&["api.openai.com", "localhost", "models.internal:8443"]),
            patterns: vec!["*.openai.azure.com".into(), "bedrock-runtime.*.amazonaws.com".into()],
            local: set(&["vllm:8000"]),
            public,
        }
    }

    fn allows(public: bool, url: &str) -> bool {
        policy(public).allows(&Url::parse(url).unwrap())
    }

    #[test]
    fn the_allowlist_decides() {
        for good in [
            "https://api.openai.com/v1",
            "http://localhost:1234/v1",
            "https://models.internal:8443/v1",
            "http://vllm:8000/v1",
            "https://contoso.openai.azure.com/openai/v1",
            "https://bedrock-runtime.eu-west-1.amazonaws.com/openai/v1",
        ] {
            assert!(allows(false, good), "{good}");
        }
        for bad in [
            "http://api.openai.com/v1",
            "https://models.internal/v1",
            "http://models.internal:8443/v1",
            "http://vllm:9000/v1",
            "https://example.com/v1",
            "https://user:pass@api.openai.com/v1",
            "ftp://localhost/v1",
            "http://contoso.openai.azure.com/v1",
            "https://openai.azure.com/v1",
            "https://a.b.openai.azure.com/v1",
            "https://contoso.openai.azure.com.evil.example/v1",
            "https://bedrock-runtime.amazonaws.com/v1",
        ] {
            assert!(!allows(false, bad), "{bad}");
        }
    }

    #[test]
    fn a_name_that_only_fits_a_pattern_is_not_trusted_with_private_addresses() {
        assert!(!policy(false).trusts("contoso.openai.azure.com"));
        assert!(policy(false).trusts("api.openai.com"));
    }

    #[test]
    fn public_mode_needs_https_a_name_and_the_standard_port() {
        assert!(allows(true, "https://example.com/v1"));
        for bad in [
            "http://example.com/v1",
            "https://example.com:8443/v1",
            "https://10.0.0.5/v1",
            "https://93.184.216.34/v1",
            "https://[::1]/v1",
        ] {
            assert!(!allows(true, bad), "{bad}");
        }
    }

    #[test]
    fn private_addresses_are_not_public() {
        for private in [
            "10.0.0.1",
            "172.16.0.1",
            "192.168.1.1",
            "127.0.0.1",
            "169.254.169.254",
            "0.0.0.0",
            "100.64.0.1",
            "198.18.0.1",
            "224.0.0.1",
            "255.255.255.255",
            "::1",
            "::",
            "fc00::1",
            "fe80::1",
            "::ffff:10.0.0.1",
            "64:ff9b::a00:1",
            "2002:a00:1::",
            "2001:db8::1",
        ] {
            assert!(!is_public(private.parse().unwrap()), "{private}");
        }
        for public in ["93.184.216.34", "2606:4700::1111", "::ffff:8.8.8.8"] {
            assert!(is_public(public.parse().unwrap()), "{public}");
        }
        assert!(is_link_local("169.254.169.254".parse().unwrap()));
    }
}
