//! Read the shared store through one SQLite snapshot. Never initialize a store on the read path.
use crate::{
    period::parse_timestamp_str as parse,
    pricing::{Catalog, Tariff, model_provider},
    types::*,
};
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
/// Validate a changed store without grouping or scanning provider sessions.
pub(crate) fn readable(path: &Path) -> bool {
    reader(path)
        .and_then(|db| db.query_row("SELECT EXISTS(SELECT 1 FROM sqlite_schema)", [], |_| Ok(())))
        .is_ok()
}

/// A cached bill contains no source identifiers. Discover aliases from the
/// store as usual so the pricing endpoint also sees them on a warm restart.
#[cfg(any(target_os = "macos", target_os = "linux"))]
pub(crate) fn discover(path: &Path, catalog: &Catalog) -> bool {
    // A feed can arrive after the bill has been served. Record the models
    // even if the current catalog only contains the bundled rates.
    let Some(revision) = models::Revision::current(path) else {
        return false;
    };
    reader(path)
        .and_then(|db| models::prime(&db, catalog, revision, "all"))
        .is_ok()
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
    use rusqlite::types::ValueRef;
    match row.get_ref(index) {
        Ok(ValueRef::Integer(value)) => value.max(0),
        Ok(ValueRef::Real(value)) if value.is_finite() && value >= 0.0 => value as i64,
        Ok(ValueRef::Text(value)) => std::str::from_utf8(value)
            .ok()
            .and_then(|raw| raw.trim().parse::<i64>().ok())
            .unwrap_or_default()
            .max(0),
        _ => 0,
    }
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
fn usage(row: &Row<'_>, tool: &str) -> Tokens {
    let input = count(row, 3);
    let cached = count(row, 4).min(input);
    let mut t = Tokens {
        uncached: input - cached,
        cached,
        output: count(row, 5),
        reasoning: count(row, 6),
        ..Tokens::default()
    };
    if text(row, 10) != "embedded_in_input" && !(text(row, 10).is_empty() && tool == "antigravity")
    {
        t.w5 = count(row, 8);
        t.w1 = count(row, 9);
        t.writes = count(row, 7).max(t.w5 + t.w1);
    }
    // Keep any excess on the originating call. It has no known input/output
    // rate. Legacy AGY totals may already include embedded cache writes.
    if t.total() == 0 || tool != "antigravity" {
        t.unclassified = (count(row, 17) - t.total()).max(0);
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

fn token_source(raw: Option<&str>) -> Option<&str> {
    let source = raw?.trim();
    if source.is_empty() {
        None
    } else if source.eq_ignore_ascii_case("estimated") {
        Some("estimated")
    } else if source.eq_ignore_ascii_case("reported") {
        Some("reported")
    } else {
        Some(source)
    }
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

    fn single_request(&self) -> bool {
        self.call_count.unwrap_or(1) == 1
            && matches!(self.synthetic, None | Some(Value::Bool(false)))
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
        let measured = meta.single_request();
        let timing = if measured { meta.timing() } else { None };
        let ttft = if measured {
            meta.first_token().map(|(n, k)| (n, self.strings.get(k)))
        } else {
            None
        };
        let provenance = token_source(meta.token_source)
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
        self.tokens += e.tokens;
        self.calls += e.calls;
        self.cost.usd += e.cost.usd;
        self.cost.baseline += e.cost.baseline;
        self.cost.savings += e.cost.savings;
        for (dest, value) in self.cost.split.iter_mut().zip(e.cost.split) {
            *dest += value;
        }
        self.latest = self.latest.max(e.at);
    }
    fn residual(&self, total: Tokens, reported: bool) -> Tokens {
        let t = self.tokens;
        let w5 = (total.w5 - t.w5).max(0);
        let w1 = (total.w1 - t.w1).max(0);
        let mut remainder = Tokens {
            uncached: (total.uncached - t.uncached).max(0),
            cached: (total.cached - t.cached).max(0),
            output: (total.output - t.output).max(0),
            reasoning: (total.reasoning - t.reasoning).max(0),
            writes: (total.writes - t.writes).max(w5 + w1),
            w5,
            w1,
            unclassified: 0,
        };
        if reported || t.unclassified > 0 || total.unclassified > 0 {
            // Preserve components we can reconcile. If the retained calls
            // classify more of a category than the header does, the positive
            // differences overlap and only the net token count is known.
            let budget = (total.total() - t.total()).max(0);
            if remainder.total() > budget {
                remainder = Tokens::default();
            }
            remainder.unclassified = budget - remainder.total();
        }
        remainder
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
// Determine how much of a second reported snapshot represents new events.
// Event IDs are the preferred identity; old rows without IDs use a fingerprint.
fn paired_reported_cost(
    stmt: &mut Statement<'_>,
    id: &str,
    raw_cost: Cost,
    old_cost: Cost,
) -> SqlResult<(Cost, bool)> {
    // The final column comes from the same SQL identity predicate used to
    // remove duplicate rows, so cost allocation cannot disagree with dedup.
    let mut rows = stmt.query(rusqlite::params![
        id,
        format!("antigravity:{id}"),
        "antigravity"
    ])?;
    let (mut raw_count, mut old_count, mut raw_unique, mut old_unique) = (0, 0, 0, 0);
    let (mut total, mut unique, mut calls, mut unique_calls) = (0, 0, 0, 0);
    while let Some(row) = rows.next()? {
        let is_raw = text(row, 0) == id;
        let matched = count(row, 20) > 0;
        if is_raw {
            raw_count += 1;
            if !matched {
                raw_unique += 1;
            }
        } else {
            old_count += 1;
            let tokens = usage(row, "antigravity").total();
            let meta = serde_json::from_str::<Value>(text(row, 11)).unwrap_or_default();
            let n = meta["call_count"].as_i64().unwrap_or(1).max(0);
            total += tokens;
            calls += n;
            if !matched {
                old_unique += 1;
                unique += tokens;
                unique_calls += n;
            }
        }
    }
    if raw_count == 0 || old_count == 0 {
        return Ok((
            if raw_cost.usd >= old_cost.usd {
                raw_cost
            } else {
                old_cost
            },
            false,
        ));
    }
    if old_unique == 0 {
        return Ok((raw_cost, false));
    }
    if raw_unique == 0 {
        return Ok((old_cost, true));
    }
    let share = if total > 0 {
        unique as f64 / total as f64
    } else if calls > 0 {
        unique_calls as f64 / calls as f64
    } else {
        1.0
    };
    let mut cost = raw_cost;
    cost.usd += old_cost.usd * share;
    cost.baseline += old_cost.baseline * share;
    cost.savings += old_cost.savings * share;
    for (dest, value) in cost.split.iter_mut().zip(old_cost.split) {
        *dest += value * share;
    }
    Ok((cost, true))
}

fn session_row(
    header: &Row<'_>,
    stmt: Option<&mut Statement<'_>>,
    paired: Option<&Row<'_>>,
    pair_cost: Option<(Cost, bool)>,
    tool: &str,
    window: &Window,
    pricing: &mut Pricing<'_>,
) -> SqlResult<Option<Session>> {
    let id = text(header, 0);
    let zone = window.end.timezone();
    let created = parse(text(header, 19), zone);
    // Adding the nullable start_time column to an original AGY table must
    // not hide the timestamp that used to locate aggregate-only sessions.
    let start = parse(text(header, 20), zone).or_else(|| {
        if tool == "antigravity" && matches!(text(header, 10), "" | "embedded_in_input") {
            parse(text(header, 2), zone)
        } else {
            None
        }
    });
    let end = parse(text(header, 21), zone);
    let activity = parse(text(header, 22), zone);
    let fallback = created.or(start).or(end).or(activity);
    let mut meta = serde_json::from_str::<Value>(text(header, 11))
        .ok()
        .filter(Value::is_object)
        .unwrap_or_else(|| json!({}));
    let provenance = token_source(meta["token_source"].as_str());
    let estimated = match provenance {
        Some("estimated") => true,
        Some("reported") => false,
        _ => meta["estimated"]
            .as_bool()
            .unwrap_or(provenance.is_none() && tool == "antigravity"),
    };
    let source = provenance
        .unwrap_or(if estimated { "estimated" } else { "reported" })
        .to_owned();
    meta["estimated"] = estimated.into();
    meta["token_source"] = source.as_str().into();
    let state_only = meta["capture_quality"] == "state-summary";
    let expected = count(header, 24);
    let hmodel = text(header, 1).trim();
    let mut header_usage = usage(header, tool);
    let mut expected = expected;
    let mut header_cost = reported(header);
    if let Some(other) = paired {
        let prior = usage(other, tool);
        header_usage.uncached = header_usage.uncached.max(prior.uncached);
        header_usage.cached = header_usage.cached.max(prior.cached);
        header_usage.output = header_usage.output.max(prior.output);
        header_usage.reasoning = header_usage.reasoning.max(prior.reasoning);
        header_usage.writes = header_usage.writes.max(prior.writes);
        header_usage.w5 = header_usage.w5.max(prior.w5);
        header_usage.w1 = header_usage.w1.max(prior.w1);
        header_usage.unclassified = header_usage.unclassified.max(prior.unclassified);
        expected = expected.max(count(other, 24));
        if let Some(other_cost) = reported(other) {
            if header_cost.is_none_or(|cost| other_cost.usd > cost.usd) {
                header_cost = Some(other_cost);
            }
        }
    }
    if let Some((cost, _)) = pair_cost {
        header_cost = Some(cost);
    }
    let mut combined = hmodel.to_owned();
    let mut mixed = false;
    let mut events = Vec::new();
    let mut totals = Totals::default();
    let mut excluded_writes = 0;
    if let Some(stmt) = stmt {
        let mut raw = if paired.is_some() {
            stmt.query(rusqlite::params![id, format!("antigravity:{id}"), tool])?
        } else {
            stmt.query(rusqlite::params![id, tool])?
        };
        while let Some(row) = raw.next()? {
            let at = if count(row, 18) > 0 {
                None
            } else {
                parse(text(row, 2), zone)
            }
            .or(fallback);
            let t = usage(row, tool);
            if t.writes > 0 && tool == "codex" {
                excluded_writes += t.codex_excluded_writes(count(row, 17));
            }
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
            let size = if tool == "codex" && !state_only && em.single_request() {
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
    if let Some((cost, true)) = pair_cost {
        // The old merger rebuilds event charges when reported snapshots have
        // distinct events, then allocates the merged reported total by usage.
        let token_total = totals.tokens.total();
        for event in &mut events {
            let share = if token_total > 0 {
                event.tokens.total() as f64 / token_total as f64
            } else {
                event.calls as f64 / totals.calls.max(1) as f64
            };
            event.cost = Cost {
                usd: cost.usd * share,
                baseline: cost.baseline * share,
                savings: cost.savings * share,
                split: [0.; 4],
            };
            event.reported = true;
        }
        totals.cost = cost;
    }
    // Reconcile only after counting the entire session. Filtering rows before
    // this point would charge out-of-window usage again at the fallback time.
    let all_reported =
        header_cost.is_some() && !events.is_empty() && events.iter().all(|event| event.reported);
    // A reported header can cover more than the retained calls. Include its
    // balance once in the lifetime receipt and timeline, without repricing it
    // or treating it as a dated call in a filtered view.
    let bounded_report = all_reported && window.start.is_some();
    let residual = if bounded_report {
        Tokens::default()
    } else {
        totals.residual(header_usage, all_reported)
    };
    let balance = header_cost
        .filter(|_| all_reported && !bounded_report)
        .map(|cost| Cost {
            usd: cost.usd - totals.cost.usd,
            baseline: cost.baseline - totals.cost.baseline,
            savings: cost.savings - totals.cost.savings,
            ..Cost::default()
        });
    let missing = (expected - totals.calls).max(0);
    let aggregate_only = events.is_empty();
    if aggregate_only
        || missing > 0
        || residual.total() > 0
        || residual.reasoning > 0
        || balance.is_some_and(|v| v.usd.abs() > 1e-9)
    {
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
            if all_reported {
                Some(balance.unwrap_or_default())
            } else {
                header_cost.filter(|_| aggregate_only)
            },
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
    let mut reported_total = count(header, 17).max(paired.map_or(0, |h| count(h, 17)));
    if header_usage.total() > 0 || reported_total > 0 {
        let mut authoritative = header_usage;
        // An excluded write can mask another call's unclassified tokens
        // in the header. Restore them only when all other counters agree.
        if excluded_writes > 0
            && totals.tokens.total() - excluded_writes == reported_total
            && (Tokens {
                unclassified: totals.tokens.unclassified,
                ..header_usage
            }) == totals.tokens
        {
            authoritative.unclassified = totals.tokens.unclassified;
        }
        if reported_total > 0 && authoritative.unclassified == 0 {
            authoritative.unclassified = totals
                .tokens
                .unclassified
                .min(reported_total.saturating_sub(authoritative.total()).max(0));
        }
        if totals.tokens.writes > authoritative.writes {
            let added = totals.tokens.writes - authoritative.writes;
            let included = added.min(authoritative.unclassified);
            authoritative.unclassified -= included;
            if reported_total > 0 {
                reported_total += added - included;
            }
            authoritative.writes = totals.tokens.writes;
            authoritative.w5 = totals.tokens.w5;
            authoritative.w1 = totals.tokens.w1;
        }
        if paired.is_some() {
            authoritative.uncached = authoritative.uncached.max(totals.tokens.uncached);
            authoritative.cached = authoritative.cached.max(totals.tokens.cached);
            authoritative.output = authoritative.output.max(totals.tokens.output);
            authoritative.reasoning = authoritative.reasoning.max(totals.tokens.reasoning);
            authoritative.writes = authoritative.writes.max(totals.tokens.writes);
            authoritative.w5 = authoritative.w5.max(totals.tokens.w5);
            authoritative.w1 = authoritative.w1.max(totals.tokens.w1);
            authoritative.unclassified = authoritative.unclassified.max(totals.tokens.unclassified);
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
    // Existing version-1 stores may contain both old prefixed and current raw
    // AGY IDs. Join the event streams before slicing so an event is counted
    // once even if only one copy has a timestamp inside the selected window.
    let mut pairs = HashSet::new();
    let mut paired_details = None;
    let mut paired_stats = None;
    let mut pair_header = None;
    if tool == "all" || tool == "antigravity" {
        let provider_filter = if headers.contains("provider") {
            "raw.provider='antigravity' AND old.provider='antigravity' AND"
        } else {
            ""
        };
        let mut query = db.prepare(&format!("SELECT raw.session_id FROM sessions raw JOIN sessions old ON old.session_id='antigravity:' || raw.session_id WHERE {provider_filter} substr(raw.session_id,1,12) != 'antigravity:'"))?;
        for id in query.query_map([], |row| row.get::<_, String>(0))? {
            pairs.insert(id?);
        }
        if !pairs.is_empty() {
            let header_filter = if headers.contains("provider") {
                " AND provider='antigravity'"
            } else {
                ""
            };
            pair_header = Some(db.prepare(&format!(
                "SELECT {} FROM sessions WHERE session_id=?{header_filter}",
                fields(&headers, HEAD)
            ))?);
        }
        if !pairs.is_empty() && events.contains("session_id") {
            let fingerprint = [
                "timestamp",
                "model",
                "input_tokens",
                "cached_input_tokens",
                "output_tokens",
                "reasoning_output_tokens",
                "cache_write_tokens",
                "cache_write_5m_tokens",
                "cache_write_1h_tokens",
                "total_tokens",
            ]
            .into_iter()
            .filter(|c| events.contains(*c))
            .map(|c| format!("e.{c} IS t.{c}"))
            .collect::<Vec<_>>()
            .join(" AND ");
            let no_id_match = if fingerprint.is_empty() {
                "0".to_string()
            } else {
                fingerprint
            };
            let same = if events.contains("event_id") {
                format!(
                    "((t.event_id IS NOT NULL AND t.event_id != '' AND e.event_id=t.event_id) OR ((t.event_id IS NULL OR t.event_id='') AND (e.event_id IS NULL OR e.event_id='') AND {no_id_match}))"
                )
            } else {
                no_id_match
            };
            let order = if events.contains("step_index") {
                " ORDER BY t.step_index, (t.session_id != ?1)"
            } else {
                ""
            };
            let event_provider = if events.contains("provider") {
                "t.provider=?3"
            } else {
                "?3 IS NOT NULL"
            };
            let match_provider = if events.contains("provider") {
                "e.provider=?3 AND"
            } else {
                ""
            };
            paired_details = Some(db.prepare(&format!("SELECT {} FROM token_events t WHERE t.session_id IN (?1,?2) AND {event_provider} AND (t.session_id=?1 OR NOT EXISTS (SELECT 1 FROM token_events e WHERE e.session_id=?1 AND {match_provider} {same})){order}", fields(&events, DETAIL)))?);
            paired_stats = Some(db.prepare(&format!("SELECT {}, EXISTS (SELECT 1 FROM token_events e WHERE e.session_id=CASE WHEN t.session_id=?1 THEN ?2 ELSE ?1 END AND {match_provider} {same}) FROM token_events t WHERE t.session_id IN (?1,?2) AND {event_provider}", fields(&events, DETAIL)))?);
        }
    }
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
        let filter_window = if source == "antigravity" && !pairs.is_empty() {
            " AND ?2 IS NOT NULL AND ?3 IS NOT NULL"
        } else {
            &coarse
        };
        let mut stmt = db.prepare(&format!(
            "SELECT {} FROM sessions WHERE {filter} {filter_window} ORDER BY {order}",
            fields(&headers, HEAD)
        ))?;
        let mut rows = stmt.query([source, lower.as_str(), upper.as_str()])?;
        let mut batch = Vec::new();
        while let Some(header) = rows.next()? {
            let id = text(header, 0);
            if source == "antigravity"
                && id
                    .strip_prefix("antigravity:")
                    .is_some_and(|raw| pairs.contains(raw))
            {
                continue;
            }
            let session = if source == "antigravity" && pairs.contains(id) {
                pair_header
                    .as_mut()
                    .unwrap()
                    .query_row([format!("antigravity:{id}")], |other| {
                        let pair_cost =
                            match (reported(header), reported(other), paired_stats.as_mut()) {
                                (Some(raw), Some(old), Some(stmt)) => {
                                    Some(paired_reported_cost(stmt, id, raw, old)?)
                                }
                                _ => None,
                            };
                        session_row(
                            header,
                            paired_details.as_mut(),
                            Some(other),
                            pair_cost,
                            source,
                            window,
                            &mut pricing,
                        )
                    })?
            } else {
                session_row(
                    header,
                    details.as_mut(),
                    None,
                    None,
                    source,
                    window,
                    &mut pricing,
                )?
            };
            if let Some(s) = session {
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
