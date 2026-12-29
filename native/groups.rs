//! Session lineage, grouping and paginated session responses.
use crate::types::{Params, round_usd};
#[path = "groups/casefold.rs"]
mod casefold;
use chrono::{DateTime, NaiveDateTime, TimeZone, Utc};
use rusqlite::{Connection, OpenFlags};
use serde_json::{Map, Value, json};
use std::{
    collections::{BTreeMap, HashMap, HashSet},
    env, fs,
    path::{Path, PathBuf},
    sync::{Mutex, OnceLock},
    time::{Duration, Instant},
};

type Key = (String, String);
type Edges = HashMap<Key, Key>;
const COUNTERS: [&str; 10] = [
    "call_count",
    "uncached_input",
    "cached_input",
    "total_input",
    "cache_write",
    "cache_write_5m",
    "cache_write_1h",
    "output",
    "reasoning_output",
    "total_tokens",
];
const COSTS: [&str; 3] = ["cost_cached_usd", "cost_uncached_usd", "savings_usd"];
const FIELDS: [&str; 4] = ["title", "model", "tool", "id"];
const T3_SQL: &str = r#"SELECT child.provider, CASE WHEN json_valid(child.payload_json) THEN json_extract(child.payload_json, '$.nativeThreadRef.nativeId') END, parent.provider, CASE WHEN json_valid(parent.payload_json) THEN json_extract(parent.payload_json, '$.nativeThreadRef.nativeId') END FROM orchestration_v2_projection_subagents AS agent JOIN orchestration_v2_projection_nodes AS node ON node.node_id = agent.parent_node_id JOIN orchestration_v2_projection_provider_threads AS parent ON parent.provider_thread_id = node.provider_thread_id JOIN orchestration_v2_projection_provider_threads AS child ON child.provider_thread_id = agent.provider_thread_id WHERE agent.origin = 'app_owned'"#;
const T3_FALLBACK: &str = r#"SELECT child.provider, CASE WHEN json_valid(child.payload_json) THEN json_extract(child.payload_json, '$.nativeThreadRef.nativeId') END, parent.provider, CASE WHEN json_valid(parent.payload_json) THEN json_extract(parent.payload_json, '$.nativeThreadRef.nativeId') END FROM orchestration_v2_projection_subagents AS agent JOIN orchestration_v2_projection_nodes AS node ON node.node_id = agent.parent_node_id JOIN orchestration_v2_projection_provider_threads AS child ON child.provider_thread_id = agent.provider_thread_id JOIN orchestration_v2_projection_provider_threads AS parent ON parent.thread_id = node.thread_id AND parent.owner_node_id IS NULL WHERE agent.origin = 'app_owned' AND node.kind = 'root_turn' AND node.thread_id = agent.thread_id AND node.provider_thread_id IS NULL AND node.thread_id IN (
    SELECT thread_id FROM orchestration_v2_projection_provider_threads
    WHERE owner_node_id IS NULL GROUP BY thread_id HAVING count(*) = 1
)"#;

