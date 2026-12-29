//! The public API, and a private listener for the dashboard API and Prometheus.

use std::{
    sync::{Arc, atomic::Ordering},
    time::{Duration, Instant},
};

use axum::{
    Router,
    body::{Body, BodyDataStream},
    extract::{Request, State},
    http::{HeaderMap, HeaderName, HeaderValue, Method, StatusCode, Uri, header},
    middleware::{self, Next},
    response::{IntoResponse, Response},
    routing::{get, post},
};
use bytes::{Bytes, BytesMut};
use chrono::{DateTime, Utc};
use futures_util::StreamExt;
use opentelemetry::{Context, KeyValue, trace::TraceContextExt};
use serde::Deserialize;
use serde_json::{Value, json};
use tower_http::cors::{AllowOrigin, CorsLayer};
use uuid::Uuid;

use crate::{
    app::App,
    config,
    crypto::{self, InternalClaims, Secrets},
    db,
    error::{RelayError, header_map},
    guardrails,
    images::{Detail, Facts, Limits},
    labels::Labels,
    messages, metrics, money,
    pipeline::{self, Input, Principal, Reply, Run, Source, Timing},
    prompts, responses,
    routing::Traits,
    schema::{self, Endpoint},
    snapshot::{Conditions, Policy, Rule, TeamConfig, Weights},
    telemetry,
};

type Shared = State<Arc<App>>;

const BODY_LIMIT_TIME: Duration = Duration::from_secs(30);
const DISCARD_TIME: Duration = Duration::from_secs(5);

pub fn public(app: Arc<App>) -> Router {
    let origins: Vec<HeaderValue> =
        app.settings.cors_origins.iter().filter_map(|o| o.parse().ok()).collect();
    // Like the Python API: browsers get CORS headers only where an operator lists origins.
    let cors = (origins.len() > 1).then(|| {
        CorsLayer::new()
            .allow_origin(AllowOrigin::list(origins))
            .allow_credentials(true)
            .allow_methods([Method::GET, Method::POST])
            .allow_headers([header::AUTHORIZATION, header::CONTENT_TYPE])
    });
    let router = Router::new()
        .route("/v1/chat/completions", post(chat_completions))
        .route("/v1/responses", post(create_response))
        .route("/v1/embeddings", post(embeddings))
        .route("/v1/messages", post(create_message))
        .route("/v1/messages/count_tokens", post(count_tokens))
        .route("/v1/models", get(list_models))
        .route("/health/live", get(live))
        .route("/health/ready", get(ready))
        .fallback(not_found)
        .method_not_allowed_fallback(method_not_allowed)
        .layer(middleware::from_fn(security_headers));
    match cors {
        Some(cors) => router.layer(cors),
        None => router,
    }
    .with_state(app)
}

/// Never routed by the edge proxy. Every /internal call carries a signed service token.
pub fn internal(app: Arc<App>) -> Router {
    Router::new()
        .route("/internal/v1/chat", post(internal_chat))
        .route("/internal/v1/responses", post(internal_response))
        .route("/internal/v1/routing/preview", post(preview))
        .route("/internal/v1/prompts/preview", post(preview_prompt))
        .route("/internal/v1/prompts/split", post(preview_split))
        .route("/internal/v1/guardrails/try", post(try_guardrail))
        .route("/metrics", get(prometheus))
        .route("/health/live", get(live))
        .route("/health/ready", get(ready))
        .fallback(not_found)
        .with_state(app)
}

async fn security_headers(request: Request, next: Next) -> Response {
    let mut response = next.run(request).await;
    let headers = response.headers_mut();
    for (name, value) in [
        (header::X_CONTENT_TYPE_OPTIONS, "nosniff"),
        (header::X_FRAME_OPTIONS, "DENY"),
        (header::REFERRER_POLICY, "no-referrer"),
    ] {
        headers.insert(name, HeaderValue::from_static(value));
    }
    response
}

async fn not_found(uri: Uri) -> Response {
    // Clients that add a trailing slash are sent to the real path, as before.
    let path = uri.path().trim_end_matches('/');
    let routes = [
        "/v1/models",
        "/v1/chat/completions",
        "/v1/responses",
        "/v1/embeddings",
        "/v1/messages",
        "/v1/messages/count_tokens",
    ];
    if path != uri.path() && routes.contains(&path) {
        return (StatusCode::TEMPORARY_REDIRECT, [(header::LOCATION, path.to_owned())])
            .into_response();
    }
    RelayError::new(404, "not_found", "Not Found").into_response()
}

