//! Codex completion hooks. Strict, stable reads prevent partial files from replacing a good capture.
use crate::{
    pricing::Catalog,
    types::{Cost, Time, Tokens},
    writer::{self, Call, Snapshot},
};
use chrono::DateTime;
use rusqlite::{Connection, OpenFlags};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, HashMap, HashSet},
    env, fs,
    io::{BufRead, BufReader},
    path::{Path, PathBuf},
    time::{Duration, Instant},
};
mod rollout;
#[cfg(test)]
mod tests;

type Deadline = Option<Instant>;
fn check(deadline: Deadline) -> Result<(), String> {
    if deadline.is_some_and(|d| d <= Instant::now()) {
        Err("deadline expired".into())
    } else {
        Ok(())
    }
}

fn timestamp(value: &Value) -> Option<Time> {
    if let Some(n) = value.as_f64() {
        let scale = if n > 1e11 { 1e3 } else { 1e6 };
        return DateTime::from_timestamp_micros((n * scale).round() as i64)
            .map(|t| t.with_timezone(&chrono_tz::UTC));
    }
    let text = value.as_str()?.trim();
    DateTime::parse_from_rfc3339(text)
        .ok()
        .map(|t| t.with_timezone(&chrono_tz::UTC))
        .or_else(|| {
            text.parse::<chrono::NaiveDateTime>()
                .ok()
                .map(|t| t.and_utc().with_timezone(&chrono_tz::UTC))
        })
}

fn expand(path: &str) -> PathBuf {
    match path.strip_prefix("~/") {
        Some(rel) => PathBuf::from(env::var_os("HOME").unwrap_or_default()).join(rel),
        None => PathBuf::from(path),
    }
}

fn revision(path: &Path) -> Result<Value, String> {
    let resolved = fs::canonicalize(path).map_err(|_| "missing rollout")?;
    let st = fs::metadata(&resolved).map_err(|_| "missing rollout")?;
    if !st.is_file() {
        return Err("unavailable rollout".into());
    }
    #[cfg(unix)]
    let (mtime, ctime) = {
        use std::os::unix::fs::MetadataExt;
        (
            st.mtime() * 1_000_000_000 + st.mtime_nsec(),
            st.ctime() * 1_000_000_000 + st.ctime_nsec(),
        )
    };
    #[cfg(not(unix))]
    let (mtime, ctime) = {
        let m = st
            .modified()
            .ok()
            .and_then(|t| t.duration_since(std::time::UNIX_EPOCH).ok())
            .map(|d| d.as_nanos() as i64)
            .ok_or("missing file time")?;
        (m, m)
    };
    Ok(
        json!({"capture_mtime_ns":mtime,"capture_ctime_ns":ctime,"capture_size":st.len(),"capture_source_hash":format!("{:x}",Sha256::digest(resolved.as_os_str().as_encoded_bytes()))}),
    )
}
#[derive(Default)]
struct Thread {
    id: String,
    title: String,
    model: String,
    effort: Option<String>,
    tokens: i64,
    created: Option<Time>,
    rollout: Option<PathBuf>,
}

