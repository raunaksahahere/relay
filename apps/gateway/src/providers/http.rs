//! Shared transport handling for adapters that talk HTTP.

use std::{collections::HashSet, sync::Arc};

use bytes::BytesMut;
use futures_util::{Stream, StreamExt};
use reqwest::header::HeaderMap;
use serde_json::Value;

use super::{CallContext, ErrorClass, ProviderError};

/// Far above any real answer; stops a broken upstream from filling memory.
const MAX_BODY: usize = 16 * 1024 * 1024;
const MAX_LINE: usize = 4 * 1024 * 1024;
/// Hosts that may be reached without TLS.
const LOCAL: [&str; 4] = ["localhost", "127.0.0.1", "host.docker.internal", "ollama"];

pub type Headers = Vec<(&'static str, String)>;
pub type Normalize = fn(u16, &Value, &HeaderMap) -> ProviderError;

#[derive(Clone)]
pub struct Http {
    client: reqwest::Client,
    hosts: Arc<HashSet<String>>,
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
    pub fn new(client: reqwest::Client, hosts: HashSet<String>) -> Self {
        Self { client, hosts: Arc::new(hosts) }
    }

    /// The dashboard checks a base URL when it is saved. This checks it again before a
    /// credential is sent, so the database alone cannot aim the gateway at another host.
    fn url(&self, ctx: &CallContext, path: &str) -> Result<reqwest::Url, ProviderError> {
        let refused =
            || ProviderError::new(ErrorClass::Unsupported, "Provider URL is not on the allowlist");
        let base = ctx.base_url.as_deref().ok_or_else(refused)?;
        let url = reqwest::Url::parse(&format!("{}{path}", base.trim_end_matches('/')))
            .map_err(|_| refused())?;
        let host = url.host_str().unwrap_or("").to_lowercase();
        let secure =
            url.scheme() == "https" || (url.scheme() == "http" && LOCAL.contains(&host.as_str()));
        let clean = url.username().is_empty() && url.password().is_none();
        if self.hosts.contains(&host) && secure && clean { Ok(url) } else { Err(refused()) }
    }

    async fn send(
        &self,
        path: &str,
        ctx: &CallContext,
        headers: Headers,
        payload: &Value,
        normalize: Normalize,
    ) -> Result<reqwest::Response, ProviderError> {
        let mut request = self.client.post(self.url(ctx, path)?).json(payload);
        for (name, value) in headers {
            request = request.header(name, value);
        }
        let response = request.send().await.map_err(|e| transport_error(&e))?;
        if response.status().is_client_error() || response.status().is_server_error() {
            let (status, headers) = (response.status().as_u16(), response.headers().clone());
            // The status alone decides if the body cannot be read.
            let body = read(response).await.unwrap_or_default();
            let body = serde_json::from_slice(&body).unwrap_or(Value::Null);
            return Err(normalize(status, &body, &headers));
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
        path: &'static str,
        ctx: CallContext,
        headers: Headers,
        payload: Value,
        normalize: Normalize,
    ) -> impl Stream<Item = Result<String, ProviderError>> + Send {
        async_stream::try_stream! {
            let response = self.send(path, &ctx, headers, &payload, normalize).await?;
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
        path: &'static str,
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