async fn method_not_allowed() -> RelayError {
    RelayError::new(405, "method_not_allowed", "Method Not Allowed")
}

// --- requests ---

fn unreadable() -> RelayError {
    RelayError::new(400, "invalid_json", "Request body is not valid JSON")
}

/// A request body on its way in. The limit applies to bytes actually received, not only to
/// what Content-Length says.
struct Upload {
    body: BodyDataStream,
    declared: Option<usize>,
    read: BytesMut,
}

fn declared(headers: &HeaderMap) -> Option<usize> {
    headers.get(header::CONTENT_LENGTH).and_then(|v| v.to_str().ok()?.parse().ok())
}

impl Upload {
    fn new(headers: &HeaderMap, body: Body) -> Self {
        let declared = declared(headers);
        Self { body: body.into_data_stream(), declared, read: BytesMut::new() }
    }

    /// Reads to the end, or returns false once the body is known to exceed `limit`. What was
    /// read is kept, so a higher limit can be tried next.
    async fn receive(&mut self, limit: usize) -> Result<bool, RelayError> {
        if self.declared.is_some_and(|n| n > limit) || self.read.len() > limit {
            return Ok(false);
        }
        self.read.reserve(self.declared.unwrap_or(0).saturating_sub(self.read.len()));
        let receive = async {
            loop {
                match self.body.next().await {
                    Some(Ok(piece)) => {
                        // One piece may pass the limit; it is needed if a higher one follows.
                        self.read.extend_from_slice(&piece);
                        if self.read.len() > limit {
                            return Ok(false);
                        }
                    }
                    Some(Err(_)) => {
                        return Err(RelayError::bad_request("The request body could not be read"));
                    }
                    None => return Ok(true),
                }
            }
        };
        tokio::time::timeout(BODY_LIMIT_TIME, receive).await.unwrap_or_else(|_| {
            Err(RelayError::new(408, "request_timeout", "The request body arrived too slowly")
                .header("connection", "close"))
        })
    }

    /// Closing with unread data resets the connection, which can destroy the answer before the
    /// client reads it. So whatever the edge proxy lets through is received and thrown away first.
    async fn refuse(mut self, limit: usize) -> RelayError {
        self.read = BytesMut::new();
        let discard = async {
            let mut left = config::EDGE_BODY_BYTES;
            while let Some(Ok(piece)) = self.body.next().await {
                left = left.saturating_sub(piece.len());
                if left == 0 {
                    break;
                }
            }
        };
        let _ = tokio::time::timeout(DISCARD_TIME, discard).await;
        too_large(limit)
    }
}

fn too_large(limit: usize) -> RelayError {
    let message = format!("Request body exceeds {limit} bytes");
    RelayError::new(413, "request_too_large", message).header("connection", "close")
}

async fn read_body(headers: &HeaderMap, body: Body, limit: usize) -> Result<Bytes, RelayError> {
    let mut upload = Upload::new(headers, body);
    if upload.receive(limit).await? {
        return Ok(upload.read.freeze());
    }
    Err(upload.refuse(limit).await)
}

type Parse = fn(&Value, &Limits, &HeaderMap) -> Result<Input, RelayError>;

fn parse_chat(raw: &Value, limits: &Limits, _: &HeaderMap) -> Result<Input, RelayError> {
    schema::parse(raw, limits).map(Input::Chat)
}

fn parse_responses(raw: &Value, limits: &Limits, _: &HeaderMap) -> Result<Input, RelayError> {
    responses::parse(raw, limits).map(Input::Chat)
}

fn parse_messages(raw: &Value, limits: &Limits, headers: &HeaderMap) -> Result<Input, RelayError> {
    messages::parse(raw, limits, headers).map(Input::Chat)
}

fn parse_embeddings(raw: &Value, _: &Limits, _: &HeaderMap) -> Result<Input, RelayError> {
    schema::parse_embeddings(raw).map(Input::Embeddings)
}

