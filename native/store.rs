//! Read the shared store through one SQLite snapshot. Never initialize a store on the read path.
use crate::{
    pricing::{Catalog, Tariff, model_provider},
    types::*,
};
use chrono::{DateTime, NaiveDate, NaiveDateTime, TimeZone, Utc};
use chrono_tz::Tz;
use rusqlite::{Connection, OpenFlags, Result as SqlResult, Row, Statement};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{
    collections::{HashMap, HashSet},
    env,
    path::{Path, PathBuf},
    sync::Arc,
    time::Duration,
};
mod models;
#[cfg(test)]
mod tests;

const TOOLS: [&str; 3] = ["antigravity", "claude-code", "codex"];

pub fn db_path() -> PathBuf {
    let home = PathBuf::from(env::var_os("HOME").unwrap_or_default());
    if let Some(raw) = env::var_os("AI_USAGE_DB_PATH").filter(|s| !s.is_empty()) {
        let path = PathBuf::from(raw);
        if let Ok(rest) = path.strip_prefix("~") {
            return home.join(rest);
        }
        return path;
    }
    home.join(".local/share/ai-usage/usage.db")
}

fn reader(path: &Path) -> SqlResult<Connection> {
    let conn = Connection::open_with_flags(
        path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )?;
    conn.busy_timeout(Duration::from_secs(2))?;
    conn.execute_batch("PRAGMA query_only=ON; PRAGMA cache_size=-512; BEGIN;")?;
    Ok(conn)
}
fn columns(db: &Connection, table: &str) -> SqlResult<HashSet<String>> {
    db.prepare("SELECT name FROM pragma_table_info(?1)")?
        .query_map([table], |r| r.get(0))?
        .collect()
}
fn provider_health(db: &Connection) -> SqlResult<Value> {
    let cols = columns(db, "sessions")?;
    let mut providers = json!({});
    if cols.is_empty() {
        return Ok(providers);
    }
    let key = if cols.contains("provider") {
        "provider"
    } else {
        "'antigravity'"
    };
    let last = if cols.contains("updated_at") {
        "MAX(updated_at)"
    } else {
        "NULL"
    };
    let mut stmt = db.prepare(&format!(
        "SELECT {key},count(*),{last} FROM sessions GROUP BY 1 ORDER BY 1"
    ))?;
    let mut rows = stmt.query([])?;
    while let Some(row) = rows.next()? {
        let tool = text(row, 0);
        if TOOLS.contains(&tool) {
            providers[tool] = json!({"sessions":row.get::<_,i64>(1)?,"last_write_at":row.get::<_,Option<String>>(2)?});
        }
    }
    if columns(db, "usage_capture_state")?.contains("provider") {
        let mut stmt = db.prepare("SELECT provider FROM usage_capture_state ORDER BY provider")?;
        let mut rows = stmt.query([])?;
        while let Some(row) = rows.next()? {
            let tool = text(row, 0);
            if TOOLS.contains(&tool) && providers.get(tool).is_none() {
                providers[tool] = json!({"sessions":0,"last_write_at":null});
            }
        }
    }
    Ok(providers)
}
pub fn health(path: &Path) -> Value {
    let exists = path.is_file();
    let mut result = json!({"database_exists":exists,"readable":false,"error":null,"path":path.to_string_lossy(),"providers":{}});
    if exists {
        match reader(path).and_then(|db| provider_health(&db)) {
            Ok(v) => {
                result["providers"] = v;
                result["readable"] = true.into();
            }
            Err(e) => result["error"] = e.to_string().into(),
        }
    }
    result
}

fn parse(raw: &str, zone: Tz) -> Option<Time> {
    let raw = raw.trim();
    if raw.is_empty() {
        return None;
    }
    if let Ok(t) = DateTime::parse_from_rfc3339(raw) {
        return Some(t.with_timezone(&zone));
    }
    if let Some(n) = raw.parse::<f64>().ok().filter(|x| x.is_finite()) {
        let micros = (n * if n > 1e11 { 1e3 } else { 1e6 }).round() as i64;
        return DateTime::<Utc>::from_timestamp_micros(micros).map(|t| t.with_timezone(&zone));
    }
    let wall = raw
        .parse::<NaiveDateTime>()
        .ok()
        .or_else(|| NaiveDateTime::parse_from_str(raw, "%Y-%m-%d %H:%M:%S%.f").ok())
        .or_else(|| raw.parse::<NaiveDate>().ok()?.and_hms_opt(0, 0, 0))?;
    zone.from_local_datetime(&wall).earliest()
}

