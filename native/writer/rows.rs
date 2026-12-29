//! Bind only the compact, allowlisted usage fields. Never persist transcript text.
use super::*;
const SESSION_KEYS: &[&str] = &[
    "estimated",
    "token_source",
    "merged_session_count",
    "capture_quality",
    "capture_source_hash",
    "capture_sources",
    "capture_mtime_ns",
    "capture_ctime_ns",
    "capture_size",
    "token_origin",
    "t3_capture_fingerprint",
];
const EVENT_KEYS: &[&str] = &[
    "token_source",
    "estimated",
    "service_tier",
    "request_input_tokens",
    "capture_source_hash",
    "capture_source_hashes",
    "message_id",
    "request_id",
    "tps_duration_seconds",
    "tps_output_tokens",
    "tps_trustworthy",
    "ttft_seconds",
    "ttft_kind",
    "synthetic",
    "call_count",
];
pub(super) fn metadata(text: Option<String>) -> Value {
    text.and_then(|s| serde_json::from_str::<Value>(&s).ok())
        .filter(Value::is_object)
        .unwrap_or_else(|| json!({}))
}
pub(super) fn parse_time(text: Option<String>) -> Option<Time> {
    let raw = text?;
    // Native and historical publishers write an explicit offset. Only
    // resolve the dashboard zone for less common, externally written rows.
    if let Ok(at) = chrono::DateTime::parse_from_rfc3339(raw.trim()) {
        return Some(at.with_timezone(&chrono_tz::UTC));
    }
    crate::period::parse_timestamp_str(&raw, crate::period::timezone())
        .map(|at| at.with_timezone(&chrono_tz::UTC))
}
fn safe(value: &Value, fields: &[&str]) -> String {
    let mut out = json!({});
    for k in fields {
        if let Some(v) = value.get(*k) {
            if v.is_object() && *k != "capture_sources"
                || v.is_array() && *k != "capture_source_hashes"
            {
                continue;
            }
            out[k] = v.clone();
        }
    }
    out.to_string()
}
fn cost(r: &Row) -> rusqlite::Result<Option<Cost>> {
    if r.get_ref("cost_source")?.as_str()? == "unpriced" {
        return Ok(None);
    }
    let mut usd: f64 = r.get("cost_cached_estimate_usd")?;
    if usd == 0.0 && r.get::<_, String>("cost_source")? != "reported" {
        usd = r.get("cost_usd")?;
    }
    Ok(Some(Cost {
        usd,
        baseline: r.get("cost_uncached_usd")?,
        savings: r.get("savings_usd")?,
        split: [0.; 4],
    }))
}
fn tokens(r: &Row) -> rusqlite::Result<Tokens> {
    let cached = r.get("cached_input_tokens")?;
    let mut tokens = Tokens {
        uncached: r.get::<_, i64>("input_tokens")? - cached,
        cached,
        output: r.get("output_tokens")?,
        reasoning: r.get("reasoning_output_tokens")?,
        writes: r.get("cache_write_tokens")?,
        w5: r.get("cache_write_5m_tokens")?,
        w1: r.get("cache_write_1h_tokens")?,
        ..Tokens::default()
    };
    let reported: i64 = r.get("total_tokens")?;
    if reported > 0 {
        tokens.unclassified = (reported - tokens.total()).max(0);
    }
    Ok(tokens)
}
fn read_session(r: &Row) -> rusqlite::Result<Snapshot> {
    Ok(Snapshot {
        id: r.get("session_id")?,
        title: r.get::<_, Option<String>>("title")?.unwrap_or_default(),
        model: r.get("model")?,
        reasoning_effort: r.get("reasoning_effort")?,
        created_at: parse_time(r.get("created_at")?),
        start_time: parse_time(r.get("start_time")?),
        end_time: parse_time(r.get("end_time")?),
        activity_at: parse_time(r.get("activity_at")?),
        tokens: tokens(r)?,
        calls: r.get("call_count")?,
        cost: cost(r)?,
        reported: r.get("reported_cost_usd")?,
        metadata: metadata(r.get("metadata_json")?),
        ..Default::default()
    })
}
fn read_events(db: &Connection, provider: &str, id: &str) -> DbResult<Vec<Call>> {
    let mut stmt = db.prepare_cached(
        "SELECT * FROM token_events WHERE provider=? AND session_id=? ORDER BY step_index",
    )?;
    let rows = stmt.query_map([provider, id], |r| {
        let mut meta = metadata(r.get("metadata_json")?);
        // Internal marker identifying the exact stored row if this event wins
        // reconciliation. The marker is removed by the metadata allowlist.
        meta["_retained_row_id"] = json!(r.get::<_, i64>("id")?);
        let mut event = Call {
            id: r.get::<_, Option<String>>("event_id")?.unwrap_or_default(),
            at: if r.get::<_, bool>("timestamp_missing")? {
                None
            } else {
                parse_time(r.get("timestamp")?)
            },
            model: r.get("model")?,
            tokens: tokens(r)?,
            cost: cost(r)?,
            reported: r.get("reported_cost_usd")?,
            metadata: meta,
        };
        if provider == "codex" && event.tokens.writes > 0 {
            event.note_codex_total(r.get("total_tokens")?);
        }
        Ok(event)
    })?;
    Ok(rows.collect::<rusqlite::Result<_>>()?)
}
fn rank(metadata: &Value) -> u8 {
    match metadata["token_origin"].as_str() {
        Some("agy-conversation-db") => 2,
        Some("agy-transcript-json") => 1,
        _ => 0,
    }
}
pub(super) fn fold_agy(db: &Connection, id: &str) -> DbResult<()> {
    let prefix = format!("antigravity:{id}");
    let provider: Option<String> = db
        .query_row(
            "SELECT provider FROM sessions WHERE session_id=?",
            [id],
            |r| r.get(0),
        )
        .optional()?;
    if provider.as_deref().is_some_and(|p| p != "antigravity") {
        return Err("usage session provider conflict".into());
    }
    if provider.is_some() {
        db.execute(
            "DELETE FROM token_events WHERE provider='antigravity' AND session_id=?",
            [&prefix],
        )?;
        db.execute(
            "DELETE FROM sessions WHERE provider='antigravity' AND session_id=?",
            [&prefix],
        )?;
    } else {
        db.execute(
            "UPDATE sessions SET session_id=? WHERE provider='antigravity' AND session_id=?",
            [id, &prefix],
        )?;
        db.execute(
            "UPDATE token_events SET session_id=? WHERE provider='antigravity' AND session_id=?",
            [id, &prefix],
        )?;
    }
    Ok(())
}
pub(super) fn upsert(
    db: &Connection,
    provider: &str,
    id: &str,
    s: &Snapshot,
    copied: bool,
) -> DbResult<bool> {
    let mut query =
        db.prepare_cached("SELECT * FROM sessions WHERE session_id=? AND provider=?")?;
    let existing = query.query_row([id, provider], read_session).optional()?;
    if existing.is_none() && copied {
        return Ok(false);
    }
    let mut prior = Vec::new();
    let merged;
    let mut selected = s;
    if let Some(mut old) = existing {
        let mut replace = false;
        if provider == "antigravity" {
            let a = rank(&s.metadata);
            let b = rank(&old.metadata);
            let alternate = s.metadata["estimated"] == true
                && old.metadata["estimated"] == true
                && s.metadata["capture_source_hash"].is_string()
                && old.metadata["capture_source_hash"].is_string()
                && s.metadata["capture_source_hash"] != old.metadata["capture_source_hash"];
            if a < b {
                return Ok(false);
            }
            replace = a > b || a > 0 || alternate;
            if a == b && replace && (s.calls, s.tokens.total()) < (old.calls, old.tokens.total()) {
                return Ok(false);
            }
        }
        let older = merge::manifest(&old.metadata);
        let current = merge::manifest(&s.metadata);
        if copied && (older.is_empty() || current.is_empty()) {
            return Ok(false);
        }
        if !replace
            && ((!older.is_empty() && current.is_empty())
                || older.is_empty()
                    && old.metadata["capture_source_hash"].is_string()
                    && !s.metadata["capture_source_hash"].is_string())
        {
            return Ok(false);
        }
        if provider == "codex" || !replace && !older.is_empty() {
            prior = read_events(db, provider, id)?;
        }
        if !replace && !older.is_empty() {
            old.events = if provider == "codex" {
                prior.clone()
            } else {
                std::mem::take(&mut prior)
            };
            let Some(combined) = merge::combine(old, s, copied)? else {
                return Ok(false);
            };
            merged = combined;
            selected = &merged;
        }
    }
    persist(db, provider, id, selected, &prior)?;
    Ok(true)
}
fn kind(cost: Option<Cost>, reported: Option<f64>) -> &'static str {
    if reported.is_some() {
        "reported"
    } else if cost.is_some() {
        "estimated"
    } else {
        "unpriced"
    }
}
fn event_id(provider: &str, id: &str, i: usize, e: &Call) -> String {
    if let Some(k) = merge::identity(e) {
        return k.into();
    }
    let t = e.tokens;
    let input = format!(
        "{provider}|{id}|{i}|{}|{}|{}|{}|{}|{}",
        e.at.map(time).unwrap_or_default(),
        e.model,
        t.uncached + t.cached,
        t.cached,
        t.output,
        t.total()
    );
    format!("sha256:{:x}", Sha256::digest(input))
}
fn tier(m: &Value) -> Option<&str> {
    m["service_tier"].as_str().filter(|s| {
        matches!(
            *s,
            "default" | "priority" | "fast" | "ultrafast" | "unknown"
        )
    })
}
fn eligible(m: &Value, s: &Snapshot) -> bool {
    m["synthetic"] != true
        && m.get("call_count").is_none_or(|n| n == 1)
        && s.metadata["capture_quality"] != "state-summary"
}
fn persisted_meta(
    provider: &str,
    s: &Snapshot,
    event: &Call,
    prior: Option<&Call>,
    model: &str,
) -> String {
    let mut meta = event.metadata.clone();
    let tier = if provider != "codex" || meta["_clear_service_tier"] == true {
        None
    } else if meta["service_tier"].is_null() {
        prior
            .filter(|p| p.model == model && p.tokens == event.tokens)
            .and_then(|p| tier(&p.metadata))
    } else {
        tier(&meta)
    };
    let size = |m: &Value| m["request_input_tokens"].as_i64().filter(|v| *v >= 0);
    let request = if provider == "codex" && eligible(&meta, s) {
        size(&meta).or_else(|| {
            prior
                .filter(|p| eligible(&p.metadata, s))
                .and_then(|p| size(&p.metadata))
        })
    } else {
        None
    };
    let tier = tier.map(str::to_owned);
    let fields = meta.as_object_mut().unwrap();
    fields.remove("service_tier");
    fields.remove("request_input_tokens");
    if let Some(tier) = tier {
        fields.insert("service_tier".into(), json!(tier));
    }
    if let Some(n) = request {
        fields.insert("request_input_tokens".into(), json!(n));
    }
    safe(&meta, EVENT_KEYS)
}
fn persist(
    db: &Connection,
    provider: &str,
    id: &str,
    s: &Snapshot,
    prior: &[Call],
) -> DbResult<()> {
    let stamp = s
        .start_time
        .or(s.created_at)
        .or_else(|| s.events.iter().filter_map(|e| e.at).min())
        .or(s.activity_at)
        .map(time)
        .unwrap_or_else(now);
    let model = if s.model.trim().is_empty() {
        "unknown"
    } else {
        s.model.trim()
    };
    let t = s.tokens;
    let c = s.cost.unwrap_or_default();
    let mut meta = s.metadata.clone();
    let obj = meta.as_object_mut().unwrap();
    obj.entry("token_source").or_insert(json!("reported"));
    obj.entry("estimated").or_insert(json!(false));
    let steps = meta["step_count"].as_i64().unwrap_or(0).max(s.calls);
    let changed = db
        .prepare_cached(include_str!("session.sql"))?
        .execute(params![
            id,
            stamp,
            &stamp[..10],
            model,
            s.title,
            t.uncached + t.cached,
            t.cached,
            t.output,
            t.writes,
            t.reasoning,
            if provider == "codex" {
                s.codex_total()
            } else {
                t.total()
            },
            s.calls,
            steps,
            s.reported.unwrap_or(c.usd),
            s.events.len() as i64 - 1,
            now(),
            provider,
            t.w5,
            t.w1,
            c.usd,
            c.baseline,
            c.savings,
            s.reported,
            kind(s.cost, s.reported),
            s.created_at.map(time),
            s.start_time.map(time),
            s.end_time.map(time),
            s.activity_at.map(time),
            s.reasoning_effort,
            safe(&meta, SESSION_KEYS)
        ])?;
    if changed != 1 {
        return Err("usage session provider conflict".into());
    }
    // A retained event can predate the current writer and contain fields that
    // cannot be represented by Call. Preserve its original columns exactly.
    let retained_ids: Vec<i64> = s
        .events
        .iter()
        .filter_map(|e| e.metadata["_retained_row_id"].as_i64())
        .collect();
    if retained_ids.is_empty() {
        db.prepare_cached("DELETE FROM token_events WHERE provider=? AND session_id=?")?
            .execute([provider, id])?;
    } else {
        db.prepare_cached(
            "DELETE FROM token_events WHERE provider=? AND session_id=?
             AND id NOT IN (SELECT value FROM json_each(?))",
        )?
        .execute(params![provider, id, serde_json::to_string(&retained_ids)?])?;
        // Move retained indices beyond both ranges before reordering them.
        // The unique (session_id, step_index) constraint stays valid even if
        // a new fragment sorts before every retained event.
        db.prepare_cached(
            "UPDATE token_events SET step_index=step_index + ?3 + (
                SELECT MAX(step_index) + 1 FROM token_events WHERE provider=?1 AND session_id=?2
             ) WHERE provider=?1 AND session_id=?2",
        )?
        .execute(params![provider, id, s.events.len() as i64])?;
    }
    let mut stmt = db.prepare_cached(
        "INSERT INTO token_events (
            session_id, step_index, timestamp, timestamp_missing, model, input_tokens,
            cached_input_tokens, output_tokens, cache_write_tokens, reasoning_output_tokens,
            total_tokens, cost_usd, provider, usage_semantics_version, cache_write_mode,
            cache_write_5m_tokens, cache_write_1h_tokens, event_id, cost_cached_estimate_usd,
            cost_uncached_usd, savings_usd, reported_cost_usd, cost_source, cost_currency, metadata_json
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,2,'additive',?,?,?,?,?,?,?,?,'USD',?)",
    )?;
    let prev: HashMap<_, _> = prior.iter().map(|e| (e.id.as_str(), e)).collect();
    let mut update_retained = db.prepare_cached(
        "UPDATE token_events SET step_index=?,metadata_json=?
         WHERE provider=? AND session_id=? AND id=?",
    )?;
    for (i, e) in s.events.iter().enumerate() {
        let eid = event_id(provider, id, i, e);
        let name = if e.model.trim().is_empty() {
            model
        } else {
            e.model.trim()
        };
        let data = persisted_meta(provider, s, e, prev.get(eid.as_str()).copied(), name);
        if let Some(row_id) = e.metadata["_retained_row_id"].as_i64() {
            if update_retained.execute(params![i as i64, data, provider, id, row_id])? != 1 {
                return Err("retained event row is missing".into());
            }
            continue;
        }
        let t = e.tokens;
        let c = e.cost.unwrap_or_default();
        stmt.execute(params![
            id,
            i as i64,
            e.at.map(time).as_deref().unwrap_or(&stamp),
            e.at.is_none(),
            name,
            t.uncached + t.cached,
            t.cached,
            t.output,
            t.writes,
            t.reasoning,
            if provider == "codex" {
                e.codex_total()
            } else {
                t.total()
            },
            e.reported.unwrap_or(c.usd),
            provider,
            t.w5,
            t.w1,
            eid,
            c.usd,
            c.baseline,
            c.savings,
            e.reported,
            kind(e.cost, e.reported),
            data
        ])?;
    }
    Ok(())
}