/// Reads the JSON and checks what it asks for. Images are checked on a thread of their own,
/// because decompressing them would hold up other requests.
async fn understand(
    app: &App,
    config: &TeamConfig,
    labels: &Labels,
    headers: &HeaderMap,
    raw: Bytes,
    parse: Parse,
    dialect: Endpoint,
) -> Result<Input, RelayError> {
    let prompt = app.prompts.resolve(&raw, config, labels).await?;
    // In a data URL, or as Anthropic's API names the kind of a source.
    const MARKS: [&[u8]; 2] = [b"base64,", b"\"base64\""];
    let (limits, size) = (app.settings.images, raw.len());
    let text_limit = app.settings.max_body_bytes;
    let pictures = size > text_limit || {
        MARKS.iter().any(|mark| raw.windows(mark.len()).any(|w| w == *mark))
    };
    let read = move |headers: &HeaderMap| {
        let mut body: Value = serde_json::from_slice(&raw)
            .map_err(|_| if size > text_limit { too_large(text_limit) } else { unreadable() })?;
        drop(raw);
        let Some((chosen, lines)) = prompt else { return parse(&body, &limits, headers) };
        prompts::insert(&mut body, lines, dialect)?;
        match parse(&body, &limits, headers)? {
            Input::Chat(mut found) => {
                found.prompt = Some(chosen);
                Ok(Input::Chat(found))
            }
            Input::Embeddings(_) => {
                Err(RelayError::bad_request("Embeddings take no prompt").param("relay.prompt"))
            }
        }
    };
    if !pictures {
        return read(headers);
    }
    let headers = headers.clone(); // the thread outlives this borrow
    let turn = app.decoders.clone().acquire_owned().await.map_err(|_| RelayError::internal())?;
    let found = tokio::task::spawn_blocking(move || {
        let _turn = turn;
        read(&headers)
    });
    let found = found.await.map_err(|_| RelayError::internal())??;
    let text_only = !matches!(&found, Input::Chat(body) if body.images().next().is_some());
    if text_only && size > text_limit {
        return Err(too_large(text_limit)); // the higher limit is for images
    }
    Ok(found)
}

#[derive(sqlx::FromRow)]
struct KeyRow {
    id: Uuid,
    team_id: Uuid,
    secret_hash: String,
    scopes: Value,
    allowed_models: Value,
    expires_at: Option<DateTime<Utc>>,
    revoked_at: Option<DateTime<Utc>>,
    /// When the key that made this one ends.
    parent_ends: Option<DateTime<Utc>>,
    quota_key_id: Option<Uuid>,
    project: Option<String>,
    end_user: Option<String>,
    config_version: i32,
}

/// One indexed lookup by public prefix, then a constant-time digest comparison. The row is
/// read for every request, so a committed revocation applies to the next one on any replica.
async fn authenticate(
    app: &Arc<App>,
    headers: &HeaderMap,
    scope: &str,
) -> Result<(Principal, Uuid, i32), RelayError> {
    let invalid = || {
        RelayError::new(401, "invalid_api_key", "Missing, invalid, expired or revoked API key")
            .kind("authentication_error")
            .header("www-authenticate", "Bearer")
    };
    let text = |name| headers.get(name).and_then(|v| v.to_str().ok());
    let bearer = text(header::AUTHORIZATION).and_then(|v| v.split_once(' '));
    let bearer = bearer.filter(|(scheme, _)| scheme.eq_ignore_ascii_case("bearer"));
    // Anthropic's older clients send a key in a header of its own, some of them both.
    let given = [bearer.map(|(_, key)| key), text(HeaderName::from_static("x-api-key"))];
    let known = |key: &str| {
        let key = key.trim();
        Some((key.to_owned(), Secrets::api_key_lookup(key)?.to_owned()))
    };
    let (key, lookup) = given.into_iter().flatten().find_map(known).ok_or_else(invalid)?;
    let row: Option<KeyRow> = db::bounded(
        sqlx::query_as(
            "SELECT k.id, k.team_id, k.secret_hash, k.scopes, k.allowed_models, k.expires_at,
                    k.revoked_at, k.quota_key_id, k.project, k.end_user,
                    CASE WHEN k.parent_id IS NOT NULL THEN
                        (SELECT least(p.revoked_at, p.expires_at) FROM api_keys p
                          WHERE p.id = k.parent_id) END AS parent_ends,
                    t.config_version
             FROM api_keys k JOIN teams t ON t.id = k.team_id
             WHERE k.prefix = $1 AND t.kind = 'standard'",
        )
        .bind(lookup)
        .fetch_optional(&app.db),
    )
    .await
    .map_err(|e| db::refuse(&e, "auth_unavailable", "Authentication store is unavailable"))?;
    let row =
        row.filter(|r| app.secrets.verify_api_key(&key, &r.secret_hash)).ok_or_else(invalid)?;
    let now = Utc::now();
    if [row.revoked_at, row.expires_at, row.parent_ends].into_iter().flatten().any(|end| end <= now)
    {
        return Err(invalid());
    }
    let list = |v: &Value| -> Vec<String> {
        v.as_array().into_iter().flatten().filter_map(|x| x.as_str().map(str::to_owned)).collect()
    };
    if !list(&row.scopes).iter().any(|s| s == scope) {
        let message = format!("This key lacks the '{scope}' scope");
        return Err(RelayError::new(403, "scope_missing", message).kind("permission_error"));
    }
    touch(app, row.id, now);
    let mut labels = Labels::read(headers, row.team_id, &app.secrets)?;
    labels.bind(row.project.clone(), row.end_user)?;
    let principal = Principal {
        labels,
        source: Source::Api,
        api_key_id: Some(row.id),
        quota_keys: [Some(row.id), row.quota_key_id].into_iter().flatten().collect(),
        project: row.project,
        user_id: None,
        allowed_models: list(&row.allowed_models),
    };
    Ok((principal, row.team_id, row.config_version))
}