fn threads(root: &Path, id: Option<&str>, deadline: Deadline) -> Result<Vec<Thread>, String> {
    let path = root.join("state_5.sqlite");
    if !path.is_file() {
        return Ok(Vec::new());
    }
    let conn = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY)
        .map_err(|_| "cannot open thread metadata")?;
    conn.busy_timeout(
        deadline
            .map(|d| d.saturating_duration_since(Instant::now()))
            .unwrap_or(Duration::from_secs(2))
            .min(Duration::from_secs(2)),
    )
    .map_err(|_| "metadata timeout")?;
    let base =
        "SELECT id,title,model,reasoning_effort,tokens_used,created_at,rollout_path FROM threads";
    let query = if id.is_some() {
        format!("{base} WHERE id=? LIMIT 1")
    } else {
        base.to_string()
    };
    let mut stmt = conn
        .prepare(&query)
        .map_err(|_| "invalid thread metadata")?;
    let mut rows = stmt
        .query(rusqlite::params_from_iter(id))
        .map_err(|_| "thread lookup failed")?;
    let mut out = Vec::new();
    while let Some(row) = rows.next().map_err(|_| "thread lookup failed")? {
        let created = row
            .get::<_, i64>(5)
            .ok()
            .and_then(|t| timestamp(&json!(t)))
            .or_else(|| timestamp(&json!(row.get::<_, String>(5).ok())));
        out.push(Thread {
            id: row.get(0).map_err(|_| "invalid thread id")?,
            title: row.get(1).unwrap_or_default(),
            model: row.get(2).unwrap_or_default(),
            effort: row.get(3).ok(),
            tokens: row.get(4).unwrap_or_default(),
            created,
            rollout: row.get::<_, String>(6).ok().map(|s| expand(&s)),
        });
    }
    Ok(out)
}

fn finish(
    mut s: Snapshot,
    id: &str,
    thread: &Thread,
    catalog: &Catalog,
    model: Option<&str>,
) -> Snapshot {
    s.id = id.to_owned();
    s.title = thread
        .title
        .lines()
        .map(str::trim)
        .find(|t| !t.is_empty())
        .map(str::to_owned)
        .unwrap_or_else(|| format!("Codex Session {}", id.chars().take(8).collect::<String>()));
    s.reasoning_effort = thread.effort.clone();
    s.created_at = thread.created.or(s.start_time);
    let fallback = model.filter(|m| !m.is_empty()).unwrap_or(&thread.model);
    if s.model.is_empty() {
        s.model = fallback.to_owned()
    }
    if s.model.is_empty() {
        s.model = "unknown".into()
    }
    let mut total = Cost::default();
    for e in &mut s.events {
        if e.model.is_empty() {
            e.model = if fallback.is_empty() {
                "unknown".into()
            } else {
                fallback.into()
            }
        }
        let price = catalog.price(
            "codex",
            &e.model,
            e.metadata["service_tier"].as_str(),
            e.metadata["request_input_tokens"].as_i64(),
            e.at.or(s.created_at),
            e.tokens,
        );
        if price.status == "known" {
            // Codex persists an estimate on the session. Calls remain unpriced
            // in SQLite so the dashboard can apply its active catalog.
            total.usd += price.cost.usd;
            total.baseline += price.cost.baseline;
            total.savings += price.cost.savings;
            for i in 0..4 {
                total.split[i] += price.cost.split[i];
            }
        }
    }
    s.cost = Some(total);
    s.metadata["token_source"] = json!("reported");
    s
}

fn capture(
    path: &Path,
    id: &str,
    thread: &Thread,
    model: Option<&str>,
    catalog: &Catalog,
    deadline: Deadline,
) -> Result<Option<Snapshot>, String> {
    for _ in 0..3 {
        check(deadline)?;
        let before = revision(path)?;
        let parsed = rollout::parse(path, deadline);
        if before != revision(path)? {
            continue;
        }
        let mut s = parsed?;
        if s.tokens.total() == 0 {
            return Ok(None);
        }
        s.metadata = before;
        for e in &mut s.events {
            e.metadata["capture_source_hash"] = s.metadata["capture_source_hash"].clone();
        }
        return Ok(Some(finish(s, id, thread, catalog, model)));
    }
    Err("unstable rollout".into())
}

