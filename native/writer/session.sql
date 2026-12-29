INSERT INTO sessions (
    session_id, timestamp, date, model,
    workspace, title, input_tokens, cached_input_tokens,
    output_tokens, cache_write_tokens, reasoning_output_tokens, total_tokens,
    call_count, step_count, cost_usd, last_step_index,
    updated_at, provider, usage_semantics_version, cache_write_mode,
    cache_write_5m_tokens, cache_write_1h_tokens, cost_cached_estimate_usd, cost_uncached_usd,
    savings_usd, reported_cost_usd, cost_source, cost_currency,
    created_at, start_time, end_time, activity_at,
    reasoning_effort, metadata_json
) VALUES (
    ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?,
    ?, ?, ?, ?, ?, ?, ?, ?, 2, 'additive',
    ?, ?, ?, ?, ?, ?, ?, 'USD', ?, ?,
    ?, ?, ?, ?
) ON CONFLICT(session_id) DO UPDATE SET
    timestamp=excluded.timestamp, date=excluded.date,
    model=excluded.model, workspace=excluded.workspace,
    title=excluded.title, input_tokens=excluded.input_tokens,
    cached_input_tokens=excluded.cached_input_tokens, output_tokens=excluded.output_tokens,
    cache_write_tokens=excluded.cache_write_tokens, reasoning_output_tokens=excluded.reasoning_output_tokens,
    total_tokens=excluded.total_tokens, call_count=excluded.call_count,
    step_count=excluded.step_count, cost_usd=excluded.cost_usd,
    last_step_index=excluded.last_step_index, updated_at=excluded.updated_at,
    provider=excluded.provider, usage_semantics_version=excluded.usage_semantics_version,
    cache_write_mode=excluded.cache_write_mode, cache_write_5m_tokens=excluded.cache_write_5m_tokens,
    cache_write_1h_tokens=excluded.cache_write_1h_tokens, cost_cached_estimate_usd=excluded.cost_cached_estimate_usd,
    cost_uncached_usd=excluded.cost_uncached_usd, savings_usd=excluded.savings_usd,
    reported_cost_usd=excluded.reported_cost_usd, cost_source=excluded.cost_source,
    cost_currency=excluded.cost_currency, created_at=excluded.created_at,
    start_time=excluded.start_time, end_time=excluded.end_time,
    activity_at=excluded.activity_at, reasoning_effort=excluded.reasoning_effort,
    metadata_json=excluded.metadata_json
WHERE sessions.provider=excluded.provider;