/// Records when a key was last used, at most once a minute per replica.
fn touch(app: &Arc<App>, key: Uuid, now: DateTime<Utc>) {
    {
        let mut seen = app.last_used.lock().expect("no panics hold this lock");
        if seen.get(&key).is_some_and(|t| t.elapsed() < Duration::from_secs(60)) {
            return;
        }
        seen.put(key, Instant::now());
    }
    let pool = app.db.clone();
    app.tasks.spawn(async move {
        let update = sqlx::query("UPDATE api_keys SET last_used_at = $2 WHERE id = $1")
            .bind(key)
            .bind(now)
            .execute(&pool);
        if let Err(e) = db::bounded(update).await {
            tracing::warn!(error = %e, "last-used time could not be written");
        }
    });
}

fn respond(reply: Result<Reply, RelayError>, dialect: Endpoint) -> Response {
    match reply {
        Ok(Reply::Json(headers, body)) => {
            let mut headers = header_map(&headers);
            headers.insert(header::CONTENT_TYPE, HeaderValue::from_static("application/json"));
            (headers, body.to_string()).into_response()
        }
        Ok(Reply::Stream(headers, stream)) => {
            let mut headers = header_map(&headers);
            let kind = HeaderValue::from_static("text/event-stream; charset=utf-8");
            headers.insert(header::CONTENT_TYPE, kind);
            headers.insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
            headers.insert("x-accel-buffering", HeaderValue::from_static("no"));
            (headers, Body::from_stream(stream)).into_response()
        }
        Err(error) => explain(error, dialect),
    }
}

/// An error in the shape that the endpoint's clients know.
fn explain(error: RelayError, dialect: Endpoint) -> Response {
    if dialect != Endpoint::Messages {
        return error.into_response();
    }
    let id = error.headers.iter().find(|(n, _)| *n == "x-relay-request-id");
    let body = messages::error_body(&error, id.map(|(_, v)| v.as_str()));
    let status = StatusCode::from_u16(error.status).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR);
    (status, header_map(&error.headers), axum::Json(body)).into_response()
}

/// Ends the root span of a request that is refused before the pipeline takes it over.
fn refuse(span: &Context, error: RelayError, dialect: Endpoint) -> Response {
    telemetry::fail(span, error.code);
    span.span().end();
    explain(error, dialect)
}

/// The same permission again: another shape of the same thing.
async fn create_message(state: Shared, request: Request) -> Response {
    serve(state, request, "/v1/messages", "chat", parse_messages).await
}

/// How many tokens a Messages request would have. The provider's own count where the request
/// would go to a deployment that offers one, else an estimate that says so.
async fn count_tokens(State(app): Shared, request: Request) -> Response {
    let (parts, body) = request.into_parts();
    let counted = async {
        let _slot = app.admit_slot()?;
        let (principal, team, version) = authenticate(&app, &parts.headers, "chat").await?;
        let config = app.configs.get(team, version).await?;
        let size = declared(&parts.headers).unwrap_or(app.settings.max_image_body_bytes);
        let limit = app.settings.max_body_bytes;
        let _memory = if size > limit && size <= app.settings.max_image_body_bytes {
            Some(app.admit_body(size)?)
        } else {
            None
        };
        let raw = read_body(&parts.headers, body, app.settings.max_image_body_bytes).await?;
        let parse: Parse =
            |raw, limits, headers| messages::parse_count(raw, limits, headers).map(Input::Chat);
        let labels = &principal.labels;
        let headers = &parts.headers;
        let body =
            understand(&app, &config, labels, headers, raw, parse, Endpoint::Messages).await?;
        let span = Context::new();
        let run = Run::new(principal, config, body, span, Instant::now(), &app.events);
        app.count_tokens(run).await
    };
    match counted.await {
        Ok((tokens, exact)) => {
            let mut body = json!({"input_tokens": tokens});
            if !exact {
                body["relay"] = json!({"estimated": true});
            }
            let source = if exact { "provider" } else { "estimate" };
            ([("x-relay-token-count", source)], axum::Json(body)).into_response()
        }
        Err(error) => explain(error, Endpoint::Messages),
    }
}