fn utc(t: Option<Time>) -> Option<String> {
    t.map(|t| iso(t.with_timezone(&chrono_tz::UTC)))
}
fn text<'a>(row: &'a Row<'_>, index: usize) -> &'a str {
    row.get_ref(index)
        .ok()
        .and_then(|v| v.as_str().ok())
        .unwrap_or("")
}
fn count(row: &Row<'_>, index: usize) -> i64 {
    row.get::<_, i64>(index).unwrap_or_default().max(0)
}

// Select only fields used by the read path. Legacy databases may lack whole
// sets of columns. Every selected identifier comes from these constant lists.
const COMMON: &str = "session_id model timestamp input_tokens cached_input_tokens output_tokens reasoning_output_tokens cache_write_tokens cache_write_5m_tokens cache_write_1h_tokens cache_write_mode metadata_json reported_cost_usd cost_uncached_usd savings_usd cost_currency cost_source total_tokens";
const HEAD: &str = "title created_at start_time end_time activity_at reasoning_effort call_count";
const DETAIL: &str = "timestamp_missing event_id";

fn fields(cols: &HashSet<String>, extra: &str) -> String {
    COMMON
        .split_whitespace()
        .chain(extra.split_whitespace())
        .map(|name| {
            if cols.contains(name) {
                name
            } else {
                match name {
                    "start_time" if cols.contains("timestamp") => "timestamp",
                    "end_time" if cols.contains("updated_at") => "updated_at",
                    _ => "NULL",
                }
            }
        })
        .collect::<Vec<_>>()
        .join(",")
}
fn usage(row: &Row<'_>, legacy: bool) -> Tokens {
    let input = count(row, 3);
    let cached = count(row, 4).min(input);
    let mut t = Tokens {
        uncached: input - cached,
        cached,
        output: count(row, 5),
        reasoning: count(row, 6),
        ..Tokens::default()
    };
    if !matches!(text(row, 10), "embedded_in_input") && !(text(row, 10).is_empty() && legacy) {
        t.w5 = count(row, 8);
        t.w1 = count(row, 9);
        t.writes = count(row, 7).max(t.w5 + t.w1);
    }
    t
}
fn reported(row: &Row<'_>) -> Option<Cost> {
    let usd = row.get::<_, f64>(12).ok()?;
    let baseline = row
        .get::<_, f64>(13)
        .ok()
        .filter(|&x| x != 0.)
        .unwrap_or(usd);
    Some(Cost {
        usd,
        baseline,
        savings: row.get(14).unwrap_or(0.),
        split: [0.; 4],
    })
}

#[derive(Deserialize, Default)]
#[serde(default)]
struct Meta<'a> {
    #[serde(borrow)]
    service_tier: Option<&'a str>,
    request_input_tokens: Option<i64>,
    call_count: Option<i64>,
    synthetic: Option<Value>,
    #[serde(borrow)]
    token_source: Option<&'a str>,
    estimated: Option<bool>,
    tps_trustworthy: Option<bool>,
    tps_output_tokens: Option<i64>,
    tps_duration_seconds: Option<f64>,
    ttft_seconds: Option<f64>,
    #[serde(borrow)]
    ttft_kind: Option<&'a str>,
}
impl<'a> Meta<'a> {
    // Keep the fast borrowed decode for ordinary captures. For legacy values
    // an invalid optional field must not discard a valid tier or timestamp.
    fn tolerant(v: &'a Value) -> Self {
        Self {
            service_tier: v["service_tier"].as_str(),
            request_input_tokens: v["request_input_tokens"].as_i64(),
            call_count: v["call_count"].as_i64(),
            synthetic: v.get("synthetic").filter(|x| !x.is_null()).cloned(),
            token_source: v["token_source"].as_str(),
            estimated: v["estimated"].as_bool(),
            tps_trustworthy: v["tps_trustworthy"].as_bool(),
            tps_output_tokens: v["tps_output_tokens"].as_i64(),
            tps_duration_seconds: v["tps_duration_seconds"].as_f64(),
            ttft_seconds: v["ttft_seconds"].as_f64(),
            ttft_kind: v["ttft_kind"].as_str(),
        }
    }