fn from_payload(
    payload: &Value,
    root: &Path,
    deadline: Deadline,
) -> Result<Option<Snapshot>, String> {
    let kind = payload["hook_event_name"]
        .as_str()
        .filter(|k| !k.is_empty())
        .or_else(|| payload["event"].as_str())
        .unwrap_or("")
        .trim()
        .to_ascii_lowercase();
    let (id, path, model) = match kind.as_str() {
        "subagentstop" => ("agent_id", "agent_transcript_path", None),
        "" | "stop" | "interrupt" | "sessionend" => (
            "session_id",
            "transcript_path",
            payload["model"].as_str().map(str::trim),
        ),
        _ => return Ok(None),
    };
    let Some(id) = payload[id].as_str().filter(|s| !s.trim().is_empty()) else {
        return Ok(None);
    };
    let Some(path) = payload[path].as_str().filter(|s| !s.trim().is_empty()) else {
        return Ok(None);
    };
    let thread = threads(root, Some(id), deadline)
        .unwrap_or_default()
        .pop()
        .unwrap_or_default();
    capture(
        &expand(path),
        id,
        &thread,
        model,
        &Catalog::load(),
        deadline,
    )
}

fn gather(
    root: &Path,
    pattern: &regex::Regex,
    paths: &mut BTreeMap<String, (Thread, Vec<PathBuf>)>,
) -> Result<(), String> {
    for entry in fs::read_dir(root).map_err(|_| "cannot enumerate Codex rollouts")? {
        let file = entry.map_err(|_| "cannot list Codex rollout")?;
        let path = file.path();
        if file
            .file_type()
            .map_err(|_| "cannot inspect Codex rollout")?
            .is_dir()
        {
            gather(&path, pattern, paths)?;
            continue;
        }
        let Some(name) = path.file_name().and_then(|s| s.to_str()) else {
            continue;
        };
        if !name.contains("rollout-") || !name.ends_with(".jsonl") {
            continue;
        }
        let canonical = fs::canonicalize(&path).map_err(|_| "unavailable rollout")?;
        let id = pattern
            .find(name)
            .map_or_else(|| name.trim_end_matches(".jsonl"), |m| m.as_str());
        paths
            .entry(id.to_ascii_lowercase())
            .or_insert_with(|| {
                (
                    Thread {
                        id: id.into(),
                        ..Default::default()
                    },
                    Vec::new(),
                )
            })
            .1
            .push(canonical);
    }
    Ok(())
}
/// Multiple files may expose the same response. Retain the full list of
/// source revisions so a later edit can replace one fragment independently.
fn merge(mut parts: Vec<Snapshot>) -> Result<Snapshot, String> {
    let mut sources = json!({});
    let mut known = HashMap::new();
    let mut ranges = Vec::new();
    // Reject partial overlaps: a cumulative count may refer to a different fragment.
    for part in &parts {
        let meta = &part.metadata;
        let source = meta["capture_source_hash"]
            .as_str()
            .ok_or("missing rollout revision")?;
        sources[source] = json!({"capture_mtime_ns":meta["capture_mtime_ns"],"capture_ctime_ns":meta["capture_ctime_ns"],"capture_size":meta["capture_size"]});
        let mut signatures = HashSet::new();
        for e in &part.events {
            let t = e.tokens;
            let sig = (
                e.id.as_str(),
                e.at,
                e.model.as_str(),
                t.uncached,
                t.cached,
                t.output,
                t.reasoning,
                t.writes,
                t.unclassified,
            );
            if !e.id.is_empty()
                && known
                    .insert(e.id.as_str(), sig)
                    .is_some_and(|prev| prev != sig)
            {
                return Err("conflicting response identities".into());
            }
            signatures.insert(sig);
        }
        let times = part.events.iter().filter_map(|e| e.at);
        if let (Some(start), Some(end)) = (times.clone().min(), times.max()) {
            if ranges
                .iter()
                .any(|(a, b, events)| start <= *b && *a <= end && events != &signatures)
            {
                return Err("overlapping Codex rollouts".into());
            }
            ranges.push((start, end, signatures));
        }
    }
    let mut s = parts.remove(0);
    s.metadata["capture_sources"] = sources;
    if !parts.is_empty() {
        s.metadata["capture_quality"] = json!("merged-fragments");
        let mut seen = HashMap::new();
        let mut events: Vec<Call> = Vec::new();
        let mut fragments = 0;
        for part in std::iter::once(&mut s).chain(parts.iter_mut()) {
            let original_count = events.len();
            for e in part.events.drain(..) {
                let t = e.tokens;
                let sig = (
                    e.id.clone(),
                    e.at,
                    e.model.clone(),
                    t.uncached,
                    t.cached,
                    t.output,
                    t.reasoning,
                    t.writes,
                    t.unclassified,
                );
                if let Some(&i) = seen.get(&sig) {
                    let old: &mut Call = &mut events[i];
                    let hash = e.metadata["capture_source_hash"].clone();
                    if old.metadata["capture_source_hashes"].is_null() {
                        old.metadata["capture_source_hashes"] =
                            json!([old.metadata["capture_source_hash"]]);
                    }
                    old.metadata["capture_source_hashes"]
                        .as_array_mut()
                        .unwrap()
                        .push(hash);
                } else {
                    seen.insert(sig, events.len());
                    events.push(e);
                }
            }
            if original_count != events.len() {
                fragments += 1;
            }
        }
        for p in &parts {
            s.created_at = s.created_at.into_iter().chain(p.created_at).min();
            s.start_time = s.start_time.into_iter().chain(p.start_time).min();
            s.end_time = s.end_time.max(p.end_time);
            s.activity_at = s.activity_at.max(p.activity_at);
        }

        s.events = events;
        // Like the original writer, only carry a single-source estimate through
        // an exact replay. The dashboard reprices combined sessions on read.
        s.calls = s.events.len() as i64;
        s.tokens = Tokens::default();
        if fragments > 1 {
            s.metadata["merged_session_count"] = json!(fragments);
            s.cost = None;
        }
    }
    let models: HashSet<_> = std::iter::once(&s.model)
        .chain(s.events.iter().map(|e| &e.model))
        .filter(|model| !matches!(model.as_str(), "unknown" | "mixed" | ""))
        .collect();
    if models.len() > 1 {
        s.model = "mixed".into()
    } else if let Some(model) = models.into_iter().next() {
        s.model = model.clone();
    }
    Ok(s)
}