async fn chat_completions(state: Shared, request: Request) -> Response {
    serve(state, request, "/v1/chat/completions", "chat", parse_chat).await
}

/// The same permission as Chat Completions: it buys the same thing, generated text.
async fn create_response(state: Shared, request: Request) -> Response {
    serve(state, request, "/v1/responses", "chat", parse_responses).await
}

async fn embeddings(state: Shared, request: Request) -> Response {
    serve(state, request, "/v1/embeddings", "embeddings", parse_embeddings).await
}

async fn serve(
    State(app): Shared,
    request: Request,
    path: &'static str,
    scope: &'static str,
    parse: Parse,
) -> Response {
    let dialect = match path {
        "/v1/messages" => Endpoint::Messages,
        "/v1/responses" => Endpoint::Responses,
        _ => Endpoint::Chat,
    };
    let (parts, body) = request.into_parts();
    let route = KeyValue::new("http.route", path);
    let span = telemetry::root("gateway.request", &parts.headers, vec![route]);
    let mut slot = match app.admit_slot() {
        Ok(slot) => slot,
        Err(error) => return refuse(&span, error, dialect),
    };
    let accepted = async {
        let mut upload = Upload::new(&parts.headers, body);
        let (limit, most) = (app.settings.max_body_bytes, app.settings.max_image_body_bytes);
        if !upload.receive(limit).await? {
            let size = upload.declared.unwrap_or(most);
            if scope != "chat" || size > most {
                return Err(upload.refuse(if scope == "chat" { most } else { limit }).await);
            }
            // Only a caller with a valid key may make the gateway hold more than the usual.
            if let Err(error) = authenticate(&app, &parts.headers, scope).await {
                let _ = upload.refuse(limit).await;
                return Err(error.header("connection", "close"));
            }
            match app.admit_body(size) {
                Ok(memory) => slot.memory = Some(memory),
                Err(error) => {
                    let _ = upload.refuse(limit).await;
                    return Err(error.header("connection", "close"));
                }
            }
            if !upload.receive(most).await? {
                return Err(upload.refuse(most).await);
            }
        }
        let raw = upload.read.freeze();
        let t0 = Instant::now(); // a slow upload is not the gateway's latency
        let authenticated = {
            let _span = telemetry::child(&span, "auth.api_key", vec![]);
            let (principal, team, version) = authenticate(&app, &parts.headers, scope).await?;
            let config = app.configs.get(team, version).await?;
            pipeline::admit(&app, principal.source, &config)?;
            (principal, config)
        };
        let auth_ms = t0.elapsed().as_secs_f64() * 1000.0;
        let (principal, config) = &authenticated;
        let labels = &principal.labels;
        let body = understand(&app, config, labels, &parts.headers, raw, parse, dialect).await?;
        Ok((authenticated, body, t0, auth_ms))
    };
    match accepted.await {
        Ok(((principal, config), body, t0, auth_ms)) => {
            let timing = Timing { span, started: t0, auth_ms };
            respond(pipeline::submit(app, slot, principal, config, body, timing).await, dialect)
        }
        Err(error) => refuse(&span, error, dialect),
    }
}