    fn timing(&self) -> Option<(i64, f64)> {
        let n = self.tps_output_tokens?;
        let s = self.tps_duration_seconds?;
        (self.tps_trustworthy == Some(true) && n >= 32 && (1.0..=300.0).contains(&s))
            .then_some((n, s))
    }
    fn first_token(&self) -> Option<(f64, &str)> {
        let sec = self.ttft_seconds?;
        let kind = self.ttft_kind?;
        (sec > 0. && sec <= 300. && matches!(kind, "turn" | "recorded" | "derived"))
            .then_some((sec, kind))
    }
}

#[derive(Default)]
struct Intern(HashSet<Arc<str>>);
impl Intern {
    fn get(&mut self, s: &str) -> Arc<str> {
        if let Some(x) = self.0.get(s) {
            return x.clone();
        }
        let value: Arc<str> = Arc::from(s);
        self.0.insert(value.clone());
        value
    }
}

type RateKey = (Arc<str>, Option<Arc<str>>, bool);
struct Pricing<'a> {
    cat: &'a Catalog,
    rates: HashMap<RateKey, Tariff>,
    strings: Intern,
    provider: &'static str,
}
impl Pricing<'_> {
    fn event(
        &mut self,
        model: &str,
        at: Option<Time>,
        tokens: Tokens,
        source: &str,
        meta: Meta<'_>,
        size: Option<i64>,
        actual: Option<Cost>,
    ) -> Event {
        let model = self.strings.get(model);
        let tier = meta
            .service_tier
            .filter(|_| self.provider == "codex")
            .map(|x| self.strings.get(x));
        // Time-varying tariffs must always see the event's actual instant.
        let key = (
            model.clone(),
            tier.clone(),
            size.is_some_and(|n| n > 272_000),
        );
        let get = || {
            self.cat.tariff(
                model_provider(&model, self.provider),
                &model,
                tier.as_deref(),
                size,
                at,
            )
        };
        let dynamic;
        let cached = self.rates.entry(key).or_insert_with(get);
        let tariff = if cached.time_dependent {
            dynamic = get();
            &dynamic
        } else {
            &*cached
        };
        let calls = meta.call_count.unwrap_or(1).max(0);
        let measured = calls == 1 && meta.synthetic.is_none();
        let timing = if measured { meta.timing() } else { None };
        let ttft = if measured {
            meta.first_token().map(|(n, k)| (n, self.strings.get(k)))
        } else {
            None
        };
        let provenance = meta
            .token_source
            .or_else(|| {
                meta.estimated
                    .map(|v| if v { "estimated" } else { "reported" })
            })
            .unwrap_or(source);
        Event {
            at,
            model,
            canonical: tariff.canonical.clone(),
            provider: tariff.provider.clone(),
            tier,
            request_size: size,
            tokens,
            calls,
            cost: actual.unwrap_or_else(|| tariff.charge(tokens)),
            status: tariff.status.clone(),
            reported: actual.is_some(),
            source: self.strings.get(provenance),
            timing,
            ttft,
        }
    }
}