fn backfill(root: &Path, db: &Path, refresh: bool) -> Result<(), String> {
    if !refresh && writer::status(db)?["providers"]["codex"]["capture_enabled"] == true {
        eprintln!("Codex capture is already enabled; existing usage snapshots were kept.");
        return Ok(());
    }
    let mut paths = BTreeMap::<String, (Thread, Vec<PathBuf>)>::new();
    for t in threads(root, None, None)? {
        if !t.id.is_empty() {
            paths.insert(t.id.to_ascii_lowercase(), (t, vec![]));
        }
    }
    let uuid = regex::Regex::new(r"(?i)[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}").unwrap();
    gather(root, &uuid, &mut paths)?;
    let catalog = Catalog::load();
    let mut snapshots = Vec::new();
    for (_, (thread, mut files)) in paths {
        files.sort();
        files.dedup();
        if let Some(primary) = thread
            .rollout
            .as_ref()
            .and_then(|p| p.canonicalize().ok())
            .filter(|p| p.is_file())
        {
            files.retain(|p| p != &primary);
            files.insert(0, primary);
        }
        let mut fragments = Vec::new();
        for file in files {
            if let Some(s) = capture(&file, &thread.id, &thread, None, &catalog, None)? {
                fragments.push(s);
            }
        }
        if !fragments.is_empty() {
            let mut s = merge(fragments)?;
            if !thread.title.is_empty() {
                s.title = thread.title;
            }
            s.created_at = thread.created.or(s.created_at);
            snapshots.push(s);
        } else if thread.tokens > 0 {
            let uncached = (thread.tokens as f64 * 0.8) as i64;
            let tokens = Tokens {
                uncached,
                output: thread.tokens - uncached,
                ..Default::default()
            };
            let event = Call {
                at: thread.created,
                tokens,
                metadata: json!({}),
                ..Default::default()
            };
            let coarse = Snapshot {
                calls: 1,
                tokens,
                events: vec![event],
                metadata: json!({"capture_quality":"state-summary"}),
                ..Default::default()
            };
            snapshots.push(finish(coarse, &thread.id, &thread, &catalog, None));
        }
    }
    snapshots.sort_by_key(|s| std::cmp::Reverse(s.created_at.or(s.start_time)));
    writer::write(db, "codex", &snapshots, None)?;
    writer::mark_capture(db, "codex")?;
    eprintln!(
        "{} {} Codex usage sessions.",
        if refresh { "Refreshed" } else { "Backfilled" },
        snapshots.len()
    );
    Ok(())
}

