//! Reservation-based budget enforcement and exactly-once cost settlement.
//!
//! These functions run inside the caller's transaction and issue the same statements as the
//! Python API's `billing/budgets.py`, whose worker reconciles reservations a crash leaves
//! behind. Budget rows are always locked in budget-id order, which rules out deadlocks.

use chrono::{DateTime, Datelike, Days, Months, NaiveTime, Utc};
use sqlx::{Error, PgConnection};
use uuid::Uuid;

use crate::snapshot::Budget;

impl Budget {
    pub fn covers(&self, keys: &[Uuid], project: Option<&str>) -> bool {
        self.api_key_id.is_none_or(|id| keys.contains(&id))
            && (self.project.is_none() || self.project.as_deref() == project)
    }
}

#[derive(Debug)]
pub enum ReserveError {
    Exceeded { budget: Budget, committed_micro: i64, needed_micro: i64 },
    Database(Error),
}

impl From<Error> for ReserveError {
    fn from(e: Error) -> Self {
        Self::Database(e)
    }
}

/// The outcome of one provider attempt, ready to be posted.
pub struct Charge<'a> {
    pub team_id: Uuid,
    pub api_key_id: Option<Uuid>,
    pub request_id: Uuid,
    pub attempt_no: i32,
    pub provider: &'a str,
    pub model: &'a str,
    pub input_tokens: i32,
    pub output_tokens: i32,
    pub cached_tokens: i32,
    pub reported_micro: Option<i64>,
    pub estimated_micro: i64,
    pub cost_micro: i64,
    pub cost_status: &'static str,
    pub price_version: i32,
    pub started_at: DateTime<Utc>,
    pub project: Option<&'a str>,
    pub end_user: Option<&'a str>,
}

fn period_bounds(period: &str, at: DateTime<Utc>) -> (DateTime<Utc>, DateTime<Utc>) {
    let day = at.date_naive();
    let (start, end) = if period == "daily" {
        (day, day + Days::new(1))
    } else {
        let first = day.with_day(1).expect("every month has a first day");
        (first, first + Months::new(1))
    };
    (start.and_time(NaiveTime::MIN).and_utc(), end.and_time(NaiveTime::MIN).and_utc())
}

async fn find_period(
    db: &mut PgConnection,
    budget: Uuid,
    start: DateTime<Utc>,
    subject: &str,
) -> Result<Option<Uuid>, Error> {
    sqlx::query_scalar(
        "SELECT id FROM budget_periods WHERE budget_id = $1 AND period_start = $2 AND subject = $3",
    )
    .bind(budget)
    .bind(start)
    .bind(subject)
    .fetch_optional(db)
    .await
}

/// Finds or opens the budget window. A new window starts from what the ledger already shows,
/// so a budget created mid-month counts spending that came before it.
async fn ensure_period(
    db: &mut PgConnection,
    budget: &Budget,
    subject: &str,
    team_id: Uuid,
    at: DateTime<Utc>,
) -> Result<Option<Uuid>, Error> {
    let (start, end) = period_bounds(&budget.period, at);
    if let Some(id) = find_period(db, budget.id, start, subject).await? {
        return Ok(Some(id));
    }
    let exists: Option<Uuid> =
        sqlx::query_scalar("SELECT id FROM budgets WHERE id = $1 FOR UPDATE")
            .bind(budget.id)
            .fetch_optional(&mut *db)
            .await?;
    if exists.is_none() {
        return Ok(None); // deleted since the configuration snapshot was taken
    }
    sqlx::query(
        "INSERT INTO budget_periods (id, budget_id, period_start, period_end, subject, spent_micro)
         SELECT $1, $2, $3, $4, $8, coalesce(sum(cost_micro), 0)::bigint FROM usage_ledger
         WHERE team_id = $5 AND created_at >= $3 AND created_at < $4
           AND ($6::uuid IS NULL OR api_key_id = $6
                OR api_key_id IN (SELECT id FROM api_keys WHERE quota_key_id = $6))
           AND ($7::text IS NULL OR project = $7) AND ($8 = '' OR end_user = $8)
         ON CONFLICT DO NOTHING",
    )
    .bind(Uuid::new_v4())
    .bind(budget.id)
    .bind(start)
    .bind(end)
    .bind(team_id)
    .bind(budget.api_key_id)
    .bind(&budget.project)
    .bind(subject)
    .execute(&mut *db)
    .await?;
    find_period(db, budget.id, start, subject).await
}

pub struct Hold {
    pub team_id: Uuid,
    pub request_id: Uuid,
    pub attempt_no: i32,
    pub amount_micro: i64,
    pub now: DateTime<Utc>,
    pub expires_at: DateTime<Utc>,
}