#[derive(Default)]
struct Totals {
    tokens: Tokens,
    calls: i64,
    cost: Cost,
    latest: Option<Time>,
}
impl Totals {
    fn add(&mut self, e: &Event) {
        let t = &mut self.tokens;
        t.uncached += e.tokens.uncached;
        t.cached += e.tokens.cached;
        t.output += e.tokens.output;
        t.reasoning += e.tokens.reasoning;
        t.writes += e.tokens.writes;
        t.w5 += e.tokens.w5;
        t.w1 += e.tokens.w1;
        self.calls += e.calls;
        self.cost.usd += e.cost.usd;
        self.cost.baseline += e.cost.baseline;
        self.cost.savings += e.cost.savings;
        for (dest, value) in self.cost.split.iter_mut().zip(e.cost.split) {
            *dest += value;
        }
        self.latest = self.latest.max(e.at);
    }
    fn residual(&self, total: Tokens) -> Tokens {
        let t = self.tokens;
        let w5 = (total.w5 - t.w5).max(0);
        let w1 = (total.w1 - t.w1).max(0);
        Tokens {
            uncached: (total.uncached - t.uncached).max(0),
            cached: (total.cached - t.cached).max(0),
            output: (total.output - t.output).max(0),
            reasoning: (total.reasoning - t.reasoning).max(0),
            writes: (total.writes - t.writes).max(w5 + w1),
            w5,
            w1,
        }
    }
    fn apply(&self, s: &mut Session, bounded: bool) {
        let t = self.tokens;
        let hit = if t.input() > 0 {
            format!("{:.2}", t.cached as f64 / t.input() as f64 * 100.)
                .parse::<f64>()
                .unwrap()
        } else {
            0.
        };
        let r = &mut s.row;
        r["uncached_input"] = t.uncached.into();
        r["cached_input"] = t.cached.into();
        r["total_input"] = t.input().into();
        r["cache_write"] = t.writes.into();
        r["cache_write_5m"] = t.w5.into();
        r["cache_write_1h"] = t.w1.into();
        r["output"] = t.output.into();
        r["reasoning_output"] = t.reasoning.into();
        r["total_tokens"] = t.total().into();
        r["call_count"] = self.calls.into();
        r["cache_hit_rate"] = hit.into();
        r["cost_cached_usd"] = self.cost.usd.into();
        r["cost_uncached_usd"] = self.cost.baseline.into();
        r["savings_usd"] = self.cost.savings.into();
        if !bounded || r.get("total_cost_usd").is_none() {
            r["total_cost_usd"] = self.cost.usd.into();
        }
        if bounded && let Some(t) = self.latest {
            r["activity_at"] = iso(t).into();
        }
        if r["reported_cost_usd"].is_number() {
            r["reported_cost_usd"] = self.cost.usd.into();
        }
        s.split = self.cost.split;
    }
}
fn trim_events(events: &mut Vec<Event>) {
    // A filtered slice may contain just a few events from a long session.
    if events.capacity().saturating_sub(events.len()) > events.len() / 4 {
        events.shrink_to_fit();
    }
}

fn select(session: &mut Session, w: &Window) -> bool {
    if w.start.is_none() {
        trim_events(&mut session.events);
        return true;
    }
    let mut totals = Totals::default();
    session.events.retain(|e| {
        let keep = e.at.is_some_and(|t| w.contains(t));
        if keep {
            totals.add(e);
        }
        keep
    });
    if session.events.is_empty() {
        return false;
    }
    trim_events(&mut session.events);
    totals.apply(session, true);
    true
}

/// Slice a covering snapshot without duplicating events outside the requested range.
pub fn slice(sessions: &[Session], window: &Window) -> Vec<Session> {
    if window.start.is_none() {
        return sessions.to_vec();
    }
    sessions
        .iter()
        .filter_map(|s| {
            let mut totals = Totals::default();
            let mut events: Vec<_> = s
                .events
                .iter()
                .filter(|e| e.at.is_some_and(|t| window.contains(t)))
                .inspect(|e| totals.add(e))
                .cloned()
                .collect();
            if events.is_empty() {
                return None;
            }
            trim_events(&mut events);
            let mut result = Session {
                row: s.row.clone(),
                events,
                split: s.split,
            };
            totals.apply(&mut result, true);
            Some(result)
        })
        .collect()
}
pub fn narrow(sessions: &mut Vec<Session>, window: &Window) {
    sessions.retain_mut(|s| select(s, window));
}

