//! Claude Code transcript ingestion and hook entry point.
use crate::types::{Time, Tokens};
use crate::writer::{self, Call, Snapshot};
use regex::Regex;
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::{HashMap, HashSet},
    env, fs,
    io::{self, BufRead, Read},
    path::{Path, PathBuf},
    time::Duration,
};

const PROVIDER: &str = "claude-code";
fn text<'a>(v: &'a Value, k: &str) -> Option<&'a str> {
    v.get(k).and_then(Value::as_str).filter(|s| !s.is_empty())
}
fn integer(v: &Value) -> i64 {
    let n = v
        .as_i64()
        .or_else(|| v.as_u64().and_then(|x| i64::try_from(x).ok()))
        .or_else(|| v.as_f64().map(|x| x as i64))
        .or_else(|| v.as_str().and_then(|x| x.parse().ok()))
        .unwrap_or(0);
    n.max(0)
}
fn usage(record: &Value, message: &Value) -> Option<Tokens> {
    // Empty streaming updates do not supersede earlier counters. Some Claude
    // transcripts supply usage on the record instead of inside the message.
    let usage = [message.get("usage"), record.get("usage")]
        .into_iter()
        .flatten()
        .find(|value| value.as_object().is_some_and(|fields| !fields.is_empty()))?;
    let cache = integer(&usage["cache_read_input_tokens"]);
    let direct = integer(&usage["cache_creation_input_tokens"]);
    let mut w5 = integer(&usage["cache_creation"]["ephemeral_5m_input_tokens"]);
    let w1 = integer(&usage["cache_creation"]["ephemeral_1h_input_tokens"]);
    if direct > 0 && w5 == 0 && w1 == 0 {
        w5 = direct
    }
    Some(Tokens {
        uncached: integer(&usage["input_tokens"]),
        cached: cache,
        output: integer(&usage["output_tokens"]),
        reasoning: integer(if integer(&usage["reasoning_output_tokens"]) > 0 {
            &usage["reasoning_output_tokens"]
        } else {
            &usage["output_tokens_details"]["thinking_tokens"]
        }),
        writes: direct.max(w5 + w1),
        w5,
        w1,
        unclassified: 0,
    })
}
fn clean_title(s: &str) -> String {
    let tags = Regex::new(r"<[^>]+>").unwrap();
    tags.replace_all(s, " ")
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .chars()
        .take(120)
        .collect()
}
fn user_title(v: &Value) -> String {
    let c = v
        .get("message")
        .and_then(|m| m.get("content"))
        .or_else(|| v.get("content"))
        .unwrap_or(&Value::Null);
    let content = match c {
        Value::String(s) => s.clone(),
        Value::Array(a) => a
            .iter()
            .filter(|x| text(x, "type") == Some("text"))
            .filter_map(|x| text(x, "text"))
            .collect::<Vec<_>>()
            .join("\n"),
        _ => String::new(),
    };
    if content.contains("<local-command-stdout>") || content.contains("<local-command-caveat>") {
        String::new()
    } else {
        clean_title(&content)
    }
}
fn path_stem(path: &Path) -> String {
    path.file_stem()
        .and_then(|s| s.to_str())
        .unwrap_or("unknown")
        .to_owned()
}
fn short(s: &str) -> String {
    s.chars().take(8).collect()
}
struct Observation {
    parent: Option<String>,
    at: Option<Time>,
    tokens: Tokens,
    model: String,
    trustworthy: bool,
}
#[derive(Clone)]
struct Ancestor {
    parent: Option<String>,
    kind: String,
    at: Option<Time>,
}
fn string_value(v: Option<&Value>) -> Option<String> {
    v.and_then(|v| match v {
        Value::String(s) if !s.is_empty() => Some(s.clone()),
        Value::Number(n) => Some(n.to_string()),
        _ => None,
    })
}
fn seconds_between(a: Time, b: Time) -> Option<f64> {
    (b - a).num_microseconds().map(|x| x as f64 / 1e6)
}
fn ttft(record: &Value, message: &Value, started: Option<Time>, at: Option<Time>) -> Option<f64> {
    let block = message.get("content")?.as_array()?.first()?;
    let field = match text(block, "type")? {
        "thinking" => "thinkingDurationMs",
        "tool_use" => "toolInputStreamMs",
        _ => return None,
    };
    let duration = record.get(field)?.as_f64()?;
    let elapsed = seconds_between(started?, at?)?;
    if !duration.is_finite() || duration <= 0.0 || duration >= elapsed * 1000.0 {
        return None;
    }
    let seconds = elapsed - duration / 1000.0;
    (seconds > 0.0 && seconds <= 300.0).then_some(seconds)
}

