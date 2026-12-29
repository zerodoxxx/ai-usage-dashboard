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

impl Call {
    // Some Codex responses include cache-write detail but report input +
    // output as the total. Carry the convention through deduplication. This
    // marker is internal, never part of the stored metadata allowlist.
    pub(crate) fn note_codex_total(&mut self, total: i64) {
        if self.tokens.writes > 0 {
            self.metadata["_writes_outside_total"] =
                (self.tokens.codex_excluded_writes(total) > 0).into();
        }
    }

    fn writes_outside_total(&self) -> i64 {
        if self.tokens.writes > 0 && self.metadata["_writes_outside_total"] == true {
            self.tokens.writes
        } else {
            0
        }
    }

    pub(crate) fn codex_total(&self) -> i64 {
        self.tokens.total() - self.writes_outside_total()
    }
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

impl Snapshot {
    pub(crate) fn codex_total(&self) -> i64 {
        let t = self.tokens;
        if t.writes == 0 {
            return t.total();
        }
        // Different fragments can use different conventions. Count each
        // surviving response once, even if it was also seen in a replay.
        let excluded = self
            .events
            .iter()
            .map(Call::writes_outside_total)
            .sum::<i64>();
        t.total() - excluded.min(t.writes)
    }
}
#[path = "writer/legacy.rs"]
mod legacy;
#[path = "writer/setup.rs"]
mod setup;
pub use setup::prepare_setup_database;
#[path = "writer/merge.rs"]
mod merge;
#[path = "writer/rows.rs"]
mod rows;
#[cfg(test)]
#[path = "writer/tests.rs"]
mod tests;
#[path = "writer/views.rs"]
mod views;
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
    // Reject unrecognized versionless files before changing the journal mode.
    let has_tables = c.query_row(
        "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table')",
        [],
        |r| r.get::<_, bool>(0),
    )?;
    if has_tables {
        // A different process may finish initialization while we inspect it.
        if c.pragma_query_value(None, "user_version", |r| r.get::<_, i64>(0))? == 1 {
            return Ok(());
        }
        legacy::validate(c)?;
    }
    c.busy_timeout(timeout(deadline)?)?;
    c.pragma_update(None, "journal_mode", "WAL")?;
    let tx = c.transaction_with_behavior(TransactionBehavior::Immediate)?;
    // Recheck the version and tables after acquiring the write lock.
    match tx.pragma_query_value(None, "user_version", |r| r.get::<_, i64>(0))? {
        0 => {
            let has_tables = tx.query_row(
                "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table')",
                [],
                |r| r.get::<_, bool>(0),
            )?;
            if has_tables {
                legacy::migrate(&tx)?;
            } else {
                tx.execute_batch(include_str!("writer/schema.sql"))?;
            }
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
    with_store(path, None, |db| {
        if views::stale(db)? {
            let tx = db.transaction_with_behavior(TransactionBehavior::Immediate)?;
            views::repair(&tx)?;
            tx.commit()?;
        }
        Ok(())
    })
}

/// Record successful backfill completion, preserving the original completion time.
pub fn mark_capture(path: &Path, provider: &str) -> Result<(), String> {
    let provider = canonical(provider)?;
    with_store(path, None, |c| {
        let tx = c.transaction_with_behavior(TransactionBehavior::Immediate)?;
        views::repair(&tx)?;
        tx.execute(
            "INSERT INTO usage_capture_state(provider,enabled,backfill_completed_at,updated_at)
             VALUES (?1,1,?2,?2) ON CONFLICT(provider) DO UPDATE SET enabled=1,
             backfill_completed_at=coalesce(usage_capture_state.backfill_completed_at,
                                            excluded.backfill_completed_at),
             updated_at=excluded.updated_at",
            params![provider, now()],
        )?;
        tx.commit()?;
        Ok(())
    })
}

/// Aggregate diagnostics for hook --status, without any session identifiers.
pub fn status(path: &Path) -> Result<Value, String> {
    let mut out = json!({"database_exists":path.is_file(),"path":path.to_string_lossy(),"schema_version":null,"providers":{}});
    if !path.is_file() {
        return Ok(out);
    }
    let mut read = || -> DbResult<Value> {
        let mut c = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
        c.busy_timeout(Duration::from_secs(2))?;
        c.pragma_update(None, "query_only", true)?;
        let tx = c.transaction()?;
        out["schema_version"] = tx
            .pragma_query_value(None, "user_version", |r| r.get::<_, i64>(0))?
            .into();
        let mut result = out.clone();
        let columns = |table: &str| -> rusqlite::Result<BTreeSet<String>> {
            tx.prepare("SELECT name FROM pragma_table_info(?1)")?
                .query_map([table], |r| r.get(0))?
                .collect()
        };
        let sessions = columns("sessions")?;
        let events = columns("token_events")?;
        let capture = columns("usage_capture_state")?;
        let providers = result["providers"].as_object_mut().unwrap();
        let defaults = || json!({"sessions":0,"total_tokens":0,"last_write_at":null,"events":0,"capture_enabled":false,"backfill_completed_at":null});
        if !sessions.is_empty() {
            let provider = if sessions.contains("provider") {
                "provider"
            } else {
                "'antigravity'"
            };
            let total = if sessions.contains("total_tokens") {
                "CAST(COALESCE(SUM(total_tokens),0) AS INTEGER)"
            } else {
                "0"
            };
            let updated = if sessions.contains("updated_at") {
                "MAX(updated_at)"
            } else {
                "NULL"
            };
            let sql =
                format!("SELECT {provider},COUNT(*),{total},{updated} FROM sessions GROUP BY 1");
            let mut stmt = tx.prepare(&sql)?;
            let mut rows = stmt.query([])?;
            while let Some(row) = rows.next()? {
                let name = row
                    .get::<_, Option<String>>(0)?
                    .unwrap_or_else(|| "None".into());
                let entry = providers.entry(name).or_insert_with(&defaults);
                entry["sessions"] = row.get::<_, i64>(1)?.into();
                entry["total_tokens"] = row.get::<_, i64>(2)?.into();
                entry["last_write_at"] = row.get::<_, Option<String>>(3)?.into();
            }
        }
        if !events.is_empty() {
            let sql = if events.contains("provider") {
                "SELECT provider,COUNT(*) FROM token_events GROUP BY 1"
            } else if sessions.contains("provider")
                && sessions.contains("session_id")
                && events.contains("session_id")
            {
                "SELECT s.provider,COUNT(*) FROM token_events e LEFT JOIN sessions s ON s.session_id=e.session_id GROUP BY 1"
            } else {
                "SELECT 'antigravity',COUNT(*) FROM token_events GROUP BY 1"
            };
            let mut stmt = tx.prepare(sql)?;
            let mut rows = stmt.query([])?;
            while let Some(row) = rows.next()? {
                let name = row
                    .get::<_, Option<String>>(0)?
                    .unwrap_or_else(|| "None".into());
                let entry = providers.entry(name).or_insert_with(&defaults);
                entry["events"] = row.get::<_, i64>(1)?.into();
            }
        }
        if capture.contains("provider") {
            let enabled = if capture.contains("enabled") {
                "enabled"
            } else {
                "0"
            };
            let completed = if capture.contains("backfill_completed_at") {
                "backfill_completed_at"
            } else {
                "NULL"
            };
            let sql = format!("SELECT provider,{enabled},{completed} FROM usage_capture_state");
            let mut stmt = tx.prepare(&sql)?;
            let mut rows = stmt.query([])?;
            while let Some(row) = rows.next()? {
                let name = row
                    .get::<_, Option<String>>(0)?
                    .unwrap_or_else(|| "None".into());
                let entry = providers.entry(name).or_insert_with(&defaults);
                entry["capture_enabled"] = row.get::<_, Option<i64>>(1)?.unwrap_or(0).ne(&0).into();
                entry["backfill_completed_at"] = row.get::<_, Option<String>>(2)?.into();
            }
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
        views::repair(&tx)?;
        timeout(deadline)?;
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
