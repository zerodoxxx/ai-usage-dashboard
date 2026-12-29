//! Additive upgrade of the original Antigravity usage database.
use super::*;
use std::collections::HashSet;

const SESSION_BASE: &[&str] = &[
    "session_id",
    "timestamp",
    "date",
    "model",
    "workspace",
    "title",
    "input_tokens",
    "cached_input_tokens",
    "output_tokens",
    "cache_write_tokens",
    "reasoning_output_tokens",
    "total_tokens",
    "call_count",
    "step_count",
    "cost_usd",
    "last_step_index",
    "updated_at",
];
const EVENT_BASE: &[&str] = &[
    "id",
    "session_id",
    "step_index",
    "timestamp",
    "model",
    "input_tokens",
    "cached_input_tokens",
    "output_tokens",
    "cache_write_tokens",
    "reasoning_output_tokens",
    "total_tokens",
    "cost_usd",
];
const SESSION_ADDITIONS: &[(&str, &str)] = &[
    ("provider", "TEXT NOT NULL DEFAULT 'antigravity'"),
    ("usage_semantics_version", "INTEGER NOT NULL DEFAULT 1"),
    (
        "cache_write_mode",
        "TEXT NOT NULL DEFAULT 'embedded_in_input'",
    ),
    ("cache_write_5m_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("cache_write_1h_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("cost_uncached_usd", "REAL NOT NULL DEFAULT 0.0"),
    ("cost_cached_estimate_usd", "REAL NOT NULL DEFAULT 0.0"),
    ("savings_usd", "REAL NOT NULL DEFAULT 0.0"),
    ("reported_cost_usd", "REAL"),
    ("cost_source", "TEXT NOT NULL DEFAULT 'estimated'"),
    ("cost_currency", "TEXT NOT NULL DEFAULT 'USD'"),
    ("created_at", "TEXT"),
    ("start_time", "TEXT"),
    ("end_time", "TEXT"),
    ("activity_at", "TEXT"),
    ("reasoning_effort", "TEXT"),
    ("metadata_json", "TEXT NOT NULL DEFAULT '{}'"),
];
const EVENT_ADDITIONS: &[(&str, &str)] = &[
    ("provider", "TEXT NOT NULL DEFAULT 'antigravity'"),
    ("usage_semantics_version", "INTEGER NOT NULL DEFAULT 1"),
    (
        "cache_write_mode",
        "TEXT NOT NULL DEFAULT 'embedded_in_input'",
    ),
    ("cache_write_5m_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("cache_write_1h_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("event_id", "TEXT"),
    ("timestamp_missing", "INTEGER NOT NULL DEFAULT 0"),
    ("cost_uncached_usd", "REAL NOT NULL DEFAULT 0.0"),
    ("cost_cached_estimate_usd", "REAL NOT NULL DEFAULT 0.0"),
    ("savings_usd", "REAL NOT NULL DEFAULT 0.0"),
    ("reported_cost_usd", "REAL"),
    ("cost_source", "TEXT NOT NULL DEFAULT 'estimated'"),
    ("cost_currency", "TEXT NOT NULL DEFAULT 'USD'"),
    ("metadata_json", "TEXT NOT NULL DEFAULT '{}'"),
];

fn columns(c: &Connection, table: &str) -> DbResult<HashSet<String>> {
    let mut stmt = c.prepare("SELECT lower(name) FROM pragma_table_info(?1)")?;
    Ok(stmt
        .query_map([table], |r| r.get(0))?
        .collect::<Result<_, _>>()?)
}

fn has_unique_key(c: &Connection, table: &str, key: &[&str]) -> DbResult<bool> {
    let mut stmt =
        c.prepare("SELECT name FROM pragma_index_list(?1) WHERE \"unique\"=1 AND partial=0")?;
    let indexes: Vec<String> = stmt
        .query_map([table], |r| r.get(0))?
        .collect::<Result<_, _>>()?;
    for index in indexes {
        let mut stmt = c.prepare("SELECT lower(name) FROM pragma_index_info(?1) ORDER BY seqno")?;
        let columns: Vec<Option<String>> = stmt
            .query_map([index], |r| r.get(0))?
            .collect::<Result<_, _>>()?;
        if columns
            .iter()
            .map(|v| v.as_deref())
            .eq(key.iter().copied().map(Some))
        {
            return Ok(true);
        }
    }
    Ok(false)
}

/// Refuse versionless SQLite files which do not match the legacy store.
pub(super) fn validate(c: &Connection) -> DbResult<()> {
    for (table, required) in [("sessions", SESSION_BASE), ("token_events", EVENT_BASE)] {
        let is_table: bool = c.query_row(
            "SELECT EXISTS(SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?1 COLLATE NOCASE)",
            [table], |r| r.get(0),
        )?;
        let actual = columns(c, table)?;
        if !is_table || required.iter().any(|name| !actual.contains(*name)) {
            return Err("unrecognized legacy usage database schema".into());
        }
    }
    let event_id_key: bool = c.query_row(
        "SELECT EXISTS(SELECT 1 FROM pragma_table_info('token_events')
            WHERE lower(name)='id' AND upper(type)='INTEGER' AND pk=1)
         AND NOT EXISTS(SELECT 1 FROM pragma_table_info('token_events') WHERE pk>1)",
        [],
        |r| r.get(0),
    )?;
    if !event_id_key
        || !has_unique_key(c, "sessions", &["session_id"])?
        || !has_unique_key(c, "token_events", &["session_id", "step_index"])?
    {
        return Err("legacy usage database lacks required unique keys".into());
    }
    let capture_kind: Option<String> = c
        .query_row(
            "SELECT type FROM sqlite_schema WHERE name='usage_capture_state' COLLATE NOCASE",
            [],
            |r| r.get(0),
        )
        .optional()?;
    if let Some(kind) = capture_kind {
        let actual = columns(c, "usage_capture_state")?;
        if kind != "table"
            || ["provider", "enabled", "backfill_completed_at", "updated_at"]
                .iter()
                .any(|name| !actual.contains(*name))
            || !has_unique_key(c, "usage_capture_state", &["provider"])?
        {
            return Err("unrecognized legacy capture state schema".into());
        }
    }
    Ok(())
}

/// Validate all columns and keys used by the shared version 1 writer.
pub(super) fn validate_v1(c: &Connection) -> DbResult<()> {
    validate(c)?;
    for (table, additions) in [
        ("sessions", SESSION_ADDITIONS),
        ("token_events", EVENT_ADDITIONS),
    ] {
        let actual = columns(c, table)?;
        if additions.iter().any(|(name, _)| !actual.contains(*name)) {
            return Err("unrecognized version 1 usage database schema".into());
        }
    }
    // validate() checks the capture table when present. Only v0 may omit it.
    if columns(c, "usage_capture_state")?.is_empty() {
        return Err("unrecognized version 1 capture state schema".into());
    }
    Ok(())
}

fn add_columns(c: &Connection, table: &str, additions: &[(&str, &str)]) -> DbResult<()> {
    let existing = columns(c, table)?;
    for (name, declaration) in additions {
        if !existing.contains(*name) {
            c.execute_batch(&format!(
                "ALTER TABLE {table} ADD COLUMN {name} {declaration}"
            ))?;
        }
    }
    Ok(())
}

/// Called under the same immediate transaction that updates user_version.
pub(super) fn migrate(c: &Connection) -> DbResult<()> {
    validate(c)?;
    add_columns(c, "sessions", SESSION_ADDITIONS)?;
    add_columns(c, "token_events", EVENT_ADDITIONS)?;
    c.execute_batch(
        "CREATE TABLE IF NOT EXISTS usage_capture_state (
            provider TEXT PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 0,
            backfill_completed_at TEXT, updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_sessions_provider_date ON sessions(provider, date);
        CREATE INDEX IF NOT EXISTS idx_sessions_provider_model ON sessions(provider, model);
        CREATE INDEX IF NOT EXISTS idx_events_provider_session ON token_events(provider, session_id, step_index);
        CREATE INDEX IF NOT EXISTS idx_events_provider_event_id ON token_events(provider, session_id, event_id)
            WHERE event_id IS NOT NULL;",
    )?;
    views::repair(c)?;
    Ok(())
}