/// Aliases and direct models this key may use.
async fn list_models(State(app): Shared, headers: HeaderMap) -> Result<Response, RelayError> {
    let (principal, team, version) = authenticate(&app, &headers, "models").await?;
    let config = app.configs.get(team, version).await?;
    let allowed = &principal.allowed_models;
    let mut direct: Vec<_> = config
        .models
        .iter()
        .filter(|m| m.enabled && m.provider.enabled && m.provider.configured())
        .map(|m| (m.reference.as_str(), m.provider.slug.as_str()))
        .collect();
    direct.sort_unstable();
    let names = config
        .policies
        .keys()
        .map(|alias| (alias.as_str(), "relay"))
        .chain(direct)
        .filter(|(name, _)| allowed.is_empty() || allowed.iter().any(|a| a == name));
    if headers.contains_key("anthropic-version") {
        // Anthropic's clients read another shape from the same address.
        let title = |id: &str| {
            let found = config.models.iter().find(|m| m.reference == id);
            found.map_or_else(
                || id.to_owned(),
                |m| format!("{} ({})", m.upstream_id, m.provider.name),
            )
        };
        let data: Vec<_> = names
            .map(|(id, _)| {
                json!({"type": "model", "id": id, "display_name": title(id),
                       "created_at": "1970-01-01T00:00:00Z"})
            })
            .collect();
        let end = |m: Option<&Value>| m.map(|m| m["id"].clone());
        let (first, last) = (end(data.first()), end(data.last()));
        let page = json!({"data": data, "has_more": false, "first_id": first, "last_id": last});
        return Ok(axum::Json(page).into_response());
    }
    let data: Vec<_> = names
        .map(|(id, owner)| json!({"id": id, "object": "model", "created": 0, "owned_by": owner}))
        .collect();
    Ok(axum::Json(json!({"object": "list", "data": data})).into_response())
}

// --- private endpoints ---

/// Verifies who the dashboard API says is acting, for which team and operation, and that the
/// body is the one it signed. The team's kind and version are read here, not taken on trust.
async fn vouched(
    app: &App,
    headers: &HeaderMap,
    body: Body,
) -> Result<(InternalClaims, Arc<TeamConfig>, Bytes), RelayError> {
    let raw = read_body(headers, body, app.settings.max_image_body_bytes).await?;
    let token = headers.get(header::AUTHORIZATION).and_then(|v| v.to_str().ok()).unwrap_or("");
    let claims = token.strip_prefix("Bearer ").and_then(|t| app.secrets.internal_claims(t, &raw));
    let claims = claims.ok_or_else(|| {
        RelayError::new(401, "service_token_invalid", "Missing or invalid service token")
            .kind("authentication_error")
    })?;
    let query =
        sqlx::query_scalar("SELECT config_version FROM teams WHERE id = $1").bind(claims.team_id);
    let version: Option<i32> = db::bounded(query.fetch_optional(&app.db))
        .await
        .map_err(|e| db::refuse(&e, "dependency_unavailable", "A backing store is unavailable"))?;
    let version = version.ok_or_else(|| RelayError::new(404, "not_found", "Team not found"))?;
    let config = app.configs.get(claims.team_id, version).await?;
    Ok((claims, config, raw))
}

fn wrong_operation() -> RelayError {
    RelayError::new(403, "operation_not_allowed", "The service token is for another operation")
        .kind("permission_error")
}

async fn internal_chat(state: Shared, request: Request) -> Response {
    internal_generation(state, request, parse_chat, Endpoint::Chat).await
}

async fn internal_response(state: Shared, request: Request) -> Response {
    internal_generation(state, request, parse_responses, Endpoint::Responses).await
}

async fn internal_generation(
    State(app): Shared,
    request: Request,
    parse: Parse,
    dialect: Endpoint,
) -> Response {
    let t0 = Instant::now();
    let (parts, body) = request.into_parts();
    let mut slot = match app.admit_slot() {
        Ok(slot) => slot,
        Err(error) => return error.into_response(),
    };
    let accepted = async {
        // Large bodies share the memory of those on the public endpoints.
        let size = declared(&parts.headers).unwrap_or(app.settings.max_image_body_bytes);
        if size > app.settings.max_body_bytes && size <= app.settings.max_image_body_bytes {
            match app.admit_body(size) {
                Ok(memory) => slot.memory = Some(memory),
                Err(error) => {
                    let upload = Upload::new(&parts.headers, body);
                    let _ = upload.refuse(size).await;
                    return Err(error);
                }
            }
        }
        let (claims, config, raw) = vouched(&app, &parts.headers, body).await?;
        let source = match claims.op.as_str() {
            "playground" => Source::Playground,
            "lab" => Source::Lab,
            _ => return Err(wrong_operation()),
        };
        pipeline::admit(&app, source, &config)?;
        let labels = Labels::read(&parts.headers, claims.team_id, &app.secrets)?;
        let body = understand(&app, &config, &labels, &parts.headers, raw, parse, dialect).await?;
        let principal = Principal {
            labels,
            source,
            api_key_id: None,
            quota_keys: vec![],
            project: None,
            user_id: Some(claims.user_id),
            allowed_models: vec![],
        };
        Ok((principal, config, body))
    };
    match accepted.await {
        Ok((principal, config, body)) => {
            let span = match principal.source {
                Source::Lab => {
                    let simulated = KeyValue::new("relay.simulated", true);
                    telemetry::root("lab.request", &parts.headers, vec![simulated])
                }
                _ => {
                    let route = KeyValue::new("http.route", "playground");
                    telemetry::root("gateway.request", &parts.headers, vec![route])
                }
            };
            let timing = Timing { span, started: t0, auth_ms: 0.0 };
            let reply = pipeline::submit(app, slot, principal, config, body, timing).await;
            respond(reply, Endpoint::Chat)
        }
        Err(error) => error.into_response(),
    }
}

