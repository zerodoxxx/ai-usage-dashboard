//! AGY native hook and history capture. Keep source text local to the parser.
use crate::{
    pricing::Catalog,
    types::{Cost, Time, Tokens},
    writer::{self, Call, Snapshot},
};
use chrono::{DateTime, Datelike, Utc};
use rusqlite::{Connection, OpenFlags};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::{HashMap, HashSet},
    env, fs,
    io::{BufRead, BufReader, Write},
    path::{Path, PathBuf},
    time::Duration,
};

mod conversation;
mod t3;
#[cfg(test)]
mod tests;
mod transcript;
pub use t3::{replay, sync, sync_delay};

const PROVIDER: &str = "antigravity";
const DEFAULT_MODEL: &str = "Gemini 3.8 Flash";
const BASE: i64 = 10_000_000;
const MAX: i64 = 10_000_000_000;

fn home() -> PathBuf {
    env::var_os("HOME").map(PathBuf::from).unwrap_or_default()
}
fn expand(p: &str) -> PathBuf {
    if p == "~" {
        home()
    } else if let Some(tail) = p.strip_prefix("~/") {
        home().join(tail)
    } else {
        p.into()
    }
}
fn sidecar(path: &Path, suffix: &str) -> PathBuf {
    let mut name = path.as_os_str().to_owned();
    name.push(suffix);
    name.into()
}
fn sha(bytes: &[u8]) -> String {
    format!("{:x}", Sha256::digest(bytes))
}
fn file_time(path: &Path) -> Option<Time> {
    let dt: DateTime<Utc> = path.metadata().ok()?.modified().ok()?.into();
    Some(dt.with_timezone(&chrono_tz::UTC))
}
fn titles(path: &Path, id: Option<&str>) -> Option<HashMap<String, String>> {
    if !path.is_file() {
        return Some(HashMap::new());
    }
    let db = Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY).ok()?;
    db.busy_timeout(Duration::from_millis(250)).ok()?;
    let mut sql = "SELECT conversation_id,coalesce(nullif(title,''),substr(preview,1,100),'')
        FROM conversation_summaries"
        .to_owned();
    if id.is_some() {
        sql.push_str(" WHERE conversation_id=?");
    }
    let mut stmt = db.prepare(&sql).ok()?;
    let pairs = stmt
        .query_map(rusqlite::params_from_iter(id), |r| {
            Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?))
        })
        .ok()?;
    pairs.collect::<rusqlite::Result<HashMap<_, _>>>().ok()
}
fn model(base: &Path) -> String {
    fs::read(base.join("settings.json"))
        .ok()
        .and_then(|b| serde_json::from_slice::<Value>(&b).ok())
        .and_then(|v| v["model"].as_str().map(|s| s.trim().to_owned()))
        .filter(|s| !s.is_empty())
        .unwrap_or_else(|| DEFAULT_MODEL.into())
}
fn price(cat: &Catalog, model: &str, at: Option<Time>, tokens: Tokens) -> Option<Cost> {
    let provider = crate::pricing::model_provider(model, PROVIDER);
    let p = cat.price(provider, model, None, None, at, tokens);
    (p.status == "known").then_some(p.cost)
}
/// A missing model on a recorded call inherits the most frequent observed
/// model, ties broken in generation order. Unknown rates remain unavailable.
fn snapshot(
    cat: &Catalog,
    id: &str,
    title: Option<String>,
    fallback: String,
    mut events: Vec<Call>,
    fallback_time: Option<Time>,
    origin: Option<&str>,
) -> Snapshot {
    let mut counts = HashMap::new();
    for (i, c) in events
        .iter()
        .enumerate()
        .filter(|(_, c)| !c.model.is_empty())
    {
        counts
            .entry(c.model.clone())
            .or_insert((0usize, std::cmp::Reverse(i)))
            .0 += 1;
    }
    let default = counts
        .into_iter()
        .max_by_key(|(_, n)| *n)
        .map(|(s, _)| s)
        .unwrap_or(fallback);
    let mut total = Tokens::default();
    let mut amount = None;
    for call in &mut events {
        if call.model.is_empty() {
            call.model = default.clone()
        }
        call.id = format!(
            "{id}:{}:{}",
            if origin.is_some() { "call" } else { "step" },
            call.id
        );
        let t = call.tokens;
        total.uncached += t.uncached;
        total.cached += t.cached;
        total.output += t.output;
        total.reasoning += t.reasoning;
        call.cost = price(cat, &call.model, call.at, t);
        if let Some(c) = call.cost {
            let sum = amount.get_or_insert_with(Cost::default);
            sum.usd += c.usd;
            sum.baseline += c.baseline;
            sum.savings += c.savings;
            for i in 0..4 {
                sum.split[i] += c.split[i];
            }
        }
    }
    let model = if events.iter().all(|c| c.model == default) {
        default
    } else {
        "mixed".into()
    };
    let first = events.iter().filter_map(|c| c.at).min().or(fallback_time);
    let last = events.iter().filter_map(|c| c.at).max().or(fallback_time);
    let metadata = if let Some(o) = origin {
        json!({"estimated":false,"token_source":"reported","token_origin":o})
    } else {
        json!({"estimated":true,"token_source":"estimated"})
    };
    Snapshot {
        id: id.to_owned(),
        title: title
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| format!("Session {}", id.chars().take(8).collect::<String>())),
        model,
        created_at: first,
        start_time: first,
        activity_at: last,
        end_time: last,
        tokens: total,
        calls: events.len() as i64,
        cost: amount,
        events,
        metadata,
        ..Snapshot::default()
    }
}
fn safe_id(id: &str) -> bool {
    !id.is_empty()
        && !id.starts_with('.')
        && id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))
}
fn transcript_path(base: &Path, id: &str) -> Option<PathBuf> {
    let dir = base.join("brain").join(id);
    [
        "transcript.jsonl",
        ".system_generated/logs/transcript.jsonl",
    ]
    .iter()
    .map(|p| dir.join(p))
    .find(|p| p.is_file())
}
fn capture(base: &Path, id: &str, hint: Option<&Path>, cat: &Catalog) -> Option<Snapshot> {
    let title =
        || titles(&base.join("conversation_summaries.db"), Some(id)).and_then(|mut m| m.remove(id));
    if safe_id(id) {
        let path = base.join("conversations").join(format!("{id}.db"));
        if let Some(events) = conversation::read(&path).filter(|e| !e.is_empty()) {
            return Some(snapshot(
                cat,
                id,
                title(),
                model(base),
                events,
                file_time(&path),
                Some("agy-conversation-db"),
            ));
        }
    }
    let path = hint
        .filter(|p| p.is_file())
        .map(Path::to_path_buf)
        .or_else(|| transcript_path(base, id))?;
    transcript::read(&path, id, title(), model(base), cat)
}
fn rank(s: &Snapshot) -> (usize, i64, i64) {
    let tier = match s.metadata["token_origin"].as_str() {
        Some("agy-conversation-db") => 3,
        Some("agy-transcript-json") => 2,
        _ => 1,
    };
    (tier, s.calls, s.tokens.total())
}
fn best(
    id: &str,
    roots: &[PathBuf],
    hints: &HashMap<PathBuf, PathBuf>,
    cat: &Catalog,
) -> Option<Snapshot> {
    let mut choice = None;
    for base in roots {
        if let Some(s) = capture(base, id, hints.get(base).map(PathBuf::as_path), cat)
            && choice.as_ref().is_none_or(|old| rank(&s) > rank(old))
        {
            choice = Some(s)
        }
    }
    choice
}
fn hook(
    payload: Value,
    mut roots: Vec<PathBuf>,
    db: &Path,
    cat: &Catalog,
) -> Result<Option<i64>, String> {
    let id = payload["conversationId"]
        .as_str()
        .filter(|s| !s.is_empty())
        .or_else(|| payload["tool_input"]["conversationId"].as_str())
        .unwrap_or_default();
    if id.trim().is_empty() || id == "." || id == ".." || id.contains(['/', '\\', '\0']) {
        return Ok(None);
    }
    let mut hints = HashMap::new();
    if let Some(p) = payload["transcriptPath"]
        .as_str()
        .and_then(|s| expand(s).canonicalize().ok())
        .filter(|p| p.is_file())
    {
        let index = roots
            .iter()
            .position(|r| {
                r.join("brain")
                    .join(id)
                    .canonicalize()
                    .is_ok_and(|d| p.starts_with(d))
            })
            .or_else(|| {
                roots.iter().position(|r| {
                    safe_id(id) && r.join("conversations").join(format!("{id}.db")).is_file()
                })
            })
            .or_else(|| roots.iter().position(|r| r.join("brain").join(id).is_dir()))
            .unwrap_or(0);
        let first = roots.remove(index);
        hints.insert(first.clone(), p);
        roots.insert(0, first);
    }
    let Some(s) = best(id, &roots, &hints, cat) else {
        return Ok(None);
    };
    let written = writer::write(db, PROVIDER, &[s], None)?;
    Ok(written.first().map(|v| v.tokens.total()))
}
fn entries(path: &Path) -> Vec<PathBuf> {
    let mut v: Vec<_> = fs::read_dir(path)
        .into_iter()
        .flatten()
        .filter_map(|e| e.ok().map(|e| e.path()))
        .collect();
    v.sort();
    v
}
fn nested(dir: &Path) -> Option<PathBuf> {
    let mut todo = vec![dir.to_owned()];
    while let Some(p) = todo.pop() {
        for child in entries(&p) {
            if child.is_symlink() {
                continue;
            }
            if child.is_dir() {
                todo.push(child)
            } else if child.file_name().is_some_and(|n| n == "transcript.jsonl") {
                return Some(child);
            }
        }
    }
    None
}
fn backfill(roots: &[PathBuf], db: &Path, cat: &Catalog) -> Result<(), String> {
    let mut ids = Vec::new();
    let mut seen = HashSet::new();
    let mut hints: HashMap<String, HashMap<PathBuf, PathBuf>> = HashMap::new();
    if !roots
        .iter()
        .any(|root| root.join("conversations").is_dir() || root.join("brain").is_dir())
    {
        eprintln!("No Antigravity history directories found. Nothing to import.");
        return Ok(());
    }
    for base in roots {
        for p in entries(&base.join("conversations")) {
            if p.extension().is_some_and(|e| e == "db")
                && let Some(id) = p.file_stem().and_then(|s| s.to_str())
                && seen.insert(id.to_owned())
            {
                ids.push(id.to_owned())
            }
        }
    }
    let db_count = ids.len();
    for base in roots {
        for dir in entries(&base.join("brain")) {
            if !dir.is_dir() || dir.is_symlink() {
                continue;
            }
            let Some(id) = dir.file_name().and_then(|s| s.to_str()) else {
                continue;
            };
            if let Some(p) = transcript_path(base, id).or_else(|| nested(&dir)) {
                hints
                    .entry(id.to_owned())
                    .or_default()
                    .insert(base.clone(), p);
                if seen.insert(id.to_owned()) {
                    ids.push(id.to_owned())
                }
            }
        }
    }
    let mut counts = [0usize; 4];
    let mut events = 0;
    let mut first_error = None;
    for (i, id) in ids.iter().enumerate() {
        if (i >= db_count || safe_id(id))
            && let Some(s) = best(id, roots, &hints.remove(id).unwrap_or_default(), cat)
            && let Some(s) = writer::write(db, PROVIDER, &[s], None)
                .inspect_err(|e| {
                    first_error.get_or_insert_with(|| e.clone());
                })
                .ok()
                .and_then(|mut written| written.pop())
        {
            counts[4 - rank(&s).0] += 1;
            events += s.events.len();
        } else {
            counts[0] += 1
        }
    }
    let [skip, a, b, c] = counts;
    eprintln!("Antigravity backfill: tier1={a} tier2={b} tier3={c} skipped={skip}");
    eprintln!(
        "Backfilled {} Antigravity sessions ({events} events).",
        a + b + c
    );
    first_error.map_or(Ok(()), Err)
}
fn execute(args: &[String]) -> Result<(), String> {
    let mut args = args.iter();
    let mut db = crate::store::db_path();
    let mut root = None;
    let mut gemini = env::var("GEMINI_HOME")
        .ok()
        .filter(|p| !p.is_empty())
        .map(|s| expand(&s))
        .unwrap_or_else(|| home().join(".gemini"));
    let mut fill = false;
    let mut status = false;
    while let Some(name) = args.next() {
        match name.as_str() {
            "--status" => status = true,
            "--backfill" => fill = true,
            "--db" => db = expand(args.next().ok_or("missing database")?),
            "--agy-dir" => root = Some(expand(args.next().ok_or("missing AGY directory")?)),
            "--gemini-home" => gemini = expand(args.next().ok_or("missing Gemini directory")?),
            "--help" | "-h" => {
                println!(
                    "agy-hook [--backfill | --status] [--db PATH] [--agy-dir PATH] [--gemini-home PATH]"
                );
                return Ok(());
            }
            _ => return Err("invalid flag".into()),
        }
    }
    if status && fill {
        return Err("incompatible flags".into());
    }
    if status {
        println!("{}", writer::status(&db)?);
        return Ok(());
    }
    let roots = root.map(|p| vec![p]).unwrap_or_else(|| {
        [
            "antigravity-cli",
            "antigravity",
            "antigravity-ide",
            "antigravity-acp",
        ]
        .iter()
        .map(|d| gemini.join(d))
        .collect()
    });
    if fill {
        return backfill(&roots, &db, &Catalog::load());
    }
    println!("{{}}");
    std::io::stdout().flush().map_err(|_| "stdout failure")?;
    let data = serde_json::from_reader(std::io::stdin().lock()).map_err(|_| "invalid hook")?;
    let total = hook(data, roots, &db, &Catalog::load())?;
    eprintln!(
        "Antigravity capture: {} tokens.",
        total.map_or_else(|| "skipped".into(), |n| n.to_string())
    );
    Ok(())
}
pub fn run(args: &[String]) -> Result<(), String> {
    // Live hooks must never fail the host. Interactive setup needs to know
    // when an explicitly requested history import could not be saved.
    if args == ["__setup-backfill"] {
        return execute(&["--backfill".into()])
            .map_err(|e| format!("Antigravity history import failed: {e}"));
    }
    if execute(args).is_err() {
        eprintln!("Antigravity usage capture skipped.")
    }
    Ok(())
}
