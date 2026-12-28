//! Only serialized public representations survive a request. No per-event idle cache.
use crate::{pricing, types::Time, views::Query};
use axum::body::Bytes;
use sha2::{Digest, Sha256};
use std::{
    collections::VecDeque,
    fs,
    path::Path,
    time::{Duration, Instant},
};

const MAX_BYTES: usize = 4 * 1024 * 1024;
const MAX_VIEWS: usize = 16;

#[derive(Clone, Debug, PartialEq, Eq)]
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
            timezone: now.timezone(),
        }
    }
    pub fn exists(&self) -> bool {
        self.db.is_some()
    }
}
#[derive(Clone)]
pub struct Body {
    pub bytes: Bytes,
    pub etag: String,
}
impl Body {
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
}
#[derive(Default)]
pub struct Cache {
    entries: VecDeque<Entry>,
    size: usize,
}
impl Cache {
    pub fn get(&mut self, q: &Query, rev: &Revision, allow_stale: bool) -> Option<(Body, bool)> {
        if !rev.exists() {
            return None;
        }
        let idx = self.entries.iter().position(|e| e.query == *q)?;
        let entry = self.entries.remove(idx)?;
        let stale = entry.rev != *rev;
        let retry = stale
            && entry
                .failed
                .is_none_or(|t| t.elapsed() >= Duration::from_secs(60));
        let answer = (!stale || allow_stale).then(|| (entry.body.clone(), retry));
        self.entries.push_back(entry);
        answer
    }
    pub fn failure(&mut self, q: &Query) {
        if let Some(e) = self.entries.iter_mut().find(|e| e.query == *q) {
            e.failed = Some(Instant::now());
        }
    }
    pub fn put(&mut self, query: Query, rev: Revision, body: Body) {
        if let Some(i) = self.entries.iter().position(|e| e.query == query) {
            self.size -= self.entries.remove(i).unwrap().body.bytes.len();
        }
        if body.bytes.len() > MAX_BYTES {
            return;
        }
        self.size += body.bytes.len();
        self.entries.push_back(Entry {
            query,
            rev,
            body,
            failed: None,
        });
        while self.entries.len() > MAX_VIEWS || self.size > MAX_BYTES {
            self.size -= self.entries.pop_front().unwrap().body.bytes.len();
        }
    }
}