fn provider(tool: &'static str) -> &'static str {
    if tool == "claude-code" {
        "claude"
    } else {
        tool
    }
}
fn session_row(
    header: &Row<'_>,
    stmt: Option<&mut Statement<'_>>,
    tool: &str,
    window: &Window,
    pricing: &mut Pricing<'_>,
) -> SqlResult<Option<Session>> {
    let id = text(header, 0);
    let zone = window.end.timezone();
    let created = parse(text(header, 19), zone);
    let start = parse(text(header, 20), zone);
    let end = parse(text(header, 21), zone);
    let activity = parse(text(header, 22), zone);
    let fallback = created.or(start).or(end).or(activity);
    let mut meta = serde_json::from_str::<Value>(text(header, 11))
        .ok()
        .filter(Value::is_object)
        .unwrap_or_else(|| json!({}));
    let estimated = meta["estimated"].as_bool().unwrap_or_else(|| {
        meta["token_source"]
            .as_str()
            .map_or(tool == "antigravity", |s| s == "estimated")
    });
    meta["estimated"] = estimated.into();
    let source = meta["token_source"]
        .as_str()
        .unwrap_or(if estimated { "estimated" } else { "reported" })
        .to_owned();
    meta["token_source"] = source.as_str().into();
    let state_only = meta["capture_quality"] == "state-summary";
    let expected = count(header, 24);
    let hmodel = text(header, 1).trim();
    let header_usage = usage(header, tool == "antigravity");
    let header_cost = reported(header);
    let mut combined = hmodel.to_owned();
    let mut mixed = false;
    let mut events = Vec::new();
    let mut totals = Totals::default();
    if let Some(stmt) = stmt {
        let mut raw = stmt.query([id, tool])?;
        while let Some(row) = raw.next()? {
            let at = if count(row, 18) > 0 {
                None
            } else {
                parse(text(row, 2), zone)
            }
            .or(fallback);
            let t = usage(row, tool == "antigravity");
            let raw_meta = text(row, 11);
            let legacy;
            let em = match serde_json::from_str::<Meta<'_>>(raw_meta) {
                Ok(m) => m,
                Err(_) => {
                    legacy = serde_json::from_str::<Value>(raw_meta).unwrap_or_default();
                    Meta::tolerant(&legacy)
                }
            };
            let mut model = text(row, 1).trim();
            if model.is_empty() {
                model = hmodel
            }
            if !mixed && !matches!(model, "" | "mixed" | "unknown") && combined != model {
                if matches!(combined.as_str(), "" | "mixed" | "unknown") {
                    combined = model.to_owned();
                } else {
                    mixed = true;
                    combined = "mixed".to_owned();
                }
            }
            let size = if tool == "codex"
                && !state_only
                && em.synthetic.is_none()
                && em.call_count.unwrap_or(1) == 1
            {
                em.request_input_tokens.filter(|n| *n >= 0).or_else(|| {
                    text(row, 19)
                        .starts_with("resp_")
                        .then_some(t.uncached + t.cached)
                })
            } else {
                None
            };
            let e = pricing.event(model, at, t, &source, em, size, reported(row));
            if events.is_empty() {
                events.reserve(expected.clamp(1, 4096) as usize);
            }
            totals.add(&e);
            events.push(e);
        }
    }
    // Reconcile only after counting the entire session. Filtering rows before
    // this point would charge out-of-window usage again at the fallback time.
    let residual = totals.residual(header_usage);
    let missing = (expected - totals.calls).max(0);
    let aggregate_only = events.is_empty();
    if aggregate_only || missing > 0 || residual.total() > 0 || residual.reasoning > 0 {
        let em = Meta {
            call_count: Some(missing),
            ..Meta::default()
        };
        let e = pricing.event(
            &combined,
            fallback,
            residual,
            &source,
            em,
            None,
            header_cost.filter(|_| aggregate_only),
        );
        totals.add(&e);
        events.push(e);
    }
    // The SQLite reader constructs a CostEstimate for each stored event.
    // Keep reported event charges, but reprice every estimated one even when
    // the header is marked reported. Only the all-unpriceable case falls
    // back to allocating the header, as in _refresh_estimated_session_cost.
    if let Some(actual) = header_cost.filter(|_| {
        events.iter().all(|e| e.reported)
            || !events
                .iter()
                .any(|e| e.reported || e.status.as_ref() == "known")
    }) {
        let total = totals.tokens.total();
        for e in &mut events {
            if !e.reported {
                let fraction = if total > 0 {
                    e.tokens.total() as f64 / total as f64
                } else {
                    e.calls as f64 / totals.calls.max(1) as f64
                };
                e.cost = Cost {
                    usd: actual.usd * fraction,
                    baseline: actual.baseline * fraction,
                    savings: actual.savings * fraction,
                    split: [0.; 4],
                };
                e.reported = true;
            }
        }
        totals.cost = actual;
    }
    let any_reported = events.iter().any(|e| e.reported);
    let all_reported = events.iter().all(|e| e.reported);
    let any_rate = events.iter().any(|e| e.status.as_ref() == "known");
    let available = any_rate || any_reported;
    let unpriced_tier = events.iter().any(|e| {
        !e.reported
            && e.status.as_ref() != "known"
            && matches!(
                e.tier.as_deref(),
                Some("unknown" | "ultrafast" | "fast" | "priority")
            )
    });
    let cost_source = if all_reported {
        "reported"
    } else if !available {
        "unavailable"
    } else if any_reported || unpriced_tier {
        "mixed"
    } else {
        "estimated"
    };
    let status = if available {
        cost_source
    } else if unpriced_tier {
        "unpriced"
    } else {
        events[0].status.as_ref()
    };
    let prefix = format!("{tool}:");
    let mut row = json!({
        "id":id.strip_prefix(&prefix).unwrap_or(id),"tool":tool,"title":header.get::<_,Option<String>>(18)?,
        "model":combined,"created_at":utc(created),"start_time":utc(start),"end_time":utc(end),
        "activity_at":utc(activity),"reasoning_effort":header.get::<_,Option<String>>(23)?,
        "cost_available":available&&!unpriced_tier,"cost_source":cost_source,"pricing_status":status,
        "estimated":estimated,"token_source":source,"metadata":meta
    });
    if tool != pricing.provider {
        row["provider"] = pricing.provider.into();
    }
    if available {
        row["reported_cost_usd"] = json!(all_reported.then_some(totals.cost.usd));
        row["currency"] = header
            .get::<_, Option<String>>(15)?
            .unwrap_or_else(|| "USD".into())
            .into();
    } else if !unpriced_tier {
        row["canonical_model"] = Value::Null;
    }
    // The all-time contract keeps the authoritative session counters. A
    // corrected call can temporarily be larger than that header. Bounded
    // slices, the ledger and charts still use the call's corrected counts.
    let mut reported_total = count(header, 17);
    if header_usage.total() > 0 || reported_total > 0 {
        let mut authoritative = header_usage;
        if totals.tokens.writes > authoritative.writes {
            if reported_total > 0 {
                reported_total += totals.tokens.writes - authoritative.writes;
            }
            authoritative.writes = totals.tokens.writes;
            authoritative.w5 = totals.tokens.w5;
            authoritative.w1 = totals.tokens.w1;
        }
        totals.tokens = authoritative;
    }
    if reported_total > 0 && totals.tokens.total() > 0 && reported_total != totals.tokens.total() {
        row["reported_total_tokens"] = reported_total.into();
    }
    let mut session = Session {
        row,
        events,
        split: [0.; 4],
    };
    totals.apply(&mut session, false);
    if totals.tokens.total() == 0 && reported_total > 0 {
        session.row["total_tokens"] = reported_total.into();
    }
    if !select(&mut session, window) {
        return Ok(None);
    }
    Ok(Some(session))
}