fn stdin_snapshot(root: PathBuf, deadline: Deadline) -> Result<Option<Snapshot>, String> {
    let parse = move || {
        let input: Value =
            serde_json::from_reader(std::io::stdin().lock()).map_err(|_| "invalid hook payload")?;
        from_payload(&input, &root, deadline)
    };
    // Bound even a stalled pipe or filesystem. This worker is read-only. Only the
    // caller can commit, and the store receives the same absolute deadline.
    if let Some(limit) = deadline {
        let (tx, rx) = std::sync::mpsc::sync_channel(1);
        std::thread::Builder::new()
            .spawn(move || {
                let _ = tx.send(parse());
            })
            .map_err(|_| "cannot start capture")?;
        rx.recv_timeout(limit.saturating_duration_since(Instant::now()))
            .map_err(|_| "deadline expired".to_owned())?
    } else {
        parse()
    }
}
pub fn run(args: &[String]) -> Result<(), String> {
    let mut db = crate::store::db_path();
    let mut root = env::var_os("CODEX_HOME")
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| expand("~/.codex"));
    let mut deadline = None;
    let mut mode = "";
    let mut args = args.iter();
    while let Some(flag) = args.next() {
        let mut value = || args.next().ok_or("missing codex-hook argument");
        match flag.as_str() {
            "--db" => db = expand(value()?),
            "--codex-dir" => root = expand(value()?),
            "--status" | "--backfill" | "--refresh-history" if mode.is_empty() => mode = flag,
            "--deadline-seconds" => {
                let invalid = "deadline must be a positive finite number";
                let secs = value()?.parse::<f64>().map_err(|_| invalid)?;
                if secs <= 0. {
                    return Err(invalid.into());
                }
                deadline = Some(
                    Instant::now()
                        .checked_add(Duration::try_from_secs_f64(secs).map_err(|_| invalid)?)
                        .ok_or(invalid)?,
                );
            }
            "--help" | "-h" => {
                println!(
                    "codex-hook [--backfill | --refresh-history | --status] [--db PATH] [--codex-dir PATH] [--deadline-seconds N]"
                );
                return Ok(());
            }
            _ => return Err("invalid codex-hook options".into()),
        }
    }
    if mode == "--status" {
        println!("{}", writer::status(&db)?);
        return Ok(());
    }
    if !mode.is_empty() {
        return backfill(&root, &db, mode == "--refresh-history");
    }
    let capture = stdin_snapshot(root, deadline).and_then(|snapshot| {
        let Some(s) = snapshot else { return Ok(None) };
        check(deadline)?;
        let total = s.tokens.total();
        let accepted = writer::write(&db, "codex", &[s], deadline)?;
        Ok((!accepted.is_empty()).then_some(total))
    });
    match capture {
        Ok(Some(total)) => eprintln!("Codex usage captured ({total} tokens)."),
        Err(_) if check(deadline).is_err() => {
            eprintln!("Codex usage capture skipped (deadline expired).")
        }
        _ => {
            eprintln!("Codex usage capture skipped (no stable usage or newer snapshot to persist).")
        }
    }
    println!("{{}}");
    Ok(())
}