/// Parse one transcript. Events contain only allowlisted usage metadata.
pub fn parse(path: &Path) -> Result<Option<Snapshot>, String> {
    parse_in_zone(path, crate::period::timezone())
}

fn parse_in_zone(path: &Path, zone: chrono_tz::Tz) -> Result<Option<Snapshot>, String> {
    let canonical = fs::canonicalize(path).map_err(|e| e.to_string())?;
    let file = fs::File::open(path).map_err(|e| e.to_string())?;
    let subagent = path.components().any(|x| x.as_os_str() == "subagents");
    let stem = path_stem(path);
    let mut observations: Vec<(String, Observation)> = Vec::new();
    let mut positions = HashMap::<String, usize>::new();
    let mut requests = HashMap::<String, Option<(Option<Time>, usize)>>::new();
    let mut referenced = HashSet::<String>::new();
    let mut owners = HashMap::<String, String>::new();
    let mut ambiguous = HashSet::<String>::new();
    let mut measured = HashMap::<String, Option<(String, f64)>>::new();
    let mut last_api_error = 0usize;
    let mut ancestors = HashMap::<String, Ancestor>::new();
    let mut id = None;
    let mut title = String::new();
    let mut cwd = None;
    let mut branch = None;
    let mut first = None;
    let mut last = None;
    for (index, line) in io::BufReader::new(file).split(b'\n').enumerate() {
        let raw = line.map_err(|e| e.to_string())?;
        let line = String::from_utf8_lossy(&raw);
        let Ok(record) = serde_json::from_str::<Value>(&line) else {
            continue;
        };
        if !record.is_object() {
            continue;
        }
        let line = index + 1;
        let kind = text(&record, "type").unwrap_or("");
        let at = crate::period::capture_timestamp(&record["timestamp"], zone);
        let message = &record["message"];
        if kind == "api-request" {
            if let Some(request) = text(&record, "id") {
                if requests.contains_key(request) {
                    requests.insert(request.to_owned(), None);
                } else {
                    requests.insert(request.to_owned(), Some((at, line)));
                }
            }
        } else if kind == "system" && text(&record, "subtype") == Some("api_error") {
            last_api_error = line;
        } else if kind == "assistant" {
            let request = text(&record, "requestRef");
            let candidate = request.and_then(|r| {
                if !referenced.contains(r) {
                    requests.get(r).copied().flatten()
                } else {
                    None
                }
            });
            if candidate.is_some() {
                referenced.insert(request.unwrap().to_owned());
            }
            let response = text(message, "id");
            if let (Some(r), Some(id)) = (request, response) {
                if owners.entry(r.to_owned()).or_insert_with(|| id.to_owned()) != id {
                    ambiguous.insert(r.to_owned());
                }
            }
            if let Some(response) = response {
                if record.get("isApiErrorMessage").and_then(Value::as_bool) == Some(true) {
                    measured.insert(response.to_owned(), None);
                } else if !measured.contains_key(response) {
                    let sample = match (candidate, request) {
                        (Some((start, n)), Some(r)) if n > last_api_error => {
                            ttft(&record, message, start, at).map(|s| (r.to_owned(), s))
                        }
                        _ => None,
                    };
                    measured.insert(response.to_owned(), sample);
                }
            }
        }
        if record.get("isSidechain").and_then(Value::as_bool) == Some(true) && !subagent {
            continue;
        }
        if id.is_none() {
            id = Some(if subagent {
                stem.clone()
            } else {
                text(&record, "sessionId")
                    .or_else(|| text(&record, "session_id"))
                    .unwrap_or(&stem)
                    .to_owned()
            });
        }
        if cwd.is_none() {
            cwd = text(&record, "cwd").map(str::to_owned)
        }
        if branch.is_none() {
            branch = text(&record, "gitBranch").map(str::to_owned)
        }
        if at.is_some() {
            if first.is_none() {
                first = at
            };
            last = at;
        }
        if let Some(uuid) = string_value(record.get("uuid")) {
            ancestors.insert(
                uuid,
                Ancestor {
                    parent: string_value(record.get("parentUuid")),
                    kind: kind.to_owned(),
                    at,
                },
            );
        }
        if kind == "ai-title"
            || record
                .get("aiTitle")
                .is_some_and(|x| !x.is_null() && x.as_str() != Some(""))
        {
            let t = clean_title(
                text(&record, "aiTitle")
                    .or_else(|| text(&record, "title"))
                    .unwrap_or(""),
            );
            if !t.is_empty() {
                title = t;
            }
        } else if kind == "user"
            && title.is_empty()
            && !record
                .get("isMeta")
                .and_then(Value::as_bool)
                .unwrap_or(false)
        {
            title = user_title(&record);
        }
        if !kind.is_empty() && kind != "assistant" && text(message, "role") != Some("assistant") {
            continue;
        }
        let Some(tokens) = usage(&record, message) else {
            continue;
        };
        let key = string_value(message.get("id"))
            .or_else(|| string_value(record.get("uuid")))
            .unwrap_or_else(|| format!("{}:event-{line}", canonical.display()));
        let mut observation = Observation {
            parent: string_value(record.get("parentUuid")),
            at,
            tokens,
            model: text(message, "model")
                .or_else(|| text(&record, "model"))
                .unwrap_or("")
                .trim()
                .to_owned(),
            trustworthy: !message["stop_reason"].is_null()
                && message["stop_reason"].as_str() != Some(""),
        };
        if let Some(&pos) = positions.get(&key) {
            // Cumulative counters use the last observation and first ancestor.
            let previous = &mut observations[pos].1;
            observation.parent = previous.parent.take();
            *previous = observation;
        } else {
            positions.insert(key.clone(), observations.len());
            observations.push((key, observation));
        }
    }
    let mut events = Vec::new();
    let mut model_counts = HashMap::<String, (usize, usize)>::new();
    for (key, observation) in observations {
        let Observation {
            tokens,
            at,
            model,
            mut parent,
            trustworthy,
        } = observation;
        if tokens.total() == 0 && tokens.reasoning == 0 {
            continue;
        }
        if !model.is_empty() {
            let next = model_counts.len();
            model_counts
                .entry(model.clone())
                .and_modify(|x| x.0 += 1)
                .or_insert((1, next));
        }
        let mut visited = HashSet::new();
        let mut start = None;
        while let Some(p) = parent {
            if !visited.insert(p.clone()) {
                break;
            }
            let Some(a) = ancestors.get(&p) else { break };
            if a.kind == "user" {
                start = a.at;
                break;
            }
            parent = a.parent.clone();
        }
        let duration = start.zip(at).and_then(|(s, e)| seconds_between(s, e));
        let mut metadata = json!({"cache_write_tokens":tokens.writes,"cache_write_5m_tokens":tokens.w5,"cache_write_1h_tokens":tokens.w1,"tps_duration_seconds":duration,"tps_output_tokens":tokens.output,"tps_trustworthy":trustworthy});
        if let Some(Some((r, s))) = measured.get(&key) {
            if requests.get(r).is_some_and(Option::is_some) && !ambiguous.contains(r) {
                metadata["ttft_seconds"] = json!(s);
                metadata["ttft_kind"] = json!("derived");
            }
        }
        events.push(Call {
            id: key,
            at,
            model,
            tokens,
            metadata,
            ..Default::default()
        });
    }
    if events.is_empty() {
        return Ok(None);
    }
    let mut model_list: Vec<_> = model_counts.into_iter().collect();
    model_list.sort_by_key(|(_, v)| (std::cmp::Reverse(v.0), v.1));
    let model = model_list.first().map(|x| x.0.clone()).unwrap_or_default();
    let id = id.unwrap_or_else(|| stem.clone());
    if title.is_empty() {
        title = if subagent {
            format!("Claude Code Subagent {}", short(&stem))
        } else {
            format!("Claude Code Session {}", short(&id))
        };
    }
    let mut metadata = Map::new();
    if let Some(c) = cwd {
        metadata.insert("cwd".into(), json!(c));
    }
    if let Some(b) = branch {
        metadata.insert("git_branch".into(), json!(b));
    }
    let mut tokens = Tokens::default();
    for e in &events {
        tokens += e.tokens;
    }
    Ok(Some(Snapshot {
        id,
        title,
        model,
        created_at: first,
        start_time: first,
        end_time: last,
        activity_at: last,
        calls: events.len() as i64,
        tokens,
        events,
        metadata: Value::Object(metadata),
        ..Default::default()
    }))
}

