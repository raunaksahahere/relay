//! Shared transport handling for adapters that talk HTTP.

use std::{sync::Arc, time::Duration};

use bytes::BytesMut;
use futures_util::{Stream, StreamExt};
use reqwest::header::HeaderMap;
use serde_json::Value;

use super::{
    CallContext, ErrorClass, ProviderError,
    outbound::{Outbound, Resolver},
    preset::Auth,
};

/// Far above any real answer; stops a broken upstream from filling memory.
const MAX_BODY: usize = 16 * 1024 * 1024;
const MAX_LINE: usize = 4 * 1024 * 1024;
/// The connect timeouts a deployment can choose from. The HTTP client fixes this value when it
/// is built, so there is one client, with its own connection pool, for each.
pub const CONNECT_TIMEOUTS_MS: [i32; 5] = [1000, 2000, 5000, 10_000, 30_000];

pub type Headers = Vec<(&'static str, String)>;
pub type Normalize = fn(u16, &Value, &HeaderMap) -> ProviderError;

#[derive(Clone)]
pub struct Http {
    clients: Arc<[reqwest::Client]>,
    outbound: Arc<Outbound>,
}

/// The header that carries this deployment's credential, if it has one.
fn credential(ctx: &CallContext) -> Option<(&'static str, String)> {
    let key = ctx.api_key.clone().unwrap_or_default();
    Some(match ctx.dialect.auth {
        Auth::None => return None,
        Auth::Bearer => ("authorization", format!("Bearer {key}")),
        Auth::ApiKey => ("api-key", key),
        Auth::XApiKey => ("x-api-key", key),
        Auth::XGoogApiKey => ("x-goog-api-key", key),
    })
}

fn transport_error(e: &reqwest::Error) -> ProviderError {
    // Nothing was sent if the connection was never made, so a repeat is safe.
    if e.is_connect() || e.is_builder() {
        ProviderError::new(ErrorClass::Connection, "Could not connect to the provider")
    } else if e.is_timeout() {
        ProviderError::ambiguous(ErrorClass::Timeout, "Provider did not respond in time")
    } else {
        ProviderError::ambiguous(ErrorClass::Connection, "Connection to the provider was lost")
    }
}

pub fn retry_after(headers: &HeaderMap) -> Option<f64> {
    let number = |name| headers.get(name)?.to_str().ok()?.trim().parse::<f64>().ok();
    number("retry-after-ms")
        .map(|ms| ms / 1000.0)
        .or_else(|| number("retry-after")) // an HTTP date is ignored: these vendors send none
        .filter(|s| s.is_finite())
        .map(|s| s.max(0.0))
}

impl Http {
    pub fn new(outbound: Outbound) -> Result<Self, reqwest::Error> {
        let outbound = Arc::new(outbound);
        let clients = CONNECT_TIMEOUTS_MS.iter().map(|ms| {
            reqwest::Client::builder()
                .user_agent("relay-gateway")
                .connect_timeout(Duration::from_millis(ms.unsigned_abs().into()))
                .pool_max_idle_per_host(100)
                .redirect(reqwest::redirect::Policy::none()) // a redirect could leave the policy
                .retry(reqwest::retry::never()) // the pipeline alone decides what may be repeated
                .no_proxy()
                .dns_resolver(Arc::new(Resolver(outbound.clone())))
                .build()
        });
        Ok(Self { clients: clients.collect::<Result<_, _>>()?, outbound })
    }

    /// The shortest offered timeout that is not below the configured one.
    fn client(&self, ctx: &CallContext) -> &reqwest::Client {
        let found = CONNECT_TIMEOUTS_MS.iter().position(|ms| *ms >= ctx.connect_timeout_ms);
        &self.clients[found.unwrap_or(CONNECT_TIMEOUTS_MS.len() - 1)]
    }

    /// The dashboard checks a base URL when it is saved. This checks it again before a
    /// credential is sent, so the database alone cannot aim the gateway at another host.
    fn url(&self, ctx: &CallContext, path: &str) -> Result<reqwest::Url, ProviderError> {
        let refused =
            || ProviderError::new(ErrorClass::Unsupported, "Provider URL is not on the allowlist");
        let base = ctx.base_url.as_deref().ok_or_else(refused)?;
        let url = reqwest::Url::parse(&format!("{}{path}", base.trim_end_matches('/')))
            .map_err(|_| refused())?;
        if self.outbound.allows(&url) { Ok(url) } else { Err(refused()) }
    }

    async fn send(
        &self,
        path: &str,
        ctx: &CallContext,
        headers: Headers,
        payload: &Value,
        normalize: Normalize,
    ) -> Result<reqwest::Response, ProviderError> {
        let mut request = self.client(ctx).post(self.url(ctx, path)?).json(payload);
        for (name, value) in headers.into_iter().chain(credential(ctx)) {
            request = request.header(name, value);
        }
        let response = request.send().await.map_err(|e| transport_error(&e))?;
        if response.status().is_client_error() || response.status().is_server_error() {
            let (status, headers) = (response.status().as_u16(), response.headers().clone());
            // The status alone decides if the body cannot be read.
            let body = read(response).await.unwrap_or_default();
            let body = serde_json::from_slice(&body).unwrap_or(Value::Null);
            let mut error = normalize(status, &body, &headers);
            // Some servers repeat the key they refuse, in formats no pattern would know.
            if let Some(key) = ctx.api_key.as_deref().filter(|k| k.len() >= 8) {
                error.message = error.message.replace(key, "[redacted]");
            }
            return Err(error);
        }
        Ok(response)
    }

    pub async fn json(
        &self,
        path: &str,
        ctx: &CallContext,
        headers: Headers,
        payload: &Value,
        normalize: Normalize,
    ) -> Result<Value, ProviderError> {
        let response = self.send(path, ctx, headers, payload, normalize).await?;
        let body = read(response).await?;
        serde_json::from_slice(&body).ok().filter(Value::is_object).ok_or_else(|| {
            ProviderError::ambiguous(ErrorClass::Internal, "Provider returned an unreadable body")
        })
    }

    /// Non-empty lines of a streaming response, however the network splits them.
    pub fn lines(
        self,
        path: String,
        ctx: CallContext,
        headers: Headers,
        payload: Value,
        normalize: Normalize,
    ) -> impl Stream<Item = Result<String, ProviderError>> + Send {
        async_stream::try_stream! {
            let response = self.send(&path, &ctx, headers, &payload, normalize).await?;
            let mut body = response.bytes_stream();
            let mut buffer = BytesMut::new();
            let mut searched = 0;
            loop {
                while let Some(end) = buffer[searched..].iter().position(|b| *b == b'\n') {
                    let line = buffer.split_to(searched + end + 1);
                    searched = 0;
                    if let Some(line) = text(&line) {
                        yield line;
                    }
                }
                searched = buffer.len();
                if buffer.len() > MAX_LINE {
                    Err(ProviderError::ambiguous(ErrorClass::Internal, "Provider sent an oversized event"))?;
                }
                match body.next().await {
                    Some(chunk) => buffer.extend_from_slice(&chunk.map_err(|e| transport_error(&e))?),
                    None => break,
                }
            }
            if let Some(line) = text(&buffer) {
                yield line;
            }
        }
    }

    /// The JSON of each `data:` line. Both vendors repeat the event type inside it.
    pub fn sse(
        self,
        path: String,
        ctx: CallContext,
        headers: Headers,
        payload: Value,
        normalize: Normalize,
    ) -> impl Stream<Item = Result<Value, ProviderError>> + Send {
        async_stream::try_stream! {
            let lines = self.lines(path, ctx, headers, payload, normalize);
            tokio::pin!(lines);
            while let Some(line) = lines.next().await {
                let line = line?;
                let Some(data) = line.strip_prefix("data:").map(str::trim) else { continue };
                if data == "[DONE]" {
                    return;
                }
                if let Ok(value @ Value::Object(_)) = serde_json::from_str(data) {
                    yield value;
                }
            }
        }
    }
}

fn text(line: &[u8]) -> Option<String> {
    let line = String::from_utf8_lossy(line);
    let line = line.trim_end_matches(['\r', '\n']);
    (!line.is_empty()).then(|| line.to_owned())
}

async fn read(mut response: reqwest::Response) -> Result<Vec<u8>, ProviderError> {
    let mut out = Vec::new();
    while let Some(chunk) = response.chunk().await.map_err(|e| transport_error(&e))? {
        out.extend_from_slice(&chunk);
        if out.len() > MAX_BODY {
            return Err(ProviderError::ambiguous(
                ErrorClass::Internal,
                "Provider returned an oversized body",
            ));
        }
    }
    Ok(out)
}
