//! Relay's public inference gateway.
//!
//! This service owns the request path: authentication by API key, limits, routing, provider
//! calls, streaming and accounting. The Python API owns everything a person configures. They
//! share PostgreSQL and Redis and never call each other to serve a public request.

pub mod app;
pub mod budgets;
pub mod config;
pub mod crypto;
pub mod db;
pub mod error;
pub mod events;
pub mod guardrails;
pub mod http;
pub mod images;
pub mod labels;
pub mod messages;
pub mod metrics;
pub mod money;
pub mod pipeline;
pub mod prompts;
pub mod providers;
pub mod redact;
pub mod replay;
pub mod responses;
pub mod routing;
pub mod schema;
pub mod semantic;
pub mod snapshot;
pub mod state;
pub mod telemetry;