fn string(v: &Value, k: &str) -> String {
    v.get(k).and_then(Value::as_str).unwrap_or("").to_owned()
}
fn canonical(s: &str) -> String {
    match s.trim().to_lowercase().as_str() {
        "agy" | "gemini" => "antigravity".into(),
        "claude" => "claude-code".into(),
        x => x.to_owned(),
    }
}
fn key(row: &Value) -> Key {
    (canonical(&string(row, "tool")), string(row, "id"))
}
fn home(keys: &[&str], suffix: &str) -> PathBuf {
    let root = keys
        .iter()
        .find_map(|k| env::var_os(k).filter(|s| !s.is_empty()))
        .map(PathBuf::from)
        .or_else(|| env::var_os("HOME").map(|p| PathBuf::from(p).join(suffix)))
        .unwrap_or_default();
    if root.starts_with("~") {
        env::var_os("HOME")
            .map(|h| PathBuf::from(h).join(root.strip_prefix("~").unwrap_or(Path::new(""))))
            .unwrap_or(root)
    } else {
        root
    }
}
fn open(path: &Path) -> Option<Connection> {
    let conn = Connection::open_with_flags(
        path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )
    .ok()?;
    conn.busy_timeout(Duration::from_millis(100)).ok()?;
    Some(conn)
}
fn read_pairs(path: &Path, sql: &str) -> Vec<(String, String)> {
    let Some(c) = open(path) else { return vec![] };
    let Ok(mut s) = c.prepare(sql) else {
        return vec![];
    };
    let Ok(rows) = s.query_map([], |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))) else {
        return vec![];
    };
    rows.filter_map(Result::ok).collect()
}
fn valid_edge(child: Key, parent: Key) -> Option<(Key, Key)> {
    if child.1.trim().is_empty() || parent.1.trim().is_empty() || child == parent {
        None
    } else {
        Some((child, parent))
    }
}
fn native_edges(claude: &Path, codex: &Path, gemini: &Path) -> Vec<(Key, Key)> {
    let mut result = Vec::new();
    if let Ok(projects) = fs::read_dir(claude.join("projects")) {
        for p in projects.flatten() {
            if let Ok(sessions) = fs::read_dir(p.path()) {
                for session in sessions.flatten() {
                    if session.file_type().is_ok_and(|kind| kind.is_file()) {
                        continue;
                    }
                    let parent = session.file_name().to_string_lossy().to_string();
                    if let Ok(files) = fs::read_dir(session.path().join("subagents")) {
                        for file in files.flatten() {
                            let path = file.path();
                            let Some(stem) = path.file_stem().and_then(|s| s.to_str()) else {
                                continue;
                            };
                            if path.extension().and_then(|s| s.to_str()) != Some("jsonl")
                                || !stem.starts_with("agent-")
                            {
                                continue;
                            }
                            if let Some(e) = valid_edge(
                                ("claude-code".into(), stem.into()),
                                ("claude-code".into(), parent.clone()),
                            ) {
                                result.push(e)
                            }
                        }
                    }
                }
            }
        }
    }
    for (child, parent) in read_pairs(
        &codex.join("state_5.sqlite"),
        "SELECT child_thread_id, parent_thread_id FROM thread_spawn_edges",
    ) {
        if let Some(e) = valid_edge(("codex".into(), child), ("codex".into(), parent)) {
            result.push(e)
        }
    }
    for dir in [
        "antigravity-cli",
        "antigravity",
        "antigravity-ide",
        "antigravity-acp",
    ] {
        for (child, parent) in read_pairs(
            &gemini.join(dir).join("conversation_summaries.db"),
            "SELECT conversation_id, parent_conversation_id FROM conversation_summaries WHERE parent_conversation_id IS NOT NULL AND parent_conversation_id <> ''",
        ) {
            if let Some(e) = valid_edge(
                ("antigravity".into(), child),
                ("antigravity".into(), parent),
            ) {
                result.push(e)
            }
        }
    }
    result
}
fn t3_provider(s: &str) -> Option<&'static str> {
    match s {
        "claudeAgent" => Some("claude-code"),
        "codex" => Some("codex"),
        "antigravity" => Some("antigravity"),
        _ => None,
    }
}
fn t3_edges(path: &Path) -> Vec<(Key, Key)> {
    let Some(c) = open(path) else { return vec![] };
    let mut result = Vec::new();
    for sql in [T3_SQL, T3_FALLBACK] {
        let Ok(mut s) = c.prepare(sql) else { continue };
        let Ok(rows) = s.query_map([], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
                r.get::<_, String>(3)?,
            ))
        }) else {
            continue;
        };
        for (cp, ci, pp, pi) in rows.flatten() {
            if let (Some(cp), Some(pp)) = (t3_provider(&cp), t3_provider(&pp)) {
                if let Some(edge) = valid_edge((cp.into(), ci), (pp.into(), pi)) {
                    result.push(edge)
                }
            }
        }
    }
    result
}
fn unambiguous(edges: Vec<(Key, Key)>) -> Edges {
    let mut candidates: HashMap<Key, HashSet<Key>> = HashMap::new();
    for (a, b) in edges {
        if a != b {
            candidates.entry(a).or_default().insert(b);
        }
    }
    candidates
        .into_iter()
        .filter_map(|(child, parents)| {
            if parents.len() == 1 {
                Some((child, parents.into_iter().next().unwrap()))
            } else {
                None
            }
        })
        .collect()
}
fn read_parents(claude: &Path, codex: &Path, gemini: &Path, t3: &Path) -> Edges {
    let mut map = unambiguous(t3_edges(&t3.join("userdata/statev2.sqlite")));
    map.extend(unambiguous(native_edges(claude, codex, gemini)));
    map
}
/// Immediate parent links from native provider metadata and T3's local projection.
pub fn parents() -> Edges {
    static CACHE: OnceLock<Mutex<Option<(Instant, Edges, [PathBuf; 4])>>> = OnceLock::new();
    let paths = [
        home(&["CLAUDE_CONFIG_DIR", "CLAUDE_DIR"], ".claude"),
        home(&["CODEX_HOME"], ".codex"),
        home(&["GEMINI_HOME"], ".gemini"),
        home(&["T3CODE_HOME"], ".t3"),
    ];
    let Ok(mut cache) = CACHE.get_or_init(|| Mutex::new(None)).lock() else {
        return read_parents(&paths[0], &paths[1], &paths[2], &paths[3]);
    };
    if let Some((at, links, saved)) = cache.as_ref() {
        if *saved == paths && at.elapsed() < Duration::from_secs(30) {
            return links.clone();
        }
    }
    let links = read_parents(&paths[0], &paths[1], &paths[2], &paths[3]);
    *cache = Some((Instant::now(), links.clone(), paths));
    links
}
fn identity_rows(path: &Path, keys: &HashSet<Key>) -> HashMap<Key, Value> {
    let mut out = HashMap::new();
    if let Some(conn) = open(path) {
        let columns: HashSet<String> = conn
            .prepare("PRAGMA table_info(sessions)")
            .ok()
            .and_then(|mut q| {
                q.query_map([], |r| r.get::<_, String>(1))
                    .ok()
                    .map(|v| v.filter_map(Result::ok).collect())
            })
            .unwrap_or_default();
        if columns.contains("session_id") && columns.contains("model") {
            let has_provider = columns.contains("provider");
            let title = if columns.contains("title") {
                "title"
            } else {
                "NULL"
            };
            let sql = if has_provider {
                format!("SELECT model,{title} FROM sessions WHERE provider=?1 AND session_id=?2")
            } else {
                format!("SELECT model,{title} FROM sessions WHERE session_id=?1")
            };
            if let Ok(mut q) = conn.prepare(&sql) {
                for (provider, id) in keys {
                    if !has_provider && provider != "antigravity" {
                        continue;
                    }
                    let prefix = format!("{provider}:");
                    let native = id.strip_prefix(&prefix).unwrap_or(id);
                    let stored = if provider == "antigravity" {
                        native.to_owned()
                    } else {
                        format!("{prefix}{native}")
                    };
                    let row = if has_provider {
                        q.query_row([provider, &stored], |r| {
                            Ok((
                                r.get::<_, Option<String>>(0)?,
                                r.get::<_, Option<String>>(1)?,
                            ))
                        })
                    } else {
                        q.query_row([&stored], |r| {
                            Ok((
                                r.get::<_, Option<String>>(0)?,
                                r.get::<_, Option<String>>(1)?,
                            ))
                        })
                    };
                    if let Ok((model, title)) = row {
                        out.insert(
                            (provider.clone(), id.clone()),
                            json!({"tool":provider,"id":id,"model":model,"title":title}),
                        );
                    }
                }
            }
        }
    }

    let missing: Vec<_> = keys
        .iter()
        .filter(|k| k.0 == "codex" && !out.contains_key(*k))
        .collect();
    if !missing.is_empty() {
        if let Some(conn) = open(&home(&["CODEX_HOME"], ".codex").join("state_5.sqlite")) {
            if let Ok(mut s) = conn.prepare("SELECT title,model FROM threads WHERE id=?1") {
                for k in missing {
                    if let Ok((title, model)) = s.query_row([&k.1], |r| {
                        Ok((
                            r.get::<_, Option<String>>(0)?,
                            r.get::<_, Option<String>>(1)?,
                        ))
                    }) {
                        let supplied = title.unwrap_or_default();
                        let title = supplied
                            .lines()
                            .map(str::trim)
                            .find(|s| !s.is_empty())
                            .map(str::to_owned)
                            .unwrap_or_else(|| {
                                format!("Codex Session {}", k.1.chars().take(8).collect::<String>())
                            });
                        out.insert(k.clone(),json!({"tool":"codex","id":k.1,"title":title,"model":model.unwrap_or_default().trim()}));
                    }
                }
            }
        }
    }
    out
}
fn activity(row: &Value) -> Value {
    for name in ["activity_at", "created_at", "start_time"] {
        if let Some(v) = row.get(name) {
            if !v.is_null() && v.as_str() != Some("") {
                return v.clone();
            }
        }
    }
    Value::Null
}
fn activity_time(row: &Value) -> i64 {
    let raw = activity(row);
    if let Some(s) = raw.as_str() {
        if let Ok(t) = DateTime::parse_from_rfc3339(s) {
            return t.timestamp_micros();
        }
        if let Ok(t) = NaiveDateTime::parse_from_str(s, "%Y-%m-%dT%H:%M:%S%.f") {
            return Utc.from_utc_datetime(&t).timestamp_micros();
        }
        if let Ok(f) = s.parse::<f64>() {
            return (if f > 1e11 { f * 1000.0 } else { f * 1e6 }) as i64;
        }
    }
    if let Some(f) = raw.as_f64() {
        return (if f > 1e11 { f * 1000.0 } else { f * 1e6 }) as i64;
    }
    i64::MIN
}
fn num(v: &Value, key: &str) -> f64 {
    v.get(key).and_then(Value::as_f64).unwrap_or(0.0)
}
fn has_cost(row: &Value) -> bool {
    if let Some(b) = row.get("cost_available").and_then(Value::as_bool) {
        return b;
    }
    let status = row
        .get("pricing_status")
        .or_else(|| row.get("cost_source"))
        .and_then(Value::as_str)
        .unwrap_or("");
    !["unknown", "unpriced", "ambiguous", "unavailable"].contains(&status)
        && row.get("cost_cached_usd").is_some_and(|v| !v.is_null())
}
fn metrics(rows: &[&Value]) -> Map<String, Value> {
    let mut m = Map::new();
    for field in COUNTERS {
        m.insert(
            field.into(),
            json!(
                rows.iter()
                    .map(|r| r.get(field).and_then(Value::as_i64).unwrap_or(0))
                    .sum::<i64>()
            ),
        );
    }
    let denominator = rows
        .iter()
        .map(|r| num(r, "uncached_input") + num(r, "cached_input") + num(r, "cache_write"))
        .sum::<f64>();
    let numerator = rows.iter().map(|r| num(r, "cached_input")).sum::<f64>();
    m.insert(
        "cache_hit_rate".into(),
        json!(if denominator > 0.0 {
            (numerator / denominator * 10000.0).round_ties_even() / 100.0
        } else {
            0.0
        }),
    );
    let priced: Vec<_> = rows.iter().filter(|r| has_cost(r)).collect();
    for field in COSTS {
        m.insert(
            field.into(),
            json!(round_usd(priced.iter().map(|r| num(r, field)).sum())),
        );
    }
    m.insert("total_cost_usd".into(), m["cost_cached_usd"].clone());
    m.insert(
        "cost_available".into(),
        json!(rows.is_empty() || !priced.is_empty()),
    );
    m.insert(
        "cost_partial".into(),
        json!(!priced.is_empty() && priced.len() < rows.len()),
    );
    let sources: HashSet<_> = rows
        .iter()
        .map(|r| {
            r.get("token_source")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
                .unwrap_or(
                    if r.get("estimated").and_then(Value::as_bool) == Some(true) {
                        "estimated"
                    } else {
                        "reported"
                    },
                )
        })
        .collect();
    let source = if sources.len() == 1 && sources.contains("estimated") {
        "estimated"
    } else if sources.iter().all(|s| *s == "reported") {
        "reported"
    } else {
        "mixed"
    };
    m.insert("token_source".into(), json!(source));
    m.insert("estimated".into(), json!(source == "estimated"));
    m.insert(
        "activity_at".into(),
        rows.iter()
            .rev()
            .max_by_key(|r| activity_time(r))
            .map(|r| activity(r))
            .unwrap_or(Value::Null),
    );
    m
}
fn display(row: &Value) -> Map<String, Value> {
    FIELDS
        .iter()
        .map(|f| (f.to_string(), row.get(*f).cloned().unwrap_or(Value::Null)))
        .collect()
}
pub fn matches_session_words(row: &Value, words: &[String]) -> bool {
    let fields: Vec<_> = FIELDS
        .iter()
        .map(|f| casefold::fold(&string(row, f)))
        .collect();
    words
        .iter()
        .all(|word| fields.iter().any(|f| f.contains(word)))
}
fn roots(rows: &[&Value], links: &Edges, identities: &HashMap<Key, &Value>) -> HashMap<Key, Key> {
    let active: HashSet<_> = rows.iter().map(|r| key(r)).collect();
    let mut resolved = HashMap::new();
    for start in &active {
        let mut path = Vec::new();
        let mut seen = HashSet::new();
        let mut current = Some(start.clone());
        let mut cycle = false;
        while let Some(k) = current.clone() {
            if !seen.insert(k.clone()) {
                cycle = true;
                break;
            }
            path.push(k.clone());
            current = links.get(&k).cloned();
        }
        if cycle {
            resolved.insert(start.clone(), start.clone());
            continue;
        }
        let root = path
            .iter()
            .rev()
            .find(|k| active.contains(*k) || identities.contains_key(*k))
            .cloned()
            .unwrap_or_else(|| start.clone());
        resolved.insert(start.clone(), root);
    }
    resolved
}
fn missing_ancestors(rows: &[&Value], links: &Edges) -> HashSet<Key> {
    let active: HashSet<_> = rows.iter().map(|r| key(r)).collect();
    let mut missing = HashSet::new();
    let mut seen = HashSet::new();
    for row in rows {
        let mut current = links.get(&key(row));
        while let Some(k) = current {
            if !seen.insert(k.clone()) {
                break;
            }
            if !active.contains(k) {
                missing.insert(k.clone());
            }
            current = links.get(k);
        }
    }
    missing
}
fn group(
    rows: &[&Value],
    links: &Edges,
    inactive: HashMap<Key, Value>,
    query: &str,
    children: bool,
) -> Vec<Value> {
    let mut identities: HashMap<_, _> = inactive.iter().map(|(k, v)| (k.clone(), v)).collect();
    for row in rows {
        identities.insert(key(row), *row);
    }
    let roots = roots(rows, links, &identities);
    let mut grouped: Vec<(Key, Vec<(Key, &Value)>)> = Vec::new();
    let mut positions = HashMap::new();
    for row in rows {
        let k = key(row);
        let root = roots[&k].clone();
        let i = *positions.entry(root.clone()).or_insert_with(|| {
            let i = grouped.len();
            grouped.push((root, Vec::new()));
            i
        });
        grouped[i].1.push((k, *row));
    }
    let words: Vec<_> = casefold::fold(query)
        .split_whitespace()
        .map(str::to_owned)
        .collect();
    let mut result = Vec::new();
    for (root, entries) in grouped {
        let Some(driver) = identities.get(&root) else {
            continue;
        };
        if !words.is_empty()
            && !matches_session_words(driver, &words)
            && !entries
                .iter()
                .any(|(_, r)| matches_session_words(r, &words))
        {
            continue;
        }
        let members: Vec<_> = entries.iter().map(|(_, r)| *r).collect();
        let drivers: Vec<_> = entries
            .iter()
            .filter(|(k, _)| *k == root)
            .map(|(_, r)| *r)
            .collect();
        let mut subs: BTreeMap<&str, Vec<&Value>> = BTreeMap::new();
        for (k, r) in &entries {
            if *k != root {
                subs.entry(k.0.as_str()).or_default().push(*r);
            }
        }
        let mut breakdown = Vec::new();
        if !subs.is_empty() {
            if !drivers.is_empty() {
                let mut d = metrics(&drivers);
                d.insert("title".into(), json!("Driver"));
                d.insert(
                    "tool".into(),
                    driver.get("tool").cloned().unwrap_or(Value::Null),
                );
                d.insert(
                    "model".into(),
                    driver.get("model").cloned().unwrap_or(Value::Null),
                );
                breakdown.push(Value::Object(d));
            }
            for (tool, label) in [
                ("claude-code", "Claude subagents"),
                ("codex", "Codex subagents"),
                ("antigravity", "agy subagents"),
            ] {
                if let Some(members) = subs.get(tool) {
                    let mut d = metrics(members);
                    d.insert("title".into(), json!(label));
                    d.insert("tool".into(), json!(tool));
                    breakdown.push(Value::Object(d));
                }
            }
        }
        let mut r = display(driver);
        r.extend(metrics(&members));
        r.insert("breakdown".into(), Value::Array(breakdown));
        if children {
            let mut child_groups: BTreeMap<Key, Vec<&Value>> = BTreeMap::new();
            for (k, v) in &entries {
                if *k != root {
                    child_groups.entry(k.clone()).or_default().push(*v);
                }
            }
            let mut child_rows: Vec<_> = child_groups
                .into_iter()
                .map(|(_, members)| {
                    let matched = !words.is_empty()
                        && members.iter().any(|m| matches_session_words(m, &words));
                    let mut child = display(members[0]);
                    child.extend(metrics(&members));
                    (Value::Object(child), matched)
                })
                .collect();
            child_rows.sort_by_cached_key(|(row, matched)| {
                std::cmp::Reverse((*matched, activity_time(row)))
            });
            r.insert(
                "children".into(),
                Value::Array(child_rows.into_iter().map(|r| r.0).collect()),
            );
        }
        result.push(Value::Object(r));
    }
    result.sort_by_cached_key(|r| std::cmp::Reverse(activity_time(r)));
    result
}
fn public(row: &Value) -> Value {
    let mut r = row.clone();
    if let Some(m) = r.as_object_mut() {
        for k in ["usage_events", "_usage_bounds", "_cost_split_usd"] {
            m.remove(k);
        }
    }
    r
}
fn grouped(rows: &[&Value], path: &Path, links: Edges, query: &str, children: bool) -> Vec<Value> {
    let missing = missing_ancestors(rows, &links);
    let ids = identity_rows(path, &missing);
    group(rows, &links, ids, query, children)
}
fn bool_param(p: &Params, key: &str) -> Result<bool, String> {
    match p.get(key).map(|v| v.to_ascii_lowercase()).as_deref() {
        None | Some("false" | "0" | "no" | "off") => Ok(false),
        Some("true" | "1" | "yes" | "on") => Ok(true),
        _ => Err(format!("Invalid {key}")),
    }
}
fn page_with(rows: &[&Value], db: &Path, params: &Params, links: Edges) -> Result<Value, String> {
    let (offset, limit) = page_bounds(params)?;
    let grouped = bool_param(params, "grouped")?;
    let include_children = bool_param(params, "include_children")?;
    let query = params.get("q").map(String::as_str).unwrap_or("");
    let (total, sessions) = if grouped {
        let mut selected = grouped_rows(rows, db, links, query, include_children);
        let total = selected.len();
        let start = offset.min(total);
        let end = start.saturating_add(limit).min(total);
        (total, selected.drain(start..end).collect::<Vec<_>>())
    } else {
        let words: Vec<_> = casefold::fold(query)
            .split_whitespace()
            .map(str::to_owned)
            .collect();
        let mut r: Vec<_> = rows
            .iter()
            .filter(|s| words.is_empty() || matches_session_words(s, &words))
            .copied()
            .collect();
        r.sort_by_cached_key(|row| {
            std::cmp::Reverse(activity(row).as_str().unwrap_or("").to_owned())
        });
        (
            r.len(),
            r.into_iter().skip(offset).take(limit).map(public).collect(),
        )
    };
    Ok(page_response(params, sessions, total, offset, limit))
}
fn page_bounds(params: &Params) -> Result<(usize, usize), String> {
    let offset = params
        .get("offset")
        .map_or(Ok(0usize), |s| s.parse::<usize>())
        .map_err(|_| "Invalid offset".to_owned())?;
    let limit = params
        .get("limit")
        .map_or(Ok(100usize), |s| s.parse::<usize>())
        .map_err(|_| "Invalid limit".to_owned())?;
    if !(1..=100).contains(&limit) {
        return Err("Session limit must be between 1 and 100".into());
    }
    Ok((offset, limit))
}
fn page_response(
    params: &Params,
    sessions: Vec<Value>,
    total: usize,
    offset: usize,
    limit: usize,
) -> Value {
    json!({"tool":params.get("tool").map(String::as_str).unwrap_or("all"),"time_range":params.get("time_range").map(String::as_str).unwrap_or("30d"),"timezone":params.get("timezone").map(String::as_str).unwrap_or("UTC"),"sessions":sessions,"total":total,"offset":offset,"limit":limit})
}