// A session can span days, contain an epoch value, or have an old header
// followed by a recent call. This optional coarse prefilter must only rule
// out sessions for which neither the fallback nor any event can be in range.
// Keep neighbouring UTC dates for offsets, then test exact instants in Rust.
fn candidates(
    headers: &HashSet<String>,
    events: &HashSet<String>,
    w: &Window,
) -> (String, String, String) {
    let Some(start) = w.start else {
        return (
            " AND ?2 IS NOT NULL AND ?3 IS NOT NULL".into(),
            String::new(),
            String::new(),
        );
    };
    if !["session_id", "timestamp", "provider"]
        .iter()
        .all(|&k| events.contains(k) && headers.contains(k))
    {
        return (
            " AND ?2 IS NOT NULL AND ?3 IS NOT NULL".into(),
            String::new(),
            String::new(),
        );
    }
    let possible =
        |expr: &str| format!("({expr}>=?2 AND {expr}<?3 OR {expr} NOT GLOB '????-??-??*')");
    let mut checks = vec![];
    for name in [
        "created_at",
        "start_time",
        "end_time",
        "activity_at",
        "timestamp",
        "updated_at",
    ] {
        if headers.contains(name) && !(name == "updated_at" && headers.contains("end_time")) {
            checks.push(possible(&format!("sessions.{name}")));
        }
    }
    checks.push(format!("EXISTS(SELECT 1 FROM token_events e WHERE e.provider=?1 AND e.session_id=sessions.session_id AND {})",possible("e.timestamp")));
    let day = start.naive_utc().date();
    let last = w.end.naive_utc().date();
    (
        format!(" AND ({})", checks.join(" OR ")),
        day.pred_opt().unwrap_or(day).to_string(),
        last.checked_add_days(chrono::Days::new(2))
            .unwrap_or(last)
            .to_string(),
    )
}