/// Holds the attempt's maximum cost against every budget, or reports the one that is full.
///
/// The limit check and the increment are one conditional UPDATE, so concurrent requests on any
/// replica cannot both take the last of a budget.
pub async fn reserve(
    db: &mut PgConnection,
    budgets: &[(Budget, String)],
    hold: &Hold,
) -> Result<(), ReserveError> {
    if hold.amount_micro <= 0 {
        return Ok(());
    }
    for (budget, subject) in budgets {
        let Some(period) = ensure_period(db, budget, subject, hold.team_id, hold.now).await? else {
            continue;
        };
        let taken: Option<Uuid> = sqlx::query_scalar(
            "UPDATE budget_periods SET reserved_micro = reserved_micro + $2
             WHERE id = $1 AND ($3::bigint IS NULL OR spent_micro + reserved_micro + $2 <= $3)
             RETURNING id",
        )
        .bind(period)
        .bind(hold.amount_micro)
        .bind(budget.hard_limit.then_some(budget.limit_micro))
        .fetch_optional(&mut *db)
        .await?;
        if taken.is_none() {
            let committed: Option<i64> = sqlx::query_scalar(
                "SELECT spent_micro + reserved_micro FROM budget_periods WHERE id = $1",
            )
            .bind(period)
            .fetch_optional(&mut *db)
            .await?;
            return Err(ReserveError::Exceeded {
                budget: budget.clone(),
                committed_micro: committed.unwrap_or(0),
                needed_micro: hold.amount_micro,
            });
        }
        sqlx::query(
            "INSERT INTO budget_reservations
                 (id, request_id, attempt_no, budget_period_id, amount_micro, expires_at)
             VALUES ($1, $2, $3, $4, $5, $6)",
        )
        .bind(Uuid::new_v4())
        .bind(hold.request_id)
        .bind(hold.attempt_no)
        .bind(period)
        .bind(hold.amount_micro)
        .bind(hold.expires_at)
        .execute(&mut *db)
        .await?;
    }
    Ok(())
}

async fn close(
    db: &mut PgConnection,
    request_id: Uuid,
    attempt_no: i32,
    status: &str,
    cost_micro: i64,
) -> Result<(), Error> {
    let holds: Vec<(Uuid, Uuid, i64)> = sqlx::query_as(
        "SELECT r.id, r.budget_period_id, r.amount_micro FROM budget_reservations r
         JOIN budget_periods p ON p.id = r.budget_period_id
         WHERE r.request_id = $1 AND r.attempt_no = $2 AND r.status = 'active'
         ORDER BY p.budget_id FOR UPDATE OF r",
    )
    .bind(request_id)
    .bind(attempt_no)
    .fetch_all(&mut *db)
    .await?;
    for (id, period, amount) in holds {
        sqlx::query(
            "UPDATE budget_periods SET reserved_micro = reserved_micro - $2,
                    spent_micro = spent_micro + $3 WHERE id = $1",
        )
        .bind(period)
        .bind(amount)
        .bind(cost_micro)
        .execute(&mut *db)
        .await?;
        sqlx::query("UPDATE budget_reservations SET status = $2, settled_at = now() WHERE id = $1")
            .bind(id)
            .bind(status)
            .execute(&mut *db)
            .await?;
    }
    Ok(())
}

/// Returns a hold in full: the attempt is known not to have been billed.
pub async fn release(
    db: &mut PgConnection,
    request_id: Uuid,
    attempt_no: i32,
) -> Result<(), Error> {
    close(db, request_id, attempt_no, "released", 0).await
}

/// Posts a charge and converts its reservation. The ledger takes one entry per attempt, so a
/// repeat, or a race with the reconciler, changes nothing.
pub async fn settle(db: &mut PgConnection, c: &Charge<'_>) -> Result<bool, Error> {
    let posted: Option<Uuid> = sqlx::query_scalar(
        "INSERT INTO usage_ledger (id, team_id, api_key_id, request_id, attempt_no, provider, model,
             input_tokens, output_tokens, estimated_micro, cost_micro, cost_status, price_version,
             created_at, cached_input_tokens, reported_micro, project, end_user)
         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17, $18)
         ON CONFLICT (request_id, attempt_no) DO NOTHING RETURNING id",
    )
    .bind(Uuid::new_v4())
    .bind(c.team_id)
    .bind(c.api_key_id)
    .bind(c.request_id)
    .bind(c.attempt_no)
    .bind(c.provider)
    .bind(c.model)
    .bind(c.input_tokens)
    .bind(c.output_tokens)
    .bind(c.estimated_micro)
    .bind(c.cost_micro)
    .bind(c.cost_status)
    .bind(c.price_version)
    // Dated by the attempt's start, so it falls in the window that was reserved.
    .bind(c.started_at)
    .bind(c.cached_tokens)
    .bind(c.reported_micro)
    .bind(c.project)
    .bind(c.end_user)
    .fetch_optional(&mut *db)
    .await?;
    if posted.is_some() {
        close(db, c.request_id, c.attempt_no, "settled", c.cost_micro).await?;
    }
    Ok(posted.is_some())
}

#[test]
fn windows_are_calendar_days_and_months_in_utc() {
    let at = |s: &str| s.parse::<DateTime<Utc>>().unwrap();
    let last = at("2026-12-31T23:59:00Z");
    assert_eq!(
        period_bounds("daily", last),
        (at("2026-12-31T00:00:00Z"), at("2027-01-01T00:00:00Z"))
    );
    assert_eq!(
        period_bounds("monthly", last),
        (at("2026-12-01T00:00:00Z"), at("2027-01-01T00:00:00Z"))
    );
}