fn expand(path: &str) -> PathBuf {
    if path == "~" {
        return env::var_os("HOME")
            .map(PathBuf::from)
            .unwrap_or_else(|| PathBuf::from(path));
    }
    if let Some(s) = path.strip_prefix("~/") {
        return env::var_os("HOME")
            .map(PathBuf::from)
            .unwrap_or_else(|| PathBuf::from("~"))
            .join(s);
    }
    PathBuf::from(path)
}
fn revision(path: &Path) -> Result<Value, String> {
    let p = fs::canonicalize(path).map_err(|e| e.to_string())?;
    let m = fs::metadata(&p).map_err(|e| e.to_string())?;
    let source = format!("{:x}", Sha256::digest(p.as_os_str().as_encoded_bytes()));
    #[cfg(unix)]
    let (mt, ct) = {
        use std::os::unix::fs::MetadataExt;
        (
            ((m.mtime() as i128) * 1_000_000_000 + i128::from(m.mtime_nsec())) as i64,
            ((m.ctime() as i128) * 1_000_000_000 + i128::from(m.ctime_nsec())) as i64,
        )
    };
    #[cfg(not(unix))]
    let (mt, ct) = {
        let modified = m
            .modified()
            .ok()
            .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
            .map(|d| d.as_nanos() as i64)
            .ok_or("missing file time")?;
        (modified, modified)
    };
    Ok(
        json!({"capture_source_hash":source,"capture_mtime_ns":mt,"capture_ctime_ns":ct,"capture_size":m.len()}),
    )
}
fn with_revision(mut s: Snapshot, meta: Value) -> Snapshot {
    let key = meta["capture_source_hash"].as_str().unwrap().to_owned();
    let mut details = meta.as_object().cloned().unwrap();
    details.remove("capture_source_hash");
    if !s.metadata.is_object() {
        s.metadata = json!({});
    }
    for (k, v) in meta.as_object().unwrap() {
        s.metadata[k] = v.clone();
    }
    s.metadata["capture_sources"] = json!({key.clone(): details});
    for event in &mut s.events {
        event.metadata["capture_source_hash"] = json!(key);
    }
    s
}
fn stable(path: &Path) -> Result<Option<Snapshot>, String> {
    let mut latest = None;
    for attempt in 0..3 {
        let before = revision(path)?;
        let Some(s) = parse(path)? else {
            return Ok(None);
        };
        if revision(path)? == before {
            return Ok(Some(with_revision(s, before)));
        }
        latest = Some(with_revision(s, before));
        if attempt < 2 {
            std::thread::sleep(Duration::from_millis(30));
        }
    }
    Ok(latest)
}
fn transcript(value: Option<&Value>) -> Option<PathBuf> {
    let path = expand(value?.as_str()?.trim());
    (path.extension().is_some_and(|x| x == "jsonl") && path.is_file()).then_some(path)
}
fn files_in(dir: &Path, recursive: bool) -> Result<Vec<PathBuf>, String> {
    let mut results = Vec::new();
    if !dir.exists() {
        return Ok(results);
    }
    for entry in fs::read_dir(dir).map_err(|e| e.to_string())? {
        let entry = entry.map_err(|e| e.to_string())?;
        let p = entry.path();
        if entry.file_type().map_err(|e| e.to_string())?.is_dir() && recursive {
            results.extend(files_in(&p, true)?)
        } else if p.is_file() && p.extension().is_some_and(|x| x == "jsonl") {
            results.push(p)
        }
    }
    results.sort();
    Ok(results)
}
fn capture_targets(payload: &Value) -> Result<Vec<PathBuf>, String> {
    let event = text(payload, "hook_event_name")
        .or_else(|| text(payload, "event"))
        .unwrap_or("")
        .trim()
        .to_lowercase();
    if !event.is_empty() && !["stop", "subagentstop", "sessionend"].contains(&event.as_str()) {
        return Ok(vec![]);
    }
    if event == "subagentstop" {
        return Ok(transcript(payload.get("agent_transcript_path"))
            .into_iter()
            .collect());
    }
    let Some(path) = transcript(payload.get("transcript_path")) else {
        return Ok(vec![]);
    };
    let mut paths = vec![path.clone()];
    if event == "sessionend" {
        let mut subdir = path.clone();
        subdir.set_extension("");
        paths.extend(files_in(&subdir.join("subagents"), false)?);
    }
    Ok(paths)
}
fn refresh_costs(sessions: &mut [Snapshot], catalog: &crate::pricing::Catalog) {
    for s in sessions {
        let mut cost = crate::types::Cost::default();
        let mut valid = true;
        for e in &mut s.events {
            let model = if e.model.is_empty() {
                &s.model
            } else {
                &e.model
            };
            let provider = if model.to_lowercase().starts_with("deepseek") {
                "deepseek"
            } else {
                "claude"
            };
            let priced = catalog.price(provider, model, None, None, e.at, e.tokens);
            if priced.status == "known" {
                e.cost = Some(priced.cost);
                cost.usd += priced.cost.usd;
                cost.baseline += priced.cost.baseline;
                cost.savings += priced.cost.savings;
                for i in 0..4 {
                    cost.split[i] += priced.cost.split[i]
                }
            } else {
                valid = false;
                e.cost = None;
            }
        }
        s.cost = valid.then_some(cost);
    }
}
fn merge_by_id(sessions: Vec<Snapshot>) -> Vec<Snapshot> {
    let mut merged: Vec<Snapshot> = Vec::new();
    let mut positions = HashMap::<String, usize>::new();
    for session in sessions {
        if let Some(&i) = positions.get(&session.id) {
            let target = &mut merged[i];
            let mut sources = target.metadata["capture_sources"]
                .as_object()
                .cloned()
                .unwrap_or_default();
            if let Some(s) = session.metadata["capture_sources"].as_object() {
                sources.extend(s.clone())
            }
            target.metadata["capture_sources"] = Value::Object(sources);
            target.metadata["capture_quality"] = json!("merged-fragments");
            for field in [
                "capture_source_hash",
                "capture_mtime_ns",
                "capture_ctime_ns",
                "capture_size",
            ] {
                target.metadata.as_object_mut().unwrap().remove(field);
            }
            target.events.extend(session.events);
            target.events.sort_by_key(|e| (e.at.is_none(), e.at));
            target.tokens = Tokens::default();
            for event in &target.events {
                target.tokens += event.tokens;
            }
            target.calls = target.events.len() as i64;
        } else {
            positions.insert(session.id.clone(), merged.len());
            merged.push(session)
        }
    }
    merged
}
pub fn process_hook(payload: &Value, db: &Path) -> Result<Option<i64>, String> {
    process_hook_with_catalog(payload, db, &crate::pricing::Catalog::load())
}
fn process_hook_with_catalog(
    payload: &Value,
    db: &Path,
    catalog: &crate::pricing::Catalog,
) -> Result<Option<i64>, String> {
    if !payload.is_object() {
        return Ok(None);
    }
    let mut sessions = Vec::new();
    for path in capture_targets(payload)? {
        match stable(&path) {
            Ok(Some(s)) => sessions.push(s),
            Ok(None) => {}
            Err(e) => eprintln!("Claude usage transcript skipped: {e}"),
        }
    }
    if sessions.is_empty() {
        return Ok(None);
    }
    refresh_costs(&mut sessions, catalog);
    let written = writer::write(db, PROVIDER, &sessions, None)?;
    Ok((!written.is_empty()).then(|| written.iter().map(|s| s.tokens.total()).sum()))
}
fn claude_dir(explicit: Option<&str>) -> PathBuf {
    explicit
        .map(expand)
        .or_else(|| {
            env::var("CLAUDE_CONFIG_DIR")
                .ok()
                .filter(|s| !s.is_empty())
                .map(|s| expand(&s))
        })
        .or_else(|| {
            env::var("CLAUDE_DIR")
                .ok()
                .filter(|s| !s.is_empty())
                .map(|s| expand(&s))
        })
        .unwrap_or_else(|| expand("~/.claude"))
}
pub fn backfill(db: &Path, base: &Path, enable: bool) -> Result<(usize, usize), String> {
    backfill_with_catalog(db, base, enable, &crate::pricing::Catalog::load())
}
fn backfill_with_catalog(
    db: &Path,
    base: &Path,
    enable: bool,
    catalog: &crate::pricing::Catalog,
) -> Result<(usize, usize), String> {
    if !base.is_dir() {
        return Err("Claude history directory is unavailable".into());
    }
    let mut paths = files_in(&base.join("projects"), true)?;
    paths.extend(
        files_in(base, false)?
            .into_iter()
            .filter(|x| x.file_name().is_none_or(|n| n != "history.jsonl")),
    );
    paths.extend(files_in(&base.join("sessions"), true)?);
    paths.sort();
    paths.dedup();
    let revisions: Vec<_> = paths.iter().map(|p| revision(p).ok()).collect();
    let mut sessions = Vec::new();
    for (p, rev) in paths.iter().zip(revisions) {
        match parse(p) {
            Ok(Some(s)) => sessions.push(if let Some(rev) = rev {
                with_revision(s, rev)
            } else {
                s
            }),
            Ok(None) => {}
            Err(e) => eprintln!("Claude usage transcript skipped: {e}"),
        }
    }
    let mut sessions = merge_by_id(sessions);
    if !sessions.is_empty() {
        refresh_costs(&mut sessions, catalog);
    }
    let written = writer::write(db, PROVIDER, &sessions, None)?;
    if enable {
        writer::mark_capture(db, PROVIDER)?;
    }
    Ok((written.len(), written.iter().map(|s| s.events.len()).sum()))
}
/// Hook CLI. Host telemetry is best effort. Backfill and status errors are returned.
pub fn run(args: &[String]) -> Result<(), String> {
    let mut db = None;
    let mut directory = None;
    let mut mode = "hook";
    let mut enable = true;
    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--db" | "--claude-dir" => {
                let flag = args[i].clone();
                i += 1;
                let v = args
                    .get(i)
                    .ok_or_else(|| format!("{flag} requires a path"))?;
                if flag == "--db" {
                    db = Some(expand(v))
                } else {
                    directory = Some(v.clone())
                }
            }
            "--status" | "--backfill" => {
                if mode != "hook" {
                    return Err("choose one mode".into());
                };
                mode = if args[i] == "--status" {
                    "status"
                } else {
                    "backfill"
                };
            }
            "--no-enable-capture" => enable = false,
            other => return Err(format!("unknown argument {other}")),
        }
        i += 1;
    }
    let db = db.unwrap_or_else(crate::store::db_path);
    match mode {
        "status" => println!("{}", writer::status(&db)?),
        "backfill" => {
            let (s, e) = backfill(&db, &claude_dir(directory.as_deref()), enable)?;
            eprintln!("Backfilled {s} Claude Code sessions ({e} events).");
        }
        _ => {
            let mut input = String::new();
            let result = io::stdin()
                .read_to_string(&mut input)
                .map_err(|e| e.to_string())
                .and_then(|_| serde_json::from_str::<Value>(&input).map_err(|e| e.to_string()))
                .and_then(|v| process_hook(&v, &db));
            match result {
                Ok(Some(n)) => eprintln!("Claude usage captured ({n} tokens)."),
                Ok(None) => eprintln!("Claude usage capture skipped (nothing to persist)."),
                Err(e) => eprintln!("Claude usage capture skipped ({e})."),
            }
        }
    }
    Ok(())
}

#[cfg(test)]
#[path = "claude/tests.rs"]
mod tests;
