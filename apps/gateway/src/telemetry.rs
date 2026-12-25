//! Structured JSON logs and explicit-parent OpenTelemetry spans.

use std::fmt;

use axum::http::HeaderMap;
use opentelemetry::{
    Context, KeyValue, global,
    propagation::{Extractor, TextMapPropagator},
    trace::{SpanBuilder, Status, TraceContextExt, Tracer},
};
use opentelemetry_otlp::WithExportConfig;
use opentelemetry_sdk::{
    Resource,
    propagation::TraceContextPropagator,
    trace::{Sampler, SdkTracerProvider},
};
use serde_json::{Map, Value};
use tracing::field::{Field, Visit};
use tracing_subscriber::{
    EnvFilter,
    fmt::{FmtContext, FormatEvent, FormatFields, format::Writer},
    registry::LookupSpan,
};

use crate::{config::Settings, redact::redact};

/// The same line format as the Python services, with credentials removed.
struct JsonLine;

struct Fields(Map<String, Value>);

impl Visit for Fields {
    fn record_debug(&mut self, field: &Field, value: &dyn fmt::Debug) {
        self.0.insert(field.name().to_owned(), redact(&format!("{value:?}")).into());
    }
    fn record_str(&mut self, field: &Field, value: &str) {
        self.0.insert(field.name().to_owned(), redact(value).into());
    }
    fn record_i64(&mut self, field: &Field, value: i64) {
        self.0.insert(field.name().to_owned(), value.into());
    }
    fn record_u64(&mut self, field: &Field, value: u64) {
        self.0.insert(field.name().to_owned(), value.into());
    }
    fn record_f64(&mut self, field: &Field, value: f64) {
        self.0.insert(field.name().to_owned(), value.into());
    }
    fn record_bool(&mut self, field: &Field, value: bool) {
        self.0.insert(field.name().to_owned(), value.into());
    }
}

impl<S, N> FormatEvent<S, N> for JsonLine
where
    S: tracing::Subscriber + for<'a> LookupSpan<'a>,
    N: for<'a> FormatFields<'a> + 'static,
{
    fn format_event(
        &self,
        _: &FmtContext<'_, S, N>,
        mut out: Writer<'_>,
        event: &tracing::Event<'_>,
    ) -> fmt::Result {
        let mut line = Fields(Map::new());
        let now = chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Micros, false);
        line.0.insert("ts".into(), now.into());
        line.0.insert("level".into(), event.metadata().level().as_str().to_lowercase().into());
        line.0.insert("service".into(), "relay-gateway".into());
        line.0.insert("logger".into(), event.metadata().target().into());
        event.record(&mut line);
        writeln!(out, "{}", Value::Object(line.0))
    }
}

pub fn init_logs(level: &str) {
    let level = match level.to_uppercase().as_str() {
        "CRITICAL" | "ERROR" => "error",
        "WARNING" | "WARN" => "warn",
        "DEBUG" => "debug",
        _ => "info",
    };
    // Dependencies log at warn: at lower levels they may include upstream URLs.
    let filter = EnvFilter::new(format!("warn,relay_gateway={level}"));
    tracing_subscriber::fmt().with_env_filter(filter).event_format(JsonLine).init();
}

/// Trace IDs exist even without an exporter, because requests are recorded with them.
pub fn init_tracing(settings: &Settings) -> anyhow::Result<SdkTracerProvider> {
    let sampler = Sampler::TraceIdRatioBased(settings.otel_sample_ratio);
    let environment = KeyValue::new("deployment.environment.name", settings.environment.clone());
    let mut builder = SdkTracerProvider::builder()
        .with_sampler(Sampler::ParentBased(Box::new(sampler)))
        .with_resource(
            Resource::builder()
                .with_service_name("relay-gateway")
                .with_attribute(environment)
                .build(),
        );
    if !settings.otel_endpoint.is_empty() {
        let exporter = opentelemetry_otlp::SpanExporter::builder()
            .with_tonic()
            .with_endpoint(&settings.otel_endpoint)
            .build()?;
        builder = builder.with_batch_exporter(exporter);
    }
    let provider = builder.build();
    global::set_tracer_provider(provider.clone());
    Ok(provider)
}

struct Incoming<'a>(&'a HeaderMap);

impl Extractor for Incoming<'_> {
    fn get(&self, key: &str) -> Option<&str> {
        self.0.get(key)?.to_str().ok()
    }
    fn keys(&self) -> Vec<&str> {
        self.0.keys().map(axum::http::HeaderName::as_str).collect()
    }
}

fn start(parent: &Context, name: &'static str, attributes: Vec<KeyValue>) -> Context {
    let span = SpanBuilder::from_name(name).with_attributes(attributes);
    let span = global::tracer("relay.gateway").build_with_context(span, parent);
    parent.with_span(span)
}

/// A request's root span, continuing the caller's trace if the headers carry one.
pub fn root(name: &'static str, headers: &HeaderMap, attributes: Vec<KeyValue>) -> Context {
    // Without a parent of its own, extraction must not fall back to an ambient span.
    let parent =
        TraceContextPropagator::new().extract_with_context(&Context::new(), &Incoming(headers));
    start(&parent, name, attributes)
}

/// A child span. It ends when the guard is dropped, whichever way the work ends.
pub fn child(parent: &Context, name: &'static str, attributes: Vec<KeyValue>) -> SpanGuard {
    SpanGuard(start(parent, name, attributes))
}

pub struct SpanGuard(Context);

impl SpanGuard {
    pub fn set(&self, key: &'static str, value: impl Into<opentelemetry::Value>) {
        self.0.span().set_attribute(KeyValue::new(key, value));
    }
    pub fn fail(&self, message: &str) {
        fail(&self.0, message);
    }
}

impl Drop for SpanGuard {
    fn drop(&mut self) {
        self.0.span().end();
    }
}

pub fn fail(span: &Context, message: &str) {
    span.span().set_status(Status::error(message.to_owned()));
}

pub fn trace_id(span: &Context) -> Option<String> {
    let context = span.span().span_context().clone();
    context.is_valid().then(|| context.trace_id().to_string())
}