/// A bounded search index for the short interval between a summary and its
/// Sessions requests. Only materialize the rows that a flat page will show.
pub(crate) struct PackedRows {
    data: Vec<u8>,
    order: Vec<(std::ops::Range<usize>, String)>,
}
impl PackedRows {
    pub fn new<'a>(rows: impl Iterator<Item = &'a Value>) -> Option<Self> {
        let mut data = vec![b'['];
        let mut index = Vec::new();
        let mut text_bytes = 0;
        for row in rows {
            if index.len() == 20_000 {
                return None;
            }
            if data.len() > 1 {
                data.push(b',');
            }
            let start = data.len();
            serde_json::to_writer(&mut data, row).ok()?;
            // Every search word is whitespace-free, so a space keeps fields separate.
            let text = casefold::fold(&FIELDS.map(|key| row[key].as_str().unwrap_or("")).join(" "));
            text_bytes += text.len();
            if data.len() + text_bytes > 20 * 1024 * 1024 {
                return None;
            }
            let at = activity(row).as_str().unwrap_or("").to_owned();
            index.push((std::cmp::Reverse(at), (start..data.len(), text)));
        }
        data.push(b']');
        index.sort_by(|a, b| a.0.cmp(&b.0));
        Some(Self {
            data,
            order: index.into_iter().map(|(_, v)| v).collect(),
        })
    }
    pub fn page(&self, db: &Path, params: &Params) -> Result<Value, String> {
        if bool_param(params, "grouped")? {
            let rows: Vec<Value> = serde_json::from_slice(&self.data).map_err(|e| e.to_string())?;
            return page(&rows.iter().collect::<Vec<_>>(), db, params);
        }
        let (offset, limit) = page_bounds(params)?;
        let query = casefold::fold(params.get("q").map_or("", String::as_str));
        let words = query.split_whitespace().collect::<Vec<_>>();
        let mut sessions = Vec::with_capacity(limit);
        let mut total = 0;
        for (span, text) in &self.order {
            if words.iter().all(|w| text.contains(w)) {
                if total >= offset && sessions.len() < limit {
                    let row = serde_json::from_slice(&self.data[span.clone()])
                        .map_err(|e| e.to_string())?;
                    sessions.push(public(&row));
                }
                total += 1;
            }
        }
        Ok(page_response(params, sessions, total, offset, limit))
    }
}
fn grouped_rows(
    rows: &[&Value],
    path: &Path,
    links: Edges,
    query: &str,
    children: bool,
) -> Vec<Value> {
    grouped(rows, path, links, query, children)
}
pub fn page(rows: &[&Value], db: &Path, params: &Params) -> Result<Value, String> {
    let links = if bool_param(params, "grouped")? {
        parents()
    } else {
        HashMap::new()
    };
    page_with(rows, db, params, links)
}
pub fn analytics(rows: &[&Value], db: &Path, summary: &Value) -> Value {
    let mut group = grouped(rows, db, parents(), "", false);
    group.sort_by(|a, b| num(b, "cost_cached_usd").total_cmp(&num(a, "cost_cached_usd")));
    let raw: HashMap<_, _> = rows.iter().map(|r| (key(r), *r)).collect();
    let top:Vec<_>=group.iter().take(5).map(|s|{
        let pricing=if s.get("breakdown").and_then(Value::as_array).is_some_and(|b|!b.is_empty()){s}else{raw.get(&key(s)).copied().unwrap_or(s)};
        let source=s.get("token_source").and_then(Value::as_str).filter(|v|!v.is_empty()).unwrap_or(if s.get("estimated").and_then(Value::as_bool)==Some(true){"estimated"}else{"reported"});
        let ps=pricing.get("pricing_status").and_then(Value::as_str).filter(|s|!s.is_empty()).or_else(||pricing.get("cost_source").and_then(Value::as_str).filter(|s|!s.is_empty())).unwrap_or("unknown");
        let cs=pricing.get("cost_source").and_then(Value::as_str).filter(|s|!s.is_empty()).or_else(||pricing.get("pricing_status").and_then(Value::as_str).filter(|s|!s.is_empty())).unwrap_or("unknown");
        json!({"id":s.get("id").and_then(Value::as_str).unwrap_or(""),"title":s.get("title").and_then(Value::as_str).filter(|v|!v.is_empty()).unwrap_or("Untitled Session"),"tool":s.get("tool").and_then(Value::as_str).unwrap_or(""),"model":s.get("model").and_then(Value::as_str).filter(|v|!v.is_empty()).unwrap_or("unknown"),"total_tokens":num(s,"total_tokens") as i64,"call_count":num(s,"call_count") as i64,"cost_cached_usd":round_usd(num(s,"cost_cached_usd")),"estimated":s.get("estimated").and_then(Value::as_bool).unwrap_or(false),"token_source":source,"pricing_status":ps,"cost_source":cs,"cost_available":s.get("cost_available").and_then(Value::as_bool)!=Some(false),"cost_partial":s.get("cost_partial").and_then(Value::as_bool).unwrap_or(false),"breakdown":s.get("breakdown").cloned().unwrap_or(json!([])),"activity_at":activity(s).as_str().unwrap_or("")})
    }).collect();
    let n = group.len() as f64;
    let avg = if n == 0.0 {
        0.0
    } else {
        (num(summary, "total_tokens") / n * 100.0).round_ties_even() / 100.0
    };
    json!({"avg_tokens_per_session":avg,"avg_cost_per_session_usd":if n==0.0{0.0}else{round_usd(num(summary,"cost_cached_usd")/n)},"top_sessions":top})
}
#[cfg(test)]
#[path = "groups/tests.rs"]
mod tests;