fn read<T>(
    project: fn(Session) -> T,
    db: &Connection,
    revision: Option<models::Revision>,
    tool: &str,
    window: &Window,
    catalog: &Catalog,
) -> SqlResult<Vec<T>> {
    let headers = columns(db, "sessions")?;
    if !headers.contains("session_id") || !headers.contains("model") {
        return Ok(vec![]);
    }
    let events = columns(db, "token_events")?;
    if let Some(rev) = revision
        && ["session_id", "provider", "model"]
            .iter()
            .all(|&k| headers.contains(k) && events.contains(k))
    {
        models::prime(db, catalog, rev, tool)?;
    }
    let mut details = if events.contains("session_id") {
        let filter = if events.contains("provider") {
            "provider=?2"
        } else {
            "?2 IS NOT NULL"
        };
        let order = if events.contains("step_index") {
            " ORDER BY step_index"
        } else {
            ""
        };
        Some(db.prepare(&format!(
            "SELECT {} FROM token_events WHERE session_id=?1 AND {filter}{order}",
            fields(&events, DETAIL)
        ))?)
    } else {
        None
    };
    let (coarse, lower, upper) = candidates(&headers, &events, window);
    let mut result = Vec::new();
    for source in TOOLS {
        if tool != "all" && tool != source
            || !headers.contains("provider") && source != "antigravity"
        {
            continue;
        }
        let mut pricing = Pricing {
            cat: catalog,
            rates: HashMap::new(),
            strings: Intern::default(),
            provider: provider(source),
        };
        let filter = if headers.contains("provider") {
            "provider=?1"
        } else {
            "?1 IS NOT NULL"
        };
        let order = if headers.contains("timestamp") {
            "timestamp,session_id"
        } else {
            "session_id"
        };
        let mut stmt = db.prepare(&format!(
            "SELECT {} FROM sessions WHERE {filter} {coarse} ORDER BY {order}",
            fields(&headers, HEAD)
        ))?;
        let mut rows = stmt.query([source, lower.as_str(), upper.as_str()])?;
        let mut batch = Vec::new();
        while let Some(header) = rows.next()? {
            if let Some(s) = session_row(header, details.as_mut(), source, window, &mut pricing)? {
                let key = text(header, 22);
                let key = if !key.is_empty() {
                    key
                } else if !text(header, 19).is_empty() {
                    text(header, 19)
                } else {
                    text(header, 0)
                };
                batch.push((key.to_owned(), project(s)));
            }
        }
        batch.sort_by(|a, b| b.0.cmp(&a.0));
        result.extend(batch.into_iter().map(|(_, session)| session));
    }
    Ok(result)
}

fn load_as<T>(
    project: fn(Session) -> T,
    path: &Path,
    tool: &str,
    window: &Window,
    catalog: &Catalog,
) -> Result<Vec<T>, String> {
    if !path.is_file() {
        return Ok(vec![]);
    }
    let revision = if catalog.has_feed() {
        models::Revision::current(path)
    } else {
        None
    };
    reader(path)
        .and_then(|db| read(project, &db, revision, tool, window, catalog))
        .map_err(|e| e.to_string())
}

pub fn load(
    path: &Path,
    tool: &str,
    window: &Window,
    catalog: &Catalog,
) -> Result<Vec<Session>, String> {
    load_as(std::convert::identity, path, tool, window, catalog)
}

/// Keep only the public projection for the Sessions page. This drops each
/// session's calls as soon as it has been priced and sliced.
pub fn load_rows(
    path: &Path,
    tool: &str,
    window: &Window,
    catalog: &Catalog,
) -> Result<Vec<Value>, String> {
    load_as(|s| s.row, path, tool, window, catalog)
}

/// Divide a common snapshot without copying whole months of per-call records.
/// The previous window is exclusive at its end; some sessions can span both.
pub fn partition(sessions: &mut Vec<Session>, current: &Window, previous: &Window) -> Vec<Session> {
    let mut earlier = Vec::new();
    let combined = std::mem::take(sessions);
    for mut s in combined {
        let selected = current.start.is_none()
            || s.events
                .iter()
                .any(|e| e.at.is_some_and(|t| current.contains(t)));
        if selected {
            earlier.extend(slice(std::slice::from_ref(&s), previous));
            if select(&mut s, current) {
                sessions.push(s);
            }
        } else if select(&mut s, previous) {
            earlier.push(s);
        }
    }
    earlier
}
