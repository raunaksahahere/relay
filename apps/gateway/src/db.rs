//! PostgreSQL connection handling and what an outage looks like to a caller.

use std::{future::Future, str::FromStr, time::Duration};

use anyhow::Result;
use sqlx::{
    PgPool,
    postgres::{PgConnectOptions, PgPoolOptions},
};

use crate::error::RelayError;

/// Longer than the pool wait, so a full pool is reported as such.
const STATEMENT_LIMIT: Duration = Duration::from_secs(10);

pub fn connect(url: &str, size: u32) -> Result<PgPool> {
    let options = PgConnectOptions::from_str(url)?
        .application_name("relay-gateway")
        .options([("timezone", "UTC"), ("statement_timeout", "10000")]);
    Ok(PgPoolOptions::new()
        .max_connections(size)
        // Also how long a request waits before an unreachable database is reported.
        .acquire_timeout(Duration::from_secs(3))
        .idle_timeout(Duration::from_secs(300))
        .connect_lazy_with(options))
}

/// Limits a unit of database work, so a silent network failure cannot hold a request.
/// Dropping an unfinished transaction closes its connection, which rolls it back.
pub async fn bounded<T>(
    work: impl Future<Output = Result<T, sqlx::Error>>,
) -> Result<T, sqlx::Error> {
    tokio::time::timeout(STATEMENT_LIMIT, work).await.unwrap_or(Err(sqlx::Error::PoolTimedOut))
}

pub fn is_down(error: &sqlx::Error) -> bool {
    match error {
        sqlx::Error::Database(e) => {
            // Connection failure, out of resources, or shutting down and starting up.
            e.code()
                .is_some_and(|c| ["08", "53", "57", "28"].iter().any(|class| c.starts_with(class)))
        }
        sqlx::Error::Io(_)
        | sqlx::Error::Tls(_)
        | sqlx::Error::Protocol(_)
        | sqlx::Error::PoolTimedOut
        | sqlx::Error::PoolClosed
        | sqlx::Error::WorkerCrashed => true,
        _ => false,
    }
}

/// Clients learn that a store is down, never why.
pub fn refuse(error: &sqlx::Error, code: &'static str, message: &str) -> RelayError {
    tracing::error!(error = %error, "database error");
    if is_down(error) { RelayError::unavailable(code, message) } else { RelayError::internal() }
}
