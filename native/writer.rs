//! Atomic, revision-aware persistence shared by the three native capture hooks.
use crate::types::{Cost, Time, Tokens, iso};
use rusqlite::{Connection, OpenFlags, OptionalExtension, Row, TransactionBehavior, params};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, BTreeSet, HashMap},
    path::Path,
    time::{Duration, Instant},
};

#[derive(Debug, Clone, Default)]
pub struct Call {
    pub id: String,
    pub at: Option<Time>,
    pub model: String,
    pub tokens: Tokens,
    pub cost: Option<Cost>,
    pub reported: Option<f64>,
    pub metadata: Value,
}
#[derive(Debug, Clone, Default)]
pub struct Snapshot {
    pub id: String,
    pub title: String,
    /// Accepted for parser compatibility. Never persisted.
    pub workspace: Option<String>,
    pub model: String,
    pub reasoning_effort: Option<String>,
    pub created_at: Option<Time>,
    pub start_time: Option<Time>,
    pub end_time: Option<Time>,
    pub activity_at: Option<Time>,
    pub tokens: Tokens,
    pub calls: i64,
    pub cost: Option<Cost>,
    pub reported: Option<f64>,
    pub events: Vec<Call>,
    pub metadata: Value,
}
#[path = "writer/merge.rs"]
mod merge;
#[path = "writer/rows.rs"]
mod rows;
#[cfg(test)]
#[path = "writer/tests.rs"]
mod tests;
type DbResult<T> = Result<T, Box<dyn std::error::Error>>;

fn timeout(deadline: Option<Instant>) -> DbResult<Duration> {
    let limit = Duration::from_secs(2);
    if let Some(d) = deadline {
        let left = d.saturating_duration_since(Instant::now());
        if left.is_zero() {
            return Err("usage store deadline exceeded".into());
        }
        Ok(left.min(limit))
    } else {
        Ok(limit)
    }
}

fn now() -> String {
    iso(chrono::Utc::now().with_timezone(&chrono_tz::UTC))
}
fn time(t: Time) -> String {
    iso(t.with_timezone(&chrono_tz::UTC))
}
fn canonical(provider: &str) -> Result<&'static str, String> {
    match provider {
        "codex" => Ok("codex"),
        "claude" | "claude-code" => Ok("claude-code"),
        "gemini" | "agy" | "antigravity" => Ok("antigravity"),
        _ => Err("unknown capture provider".into()),
    }
}
fn stored_id(provider: &str, id: &str) -> String {
    let prefix = format!("{provider}:");
    let raw = id.strip_prefix(&prefix).unwrap_or(id);
    if provider == "antigravity" {
        raw.to_string()
    } else {
        format!("{prefix}{raw}")
    }
}

fn initialize(c: &mut Connection, deadline: Option<Instant>) -> DbResult<()> {
    let version = c.pragma_query_value(None, "user_version", |r| r.get::<_, i64>(0))?;
    if version == 1 {
        return Ok(());
    }
    if version != 0 {
        return Err(format!("unsupported usage database schema {version}").into());
    }
    // Only create a new store. A versionless legacy file must first go through
    // the existing migration tool; never partially upgrade it in a hook.
    if c.query_row(
        "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table')",
        [],
        |r| r.get::<_, bool>(0),
    )? {
        if c.pragma_query_value(None, "user_version", |r| r.get::<_, i64>(0))? == 1 {
            return Ok(());
        }
        return Err("legacy usage database requires migration before native capture".into());
    }
    c.busy_timeout(timeout(deadline)?)?;
    c.pragma_update(None, "journal_mode", "WAL")?;
    let tx = c.transaction_with_behavior(TransactionBehavior::Immediate)?;
    // Another hook may have initialized the file while this one waited.
    match tx.pragma_query_value(None, "user_version", |r| r.get::<_, i64>(0))? {
        0 => {
            tx.execute_batch(include_str!("writer/schema.sql"))?;
            tx.pragma_update(None, "user_version", 1)?;
        }
        1 => {}
        _ => return Err("unsupported usage database schema".into()),
    }
    timeout(deadline)?;
    tx.commit()?;
    Ok(())
}

fn with_store<T>(
    path: &Path,
    deadline: Option<Instant>,
    mut operation: impl FnMut(&mut Connection) -> DbResult<T>,
) -> Result<T, String> {
    let attempt = || -> DbResult<Connection> {
        timeout(deadline)?;
        if let Some(dir) = path.parent() {
            std::fs::create_dir_all(dir)?;
        }
        #[cfg(unix)]
        if !path.exists() {
            use std::os::unix::fs::OpenOptionsExt;
            if let Err(e) = std::fs::OpenOptions::new()
                .write(true)
                .create_new(true)
                .mode(0o600)
                .open(path)
                && e.kind() != std::io::ErrorKind::AlreadyExists
            {
                return Err(e.into());
            }
        }
        let mut c = Connection::open_with_flags(
            path,
            OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_CREATE,
        )?;
        c.busy_timeout(timeout(deadline)?)?;
        initialize(&mut c, deadline)?;
        c.busy_timeout(timeout(deadline)?)?;
        Ok(c)
    };
    for i in 0..3 {
        let error = match attempt().and_then(|mut c| operation(&mut c)) {
            Ok(v) => return Ok(v),
            Err(e) => e,
        };
        if i == 2
            || !matches!(
                error
                    .downcast_ref::<rusqlite::Error>()
                    .and_then(|e| e.sqlite_error_code()),
                Some(rusqlite::ErrorCode::DatabaseBusy | rusqlite::ErrorCode::DatabaseLocked)
            )
        {
            return Err(error.to_string());
        }
        let delay = Duration::from_millis(50 << i);
        if deadline.is_some_and(|d| Instant::now() + delay >= d) {
            return Err("usage store deadline exceeded".into());
        }
        std::thread::sleep(delay);
    }
    unreachable!()
}