#[derive(Deserialize)]
struct PreviewRule {
    model_id: Uuid,
    weight: i32,
    #[serde(default)]
    conditions: Conditions,
}

#[derive(Deserialize)]
struct PreviewPolicy {
    alias: String,
    strategy: String,
    rules: Vec<PreviewRule>,
    weights: Weights,
    max_retries: i32,
    max_fallbacks: i32,
    local_only: bool,
}

#[derive(Deserialize)]
struct Preview {
    policy: PreviewPolicy,
    input_tokens: i64,
    max_tokens: i64,
    stream: bool,
    custom_temperature: bool,
    #[serde(default)]
    tools: bool,
    #[serde(default)]
    json_format: Option<String>,
    #[serde(default)]
    responses: bool,
    #[serde(default)]
    reasoning_effort: Option<String>,
    #[serde(default)]
    images: Vec<PreviewImage>,
    #[serde(default)]
    project: Option<String>,
}

#[derive(Deserialize)]
struct PreviewImage {
    width: u32,
    height: u32,
    #[serde(default)]
    detail: Option<String>,
}

/// What an unsaved policy would do right now, from live signals. Sends and changes nothing.
async fn preview(State(app): Shared, request: Request) -> Result<Response, RelayError> {
    let (parts, body) = request.into_parts();
    let (claims, config, raw) = vouched(&app, &parts.headers, body).await?;
    if claims.op != "preview" {
        return Err(wrong_operation());
    }
    let ask: Preview = serde_json::from_slice(&raw).map_err(|_| unreadable())?;
    let p = ask.policy;
    let find = |id| config.models.iter().find(|m| m.id == id).cloned();
    let missing = p.rules.iter().filter(|r| find(r.model_id).is_none()).count();
    if missing > 0 {
        let message = format!("{missing} model(s) no longer exist");
        return Err(RelayError::bad_request(message).param("policy.rules"));
    }
    let rules = (0..).zip(&p.rules).filter_map(|(position, r)| {
        Some(Rule {
            model: find(r.model_id)?,
            position,
            weight: r.weight,
            conditions: Some(r.conditions.clone()),
        })
    });
    let policy = Policy {
        rules: rules.collect(),
        alias: p.alias,
        strategy: p.strategy,
        weights: p.weights,
        max_retries: p.max_retries,
        max_fallbacks: p.max_fallbacks,
        local_only: p.local_only,
        ..Policy::default()
    };
    let images = ask.images.iter().map(|i| Facts {
        width: i.width,
        height: i.height,
        bytes: 0,
        media_type: "image/png",
        detail: i.detail.as_deref().and_then(Detail::parse).unwrap_or_default(),
    });
    let images: Vec<_> = images.collect();
    let traits = Traits {
        responses: ask.responses,
        effort: ask.reasoning_effort.as_deref(),
        images: &images,
        project: ask.project.as_deref(),
        input_tokens: ask.input_tokens,
        max_tokens: ask.max_tokens,
        stream: ask.stream,
        custom_temperature: ask.custom_temperature,
        has_stop: false,
        tools: ask.tools,
        json_format: match ask.json_format.as_deref() {
            Some("json_object") => Some("json_object"),
            Some("json_schema") => Some("json_schema"),
            _ => None,
        },
        ..Traits::default()
    };
    let decision = app.decide(&config, policy, &traits, false).await;
    Ok(axum::Json(decision.as_json()).into_response())
}

#[derive(Deserialize)]
struct PromptPreview {
    content: prompts::Template,
    cases: Vec<serde_json::Map<String, Value>>,
    /// Only how large each would be.
    #[serde(default)]
    measure: bool,
}

