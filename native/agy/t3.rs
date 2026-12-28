//! Monitor T3's per-profile conversation files. The source fingerprint is
//! captured before opening a reader and committed atomically with the rows.
use super::*;
use std::{sync::Mutex, time::Instant};
type Stat = (u64, u64, u64, i64, i64);
type Revision = (Option<Stat>, Option<Stat>);
type Seen = (Revision, Option<String>);
const MIN_DELAY: u64 = 30;
const MAX_DELAY: u64 = 300;
static IMPORTER: Mutex<Option<Capture>> = Mutex::new(None);
#[cfg(unix)]
fn stamp(m: fs::Metadata) -> Stat {
    use std::os::unix::fs::MetadataExt;
    (
        m.dev(),
        m.ino(),
        m.len(),
        m.mtime()
            .saturating_mul(1_000_000_000)
            .saturating_add(m.mtime_nsec()),
        m.ctime()
            .saturating_mul(1_000_000_000)
            .saturating_add(m.ctime_nsec()),
    )
}
#[cfg(not(unix))]
fn stamp(m: fs::Metadata) -> Stat {
    let ns = |t: std::io::Result<std::time::SystemTime>| {
        t.ok()
            .and_then(|v| v.duration_since(std::time::UNIX_EPOCH).ok())
            .map_or(0, |t| t.as_nanos() as i64)
    };
    (
        0,
        ns(m.created()) as u64,
        m.len(),
        ns(m.modified()),
        ns(m.created()),
    )
}
pub(super) fn stat(p: &Path) -> std::io::Result<Option<Stat>> {
    match fs::metadata(p) {
        Ok(m) => Ok(Some(stamp(m))),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e),
    }
}
fn revision(p: &Path) -> std::io::Result<Revision> {
    Ok((stat(p)?, stat(&sidecar(p, "-wal"))?))
}
fn checkpoint(path: &Path, rev: Revision) -> String {
    // Python repr of (version, str(path), (db_stat, wal_stat)).
    let part = |s: Option<Stat>| s.map_or_else(|| "None".into(), |t| format!("{t:?}"));
    let raw = path.to_string_lossy();
    let quote = if raw.contains('\'') && !raw.contains('"') {
        '"'
    } else {
        '\''
    };
    let escaped = raw
        .replace('\\', "\\\\")
        .replace(quote, &format!("\\{quote}"))
        .replace('\n', "\\n")
        .replace('\t', "\\t")
        .replace('\r', "\\r");
    sha(format!(
        "(1, {quote}{escaped}{quote}, ({}, {}))",
        part(rev.0),
        part(rev.1)
    )
    .as_bytes())
}
fn checkpoints(db: &Path) -> rusqlite::Result<HashMap<String, String>> {
    let conn = Connection::open_with_flags(db, OpenFlags::SQLITE_OPEN_READ_ONLY)?;
    let mut stmt=conn.prepare("SELECT session_id,metadata_json FROM sessions WHERE provider='antigravity' AND metadata_json LIKE '%t3_capture_fingerprint%'")?;
    let mut rows = stmt.query([])?;
    let mut out = HashMap::new();
    while let Some(row) = rows.next()? {
        let id: String = row.get(0)?;
        if let Ok(v) = serde_json::from_str::<Value>(&row.get::<_, String>(1)?)
            && let Some(h) = v["t3_capture_fingerprint"].as_str()
        {
            out.insert(
                id.strip_prefix("antigravity:").unwrap_or(&id).to_owned(),
                h.to_owned(),
            );
        }
    }
    Ok(out)
}
#[derive(Default)]
pub(super) struct Capture {
    identity: Option<(u64, u64)>,
    history: HashMap<PathBuf, Seen>,
    saved: HashMap<String, String>,
    errors: HashMap<PathBuf, (Revision, Instant, u64)>,
    summaries: HashMap<PathBuf, (Revision, HashMap<String, String>)>,
    delay: u64,
}
impl Capture {
    fn flush(
        &mut self,
        db: &Path,
        pending: &mut Vec<Snapshot>,
        seen: &mut Vec<(PathBuf, Seen)>,
    ) -> Result<usize, String> {
        if pending.is_empty() {
            return Ok(0);
        }
        let count = writer::write(
            db,
            PROVIDER,
            pending,
            Some(Instant::now() + Duration::from_secs(10)),
        )?
        .len();
        for s in pending.drain(..) {
            self.saved.remove(&s.id);
        }
        self.history.extend(seen.drain(..));
        Ok(count)
    }
    pub(super) fn import(
        &mut self,
        root: &Path,
        db: &Path,
        replay: bool,
        get_catalog: impl FnOnce() -> Catalog,
    ) -> Result<usize, String> {
        // Catalog refreshes can read a large pricing file. Unchanged imports
        // only need database and WAL signatures, even after a restart.
        let cat = std::cell::LazyCell::new(get_catalog);
        let mut files = vec![];
        for profile in entries(&root.join("providers/antigravity")) {
            let dir = profile.join("antigravity-acp/conversations");
            files.extend(
                entries(&dir)
                    .into_iter()
                    .filter(|p| p.extension().is_some_and(|e| e == "db")),
            );
        }
        let present: HashSet<_> = files.iter().collect();
        self.history.retain(|p, _| present.contains(p));
        self.errors.retain(|p, _| present.contains(p));
        if files.is_empty() {
            // Drop retained titles/checkpoints and consult the store again if history returns.
            *self = Self {
                delay: (self.delay.max(MIN_DELAY) * 2).min(MAX_DELAY),
                ..Self::default()
            };
            return Ok(0);
        }
        let identity = stat(db)
            .map_err(|_| "could not check store identity")?
            .map(|s| (s.0, s.1));
        if identity != self.identity {
            self.history.clear();
            self.saved.clear();
            self.identity = identity;
            if !replay && identity.is_some() {
                self.saved = checkpoints(db).unwrap_or_default()
            }
        }
        let summary_paths: HashSet<_> = files
            .iter()
            .filter_map(|p| Some(p.parent()?.parent()?.join("conversation_summaries.db")))
            .collect();
        self.summaries.retain(|p, _| summary_paths.contains(p));
        for path in summary_paths {
            if let Ok(rev) = revision(&path)
                && self.summaries.get(&path).is_none_or(|(old, _)| *old != rev)
                && let Some(map) = titles(&path, None)
            {
                self.summaries.insert(path, (rev, map));
            }
        }
        let mut pending = vec![];
        let mut seen = vec![];
        let mut written = 0;
        let mut active = false;
        for path in files {
            let Some(id) = path.file_stem().and_then(|s| s.to_str()) else {
                continue;
            };
            let Ok(rev) = revision(&path) else { continue };
            if rev.0.is_none() {
                continue;
            }
            let summary = path
                .parent()
                .unwrap()
                .parent()
                .unwrap()
                .join("conversation_summaries.db");
            let title = self
                .summaries
                .get(&summary)
                .map(|(_, m)| m.get(id).cloned());
            let prior = self.history.get(&path);
            let captured = (
                rev,
                title
                    .clone()
                    .unwrap_or_else(|| prior.and_then(|(_, s)| s.clone())),
            );
            if prior == Some(&captured) {
                continue;
            }
            let now = Instant::now();
            let retry = self.errors.get(&path).filter(|(r, _, _)| *r == rev);
            if retry.is_some_and(|(_, at, _)| *at > now) {
                continue;
            }
            let source = checkpoint(&path, rev);
            let key = format!(
                "{source}:{}",
                sha(captured.1.as_deref().unwrap_or_default().as_bytes())
            );
            if let Some(saved) = self.saved.get(id) {
                if title.is_none() && saved.starts_with(&format!("{source}:")) {
                    continue;
                }
                if saved == &key {
                    self.history.insert(path, captured);
                    continue;
                }
            }
            let Some(events) = conversation::read(&path) else {
                let delay = retry.map_or(60, |(_, _, n)| (*n * 2).min(MAX_DELAY));
                self.errors
                    .insert(path, (rev, now + Duration::from_secs(delay), delay));
                continue;
            };
            self.errors.remove(&path);
            active = true;
            if events.is_empty() {
                self.history.insert(path, captured);
                continue;
            }
            let mut s = snapshot(
                &cat,
                id,
                captured.1.clone(),
                DEFAULT_MODEL.into(),
                events,
                file_time(&path),
                Some("agy-conversation-db"),
            );
            s.metadata["t3_capture_fingerprint"] = json!(key);
            pending.push(s);
            seen.push((path, captured));
            if pending.len() >= 64 {
                written += self.flush(db, &mut pending, &mut seen)?
            }
        }
        written += self.flush(db, &mut pending, &mut seen)?;
        self.delay = if active {
            MIN_DELAY
        } else {
            (self.delay.max(MIN_DELAY) * 2).min(MAX_DELAY)
        };
        if let Some(at) = self.errors.values().map(|(_, at, _)| *at).min() {
            self.delay = self.delay.min(
                at.saturating_duration_since(Instant::now())
                    .as_secs()
                    .max(MIN_DELAY),
            )
        }
        Ok(written)
    }
}
fn state_dir() -> PathBuf {
    env::var("T3CODE_HOME")
        .ok()
        .filter(|s| !s.is_empty())
        .map(|s| expand(&s))
        .unwrap_or_else(|| home().join(".t3"))
        .join("userdata")
}
pub fn sync() -> Result<usize, String> {
    let root = std::path::absolute(state_dir()).map_err(|_| "invalid T3 state path")?;
    let mut guard = IMPORTER.lock().unwrap_or_else(|e| e.into_inner());
    let capture = guard.get_or_insert_with(Capture::default);
    capture.import(&root, &crate::store::db_path(), false, Catalog::load)
}
pub fn sync_delay() -> Duration {
    let guard = IMPORTER.lock().unwrap_or_else(|e| e.into_inner());
    Duration::from_secs(guard.as_ref().map_or(MIN_DELAY, |c| c.delay.max(MIN_DELAY)))
}
pub fn replay(args: &[String]) -> Result<(), String> {
    let mut root = state_dir();
    let mut db = crate::store::db_path();
    let mut args = args.iter();
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--db" => db = expand(args.next().ok_or("missing database")?),
            "--t3-state-dir" => root = expand(args.next().ok_or("missing state directory")?),
            _ => return Err("unrecognized T3 import option".into()),
        }
    }
    let root = std::path::absolute(root).map_err(|_| "invalid T3 state path")?;
    let count = Capture::default().import(&root, &db, true, Catalog::load)?;
    println!("Imported {count} T3 Antigravity sessions.");
    Ok(())
}
