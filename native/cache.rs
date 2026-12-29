//! Only serialized public representations remain in the server's response cache.
#[cfg(any(target_os = "macos", target_os = "linux"))]
pub(crate) mod month;
use crate::{pricing, types::Time, views::Query};
use axum::body::Bytes;
use sha2::{Digest, Sha256};
use std::{
    collections::VecDeque,
    fs,
    path::Path,
    time::{Duration, Instant},
};

// A ceiling for serialized responses, allocated only as views are requested.
const MAX_BYTES: usize = 64 * 1024 * 1024;
const MAX_VIEWS: usize = 16;

#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize)]
pub struct FileStamp {
    length: u64,
    modified: Option<std::time::SystemTime>,
    #[cfg(unix)]
    identity: (u64, u64, i64, i64),
}

pub fn stamp(path: &Path) -> Option<FileStamp> {
    #[cfg(unix)]
    use std::os::unix::fs::MetadataExt;
    let meta = fs::metadata(path).ok()?;
    Some(FileStamp {
        length: meta.len(),
        modified: meta.modified().ok(),
        #[cfg(unix)]
        identity: (meta.dev(), meta.ino(), meta.ctime(), meta.ctime_nsec()),
    })
}
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Revision {
    db: Option<FileStamp>,
    wal: Option<FileStamp>,
    rates: Option<FileStamp>,
    generation: u64,
    minute: i64,
    day: chrono::NaiveDate,
    timezone: chrono_tz::Tz,
}
impl Revision {
    pub fn current(path: &Path, now: Time) -> Self {
        let real = path.canonicalize().unwrap_or_else(|_| path.to_owned());
        let mut wal = real.as_os_str().to_owned();
        wal.push("-wal");
        Self {
            db: stamp(&real),
            wal: stamp(Path::new(&wal)).filter(|s| s.length != 0),
            rates: stamp(&pricing::cache_path()),
            generation: pricing::generation(),
            minute: now.timestamp().div_euclid(60),
            day: now.date_naive(),
            timezone: now.timezone(),
        }
    }
    // A poll can lag ordinary writes, but must not reuse a different store,
    // a different calendar window or a total computed under different rates.
    pub fn compatible(&self, other: &Self) -> bool {
        let (Some(a), Some(b)) = (&self.db, &other.db) else {
            return false;
        };
        #[cfg(unix)]
        let same_file = (a.identity.0, a.identity.1) == (b.identity.0, b.identity.1);
        #[cfg(not(unix))]
        let same_file = a == b;
        same_file
            && self.day == other.day
            && self.timezone == other.timezone
            && self.rates == other.rates
            && self.generation == other.generation
    }
}
#[derive(Clone)]
pub struct Body {
    pub bytes: Bytes,
    pub etag: String,
}
impl Body {
    #[cfg(test)]
    pub fn new(value: &serde_json::Value) -> Self {
        Self::from_bytes(serde_json::to_vec(value).expect("JSON value"))
    }
    pub fn from_bytes(data: Vec<u8>) -> Self {
        let bytes = Bytes::from(data);
        let digest = format!("{:x}", Sha256::digest(&bytes));
        Self {
            bytes,
            etag: format!("\"sha256-{}\"", &digest[..32]),
        }
    }
    pub fn matches(&self, header: &str) -> bool {
        header
            .split(',')
            .map(str::trim)
            .any(|x| x == "*" || x.strip_prefix("W/").unwrap_or(x) == self.etag)
    }
}
struct Entry {
    query: Query,
    rev: Revision,
    body: Body,
    failed: Option<Instant>,
    stale_only: bool,
}
#[derive(Default)]
pub struct Cache {
    entries: VecDeque<Entry>,
    size: usize,
    refreshing: Vec<Query>,
}
impl Cache {
    pub fn clear(&mut self) {
        self.entries.clear();
        self.size = 0;
    }
    pub fn needs_store_probe(&self, q: &Query, rev: &Revision) -> bool {
        self.entries
            .iter()
            .find(|e| e.query == *q)
            .is_some_and(|e| e.stale_only || e.rev.db != rev.db || e.rev.wal != rev.wal)
    }
    // A true second element reserves one refresh, including time spent
    // waiting behind another view. Keep reservations bounded across evictions.
    pub fn get(&mut self, q: &Query, rev: &Revision, allow_stale: bool) -> Option<(Body, bool)> {
        if rev.db.is_none() {
            self.clear();
            return None;
        }
        let idx = self.entries.iter().position(|e| e.query == *q)?;
        let entry = self.entries.remove(idx)?;
        if !entry.rev.compatible(rev) {
            self.size -= entry.body.bytes.len();
            return None;
        }
        let stale = entry.stale_only || entry.rev != *rev;
        let retry = stale
            && allow_stale
            && self.refreshing.len() < MAX_VIEWS
            && !self.refreshing.contains(q)
            && entry
                .failed
                .is_none_or(|t| t.elapsed() >= Duration::from_secs(60));
        if retry {
            self.refreshing.push(q.clone());
        }
        let answer = (!stale || allow_stale).then(|| (entry.body.clone(), retry));
        self.entries.push_back(entry);
        answer
    }
    pub fn finish_refresh(&mut self, q: &Query, failed: bool) {
        self.refreshing.retain(|pending| pending != q);
        if failed && let Some(e) = self.entries.iter_mut().find(|e| e.query == *q) {
            e.failed = Some(Instant::now());
        }
    }
    pub fn put(&mut self, query: Query, rev: Revision, body: Body, stale_only: bool) {
        // An oversized rebuild must leave its previous validator available
        // to automatic polls. A fresh request will still miss on the revision.
        if body.bytes.len() > MAX_BYTES {
            return;
        }
        if let Some(i) = self.entries.iter().position(|e| e.query == query) {
            self.size -= self.entries.remove(i).unwrap().body.bytes.len();
        }
        self.size += body.bytes.len();
        self.entries.push_back(Entry {
            query,
            rev,
            body,
            failed: None,
            stale_only,
        });
        while self.entries.len() > MAX_VIEWS || self.size > MAX_BYTES {
            let victim = self
                .entries
                .iter()
                .take(self.entries.len() - 1)
                .position(|e| !self.refreshing.contains(&e.query))
                .unwrap_or(0);
            self.size -= self.entries.remove(victim).unwrap().body.bytes.len();
        }
    }
}
