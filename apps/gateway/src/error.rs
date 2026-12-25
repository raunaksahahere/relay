//! One error type and one JSON envelope (OpenAI-compatible) for the whole gateway.

use axum::{
    http::{HeaderMap, HeaderName, HeaderValue, StatusCode, header},
    response::{IntoResponse, Response},
};
use serde_json::{Value, json};

#[derive(Clone, Debug, PartialEq)]
pub struct RelayError {
    pub status: u16,
    pub code: &'static str,
    pub message: String,
    pub kind: &'static str,
    pub param: Option<String>,
    pub headers: Vec<(&'static str, String)>,
    pub details: Option<Value>,
}

impl RelayError {
    pub fn new(status: u16, code: &'static str, message: impl Into<String>) -> Self {
        Self {
            status,
            code,
            message: message.into(),
            kind: "invalid_request_error",
            param: None,
            headers: vec![],
            details: None,
        }
    }

    pub fn bad_request(message: impl Into<String>) -> Self {
        Self::new(400, "invalid_request", message)
    }

    pub fn unavailable(code: &'static str, message: &str) -> Self {
        Self::new(503, code, message).kind("service_unavailable").header("retry-after", "1")
    }

    pub fn internal() -> Self {
        Self::new(500, "internal_error", "Unexpected error").kind("server_error")
    }

    pub fn kind(mut self, kind: &'static str) -> Self {
        self.kind = kind;
        self
    }

    pub fn param(mut self, param: impl Into<String>) -> Self {
        self.param = Some(param.into());
        self
    }

    pub fn details(mut self, details: Value) -> Self {
        self.details = Some(details);
        self
    }

    pub fn header(mut self, name: &'static str, value: impl Into<String>) -> Self {
        self.headers.push((name, value.into()));
        self
    }

    pub fn body(&self, request_id: Option<&str>) -> Value {
        let mut error = json!({
            "message": self.message, "type": self.kind, "param": self.param, "code": self.code,
        });
        if let Some(id) = request_id {
            error["request_id"] = json!(id);
        }
        if let Some(details) = &self.details {
            error["details"] = details.clone();
        }
        json!({ "error": error })
    }
}

pub fn header_map(pairs: &[(&'static str, String)]) -> HeaderMap {
    let mut map = HeaderMap::with_capacity(pairs.len() + 4);
    for (name, value) in pairs {
        if let Ok(value) = HeaderValue::from_str(value) {
            map.insert(HeaderName::from_static(name), value);
        }
    }
    map
}

impl IntoResponse for RelayError {
    fn into_response(self) -> Response {
        let id =
            self.headers.iter().find(|(n, _)| *n == "x-relay-request-id").map(|(_, v)| v.as_str());
        let body = self.body(id).to_string();
        let mut headers = header_map(&self.headers);
        headers.insert(header::CONTENT_TYPE, HeaderValue::from_static("application/json"));
        let status = StatusCode::from_u16(self.status).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR);
        (status, headers, body).into_response()
    }
}
