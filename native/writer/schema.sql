-- Snapshot of the version 1 schema initialized by src/usage_store.py.
CREATE TABLE sessions (
    session_id TEXT PRIMARY KEY,
    timestamp TEXT NOT NULL,
    date TEXT NOT NULL,
    model TEXT NOT NULL,
    workspace TEXT,
    title TEXT,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    cached_input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_output_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    call_count INTEGER NOT NULL DEFAULT 0,
    step_count INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    last_step_index INTEGER NOT NULL DEFAULT -1,
    updated_at TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT 'antigravity',
    usage_semantics_version INTEGER NOT NULL DEFAULT 1,
    cache_write_mode TEXT NOT NULL DEFAULT 'embedded_in_input',
    cache_write_5m_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_1h_tokens INTEGER NOT NULL DEFAULT 0,
    cost_uncached_usd REAL NOT NULL DEFAULT 0.0,
    cost_cached_estimate_usd REAL NOT NULL DEFAULT 0.0,
    savings_usd REAL NOT NULL DEFAULT 0.0,
    reported_cost_usd REAL,
    cost_source TEXT NOT NULL DEFAULT 'estimated',
    cost_currency TEXT NOT NULL DEFAULT 'USD',
    created_at TEXT,
    start_time TEXT,
    end_time TEXT,
    activity_at TEXT,
    reasoning_effort TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE token_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    step_index INTEGER NOT NULL,
    timestamp TEXT NOT NULL,
    model TEXT NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    cached_input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_output_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0.0,
    provider TEXT NOT NULL DEFAULT 'antigravity',
    usage_semantics_version INTEGER NOT NULL DEFAULT 1,
    cache_write_mode TEXT NOT NULL DEFAULT 'embedded_in_input',
    cache_write_5m_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_1h_tokens INTEGER NOT NULL DEFAULT 0,
    event_id TEXT,
    timestamp_missing INTEGER NOT NULL DEFAULT 0,
    cost_uncached_usd REAL NOT NULL DEFAULT 0.0,
    cost_cached_estimate_usd REAL NOT NULL DEFAULT 0.0,
    savings_usd REAL NOT NULL DEFAULT 0.0,
    reported_cost_usd REAL,
    cost_source TEXT NOT NULL DEFAULT 'estimated',
    cost_currency TEXT NOT NULL DEFAULT 'USD',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE(session_id, step_index)
);

CREATE TABLE usage_capture_state (
    provider TEXT PRIMARY KEY,
    enabled INTEGER NOT NULL DEFAULT 0,
    backfill_completed_at TEXT,
    updated_at TEXT NOT NULL
);

CREATE INDEX idx_sessions_provider_date ON sessions(provider, date);

CREATE INDEX idx_sessions_provider_model ON sessions(provider, model);

CREATE INDEX idx_events_provider_session ON token_events(provider, session_id, step_index);

CREATE INDEX idx_events_provider_event_id ON token_events(provider, session_id, event_id) WHERE event_id IS NOT NULL;

CREATE VIEW daily_summary AS
    SELECT date, COUNT(*) AS sessions,
        SUM(input_tokens) AS input_tokens,
        SUM(cached_input_tokens) AS cached_input_tokens,
        SUM(output_tokens) AS output_tokens,
        SUM(cache_write_tokens) AS cache_write_tokens,
        SUM(total_tokens) AS total_tokens,
        ROUND(SUM(cost_usd), 4) AS cost_usd,
        CASE WHEN SUM((input_tokens + CASE WHEN cache_write_mode = 'additive' THEN cache_write_tokens ELSE 0 END)) > 0
             THEN ROUND(CAST(SUM(cached_input_tokens) AS REAL) / SUM((input_tokens + CASE WHEN cache_write_mode = 'additive' THEN cache_write_tokens ELSE 0 END)) * 100.0, 2)
             ELSE 0.0 END AS cache_hit_rate
    FROM sessions WHERE provider = 'antigravity'
    GROUP BY date ORDER BY date DESC;

CREATE VIEW model_summary AS
    SELECT model, COUNT(*) AS sessions,
        SUM(input_tokens) AS input_tokens,
        SUM(cached_input_tokens) AS cached_input_tokens,
        SUM(output_tokens) AS output_tokens,
        SUM(cache_write_tokens) AS cache_write_tokens,
        SUM(total_tokens) AS total_tokens,
        ROUND(SUM(cost_usd), 4) AS cost_usd,
        CASE WHEN SUM((input_tokens + CASE WHEN cache_write_mode = 'additive' THEN cache_write_tokens ELSE 0 END)) > 0
             THEN ROUND(CAST(SUM(cached_input_tokens) AS REAL) / SUM((input_tokens + CASE WHEN cache_write_mode = 'additive' THEN cache_write_tokens ELSE 0 END)) * 100.0, 2)
             ELSE 0.0 END AS cache_hit_rate
    FROM sessions WHERE provider = 'antigravity'
    GROUP BY model ORDER BY total_tokens DESC;

CREATE VIEW provider_daily_summary AS
    SELECT provider, date, COUNT(*) AS sessions,
        SUM(input_tokens) AS input_tokens,
        SUM(cached_input_tokens) AS cached_input_tokens,
        SUM(output_tokens) AS output_tokens,
        SUM(cache_write_tokens) AS cache_write_tokens,
        SUM(total_tokens) AS total_tokens,
        ROUND(SUM(cost_usd), 4) AS cost_usd,
        CASE WHEN SUM((input_tokens + CASE WHEN cache_write_mode = 'additive' THEN cache_write_tokens ELSE 0 END)) > 0
             THEN ROUND(CAST(SUM(cached_input_tokens) AS REAL) / SUM((input_tokens + CASE WHEN cache_write_mode = 'additive' THEN cache_write_tokens ELSE 0 END)) * 100.0, 2)
             ELSE 0.0 END AS cache_hit_rate
    FROM sessions GROUP BY provider, date ORDER BY date DESC, provider;

CREATE VIEW provider_model_summary AS
    SELECT provider, model, COUNT(*) AS sessions,
        SUM(input_tokens) AS input_tokens,
        SUM(cached_input_tokens) AS cached_input_tokens,
        SUM(output_tokens) AS output_tokens,
        SUM(cache_write_tokens) AS cache_write_tokens,
        SUM(total_tokens) AS total_tokens,
        ROUND(SUM(cost_usd), 4) AS cost_usd,
        CASE WHEN SUM((input_tokens + CASE WHEN cache_write_mode = 'additive' THEN cache_write_tokens ELSE 0 END)) > 0
             THEN ROUND(CAST(SUM(cached_input_tokens) AS REAL) / SUM((input_tokens + CASE WHEN cache_write_mode = 'additive' THEN cache_write_tokens ELSE 0 END)) * 100.0, 2)
             ELSE 0.0 END AS cache_hit_rate
    FROM sessions GROUP BY provider, model ORDER BY total_tokens DESC;