pub fn ensure_schema(path: &Path) -> Result<(), String> {
    with_store(path, None, |_| Ok(()))
}

/// Record successful backfill completion, preserving the original completion time.
pub fn mark_capture(path: &Path, provider: &str) -> Result<(), String> {
    let provider = canonical(provider)?;
    with_store(path, None, |c| {
        c.execute(
            "INSERT INTO usage_capture_state(provider,enabled,backfill_completed_at,updated_at)
             VALUES (?1,1,?2,?2) ON CONFLICT(provider) DO UPDATE SET enabled=1,
             backfill_completed_at=coalesce(usage_capture_state.backfill_completed_at,
                                            excluded.backfill_completed_at),
             updated_at=excluded.updated_at",
            params![provider, now()],
        )?;
        Ok(())
    })
}

/// Aggregate diagnostics for hook --status, without any session identifiers.
pub fn status(path: &Path) -> Result<Value, String> {
    let mut out = json!({"database_exists":path.is_file(),"path":path.to_string_lossy(),"schema_version":null,"providers":{}});
    if !path.is_file() {
        return Ok(out);
    }
    let read = || -> DbResult<Value> {
        let mut c = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
        let tx = c.transaction()?;
        let mut result = out.clone();
        result["schema_version"] = tx
            .pragma_query_value(None, "user_version", |r| r.get::<_, i64>(0))?
            .into();
        let mut statement = tx.prepare(
            "WITH totals AS (
                SELECT provider,COUNT(*) AS n,SUM(total_tokens) AS tokens,MAX(updated_at) AS latest
                FROM sessions GROUP BY provider
             ), events AS (
                SELECT provider,COUNT(*) AS e FROM token_events GROUP BY provider
             ), sources AS (
                SELECT provider FROM totals UNION SELECT provider FROM events
                UNION SELECT provider FROM usage_capture_state
             )
             SELECT provider,coalesce(n,0),coalesce(tokens,0),latest,coalesce(e,0),
                    coalesce(enabled,0),backfill_completed_at
             FROM sources LEFT JOIN totals USING(provider) LEFT JOIN events USING(provider)
             LEFT JOIN usage_capture_state USING(provider)",
        )?;
        let mut rows = statement.query([])?;
        while let Some(r) = rows.next()? {
            let provider: String = r.get(0)?;
            result["providers"][provider] = json!({
                "sessions": r.get::<_, i64>(1)?,
                "total_tokens": r.get::<_, i64>(2)?,
                "last_write_at": r.get::<_, Option<String>>(3)?,
                "events": r.get::<_, i64>(4)?,
                "capture_enabled": r.get::<_, bool>(5)?,
                "backfill_completed_at": r.get::<_, Option<String>>(6)?,
            });
        }
        Ok(result)
    };
    Ok(read().unwrap_or_else(|_| {
        out["read_error"] = true.into();
        out
    }))
}

/// Replace captured snapshots atomically and return the accepted inputs.
/// Claude response ownership and revision decisions share the write lock.
/// A deadline includes time spent waiting for other writers and retries.
pub fn write(
    path: &Path,
    provider: &str,
    sessions: &[Snapshot],
    deadline: Option<Instant>,
) -> Result<Vec<Snapshot>, String> {
    let provider = canonical(provider)?;
    if sessions.is_empty() {
        return Ok(vec![]);
    }
    for s in sessions {
        if s.id.trim().is_empty() || s.id == format!("{provider}:") {
            return Err("usage session id must be non-empty".into());
        }
    }
    with_store(path, deadline, |db| {
        let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let mut written = Vec::new();
        let mut owners = if provider == "claude-code" {
            Some(merge::Owners::load(&tx, sessions)?)
        } else {
            None
        };
        for raw in sessions {
            timeout(deadline)?;
            let mut s = raw.clone();
            let id = stored_id(provider, &s.id);
            if provider == "antigravity" {
                rows::fold_agy(&tx, &id)?;
            }
            merge::prepare(&mut s);
            if let Some(owners) = owners.as_mut()
                && !owners.claim(&tx, &id, &mut s)?
            {
                continue;
            }
            if rows::upsert(&tx, provider, &id, &s, false)? {
                if let Some(owners) = owners.as_mut() {
                    owners.record(&id, &s);
                }
                written.push(s);
            }
        }
        tx.busy_timeout(timeout(deadline)?)?;
        tx.commit()?;
        Ok(written)
    })
}