/// A template with values put in, by the code that does it for real requests. Nothing is sent.
async fn preview_prompt(State(app): Shared, request: Request) -> Result<Response, RelayError> {
    let (parts, body) = request.into_parts();
    let (claims, _, raw) = vouched(&app, &parts.headers, body).await?;
    if claims.op != "preview" {
        return Err(wrong_operation());
    }
    let ask: PromptPreview = serde_json::from_slice(&raw).map_err(|_| unreadable())?;
    let mut cases = vec![];
    for (number, variables) in (1..).zip(&ask.cases) {
        let lines = ask.content.render(variables).map_err(|mut error| {
            if ask.cases.len() > 1 {
                error.message = format!("Case {number}: {}", error.message);
            }
            error
        })?;
        cases.push(if ask.measure {
            let tokens = money::estimate_messages(lines.iter().map(|l| l.content.as_str()));
            json!({"tokens": tokens})
        } else {
            let shown = lines.iter().map(|l| json!({"role": l.role, "content": l.content}));
            json!({"messages": shown.collect::<Vec<_>>()})
        });
    }
    Ok(axum::Json(json!({"cases": cases})).into_response())
}

#[derive(Deserialize)]
struct SplitPreview {
    split_id: Uuid,
    percent: i32,
    end_users: Vec<String>,
}

/// Which side of a split each of these end users is on.
async fn preview_split(State(app): Shared, request: Request) -> Result<Response, RelayError> {
    let (parts, body) = request.into_parts();
    let (claims, _, raw) = vouched(&app, &parts.headers, body).await?;
    if claims.op != "preview" {
        return Err(wrong_operation());
    }
    let ask: SplitPreview = serde_json::from_slice(&raw).map_err(|_| unreadable())?;
    let side = |who: &String| {
        prompts::in_candidate(ask.split_id, &app.secrets.end_user(claims.team_id, who), ask.percent)
    };
    let sides: Vec<bool> = ask.end_users.iter().map(side).collect();
    Ok(axum::Json(json!({"candidate": sides})).into_response())
}

#[derive(Deserialize)]
struct Trial {
    kind: String,
    action: String,
    settings: Value,
    sample: String,
}

/// What an unsaved rule finds in a sample.
async fn try_guardrail(State(app): Shared, request: Request) -> Result<Response, RelayError> {
    let (parts, body) = request.into_parts();
    let (claims, _, raw) = vouched(&app, &parts.headers, body).await?;
    if claims.op != "preview" {
        return Err(wrong_operation());
    }
    let ask: Trial = serde_json::from_slice(&raw).map_err(|_| unreadable())?;
    let rule = guardrails::Row {
        name: "trial".into(),
        kind: ask.kind,
        stage: "both".into(),
        action: ask.action,
        mode: "enforce".into(),
        settings: ask.settings,
    };
    Ok(axum::Json(guardrails::try_out(rule, &ask.sample)).into_response())
}

async fn prometheus(State(app): Shared, headers: HeaderMap) -> Response {
    let token = &app.settings.metrics_token;
    let given = headers.get(header::AUTHORIZATION).and_then(|v| v.to_str().ok()).unwrap_or("");
    if !token.is_empty() && !crypto::same(given, &format!("Bearer {token}")) {
        return StatusCode::UNAUTHORIZED.into_response();
    }
    ([(header::CONTENT_TYPE, "text/plain; version=0.0.4")], metrics::render()).into_response()
}

// --- health ---

/// The process is running. Does not touch dependencies, so an outage of one never makes an
/// orchestrator restart healthy replicas.
async fn live() -> Response {
    axum::Json(json!({"status": "ok"})).into_response()
}

async fn ready(State(app): Shared) -> Response {
    let limit = Duration::from_secs(2);
    let query = sqlx::query("SELECT 1").execute(&app.db);
    let (postgres, redis) = tokio::join!(
        tokio::time::timeout(limit, query),
        tokio::time::timeout(limit, app.store.ping())
    );
    let (postgres, redis) = (matches!(postgres, Ok(Ok(_))), matches!(redis, Ok(Ok(()))));
    let draining = app.draining.load(Ordering::Relaxed);
    let word = |ok| if ok { "ok" } else { "unavailable" };
    let ok = postgres && redis && !draining;
    let status = if draining {
        "draining"
    } else if ok {
        "ok"
    } else {
        "degraded"
    };
    let code = if ok { StatusCode::OK } else { StatusCode::SERVICE_UNAVAILABLE };
    let checks = json!({"postgres": word(postgres), "redis": word(redis)});
    (code, axum::Json(json!({"status": status, "checks": checks}))).into_response()
}
