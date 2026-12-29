//! Disposable aggregate for the first screen. A miss, unsafe location or
//! failed publication always falls back to the read-only SQLite path.
use super::Revision;
use crate::{
    period,
    types::{Time, Window},
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    env,
    fs::{self, OpenOptions},
    io::{Read, Write},
    os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt},
    path::{Path, PathBuf},
};

const LIMIT: u64 = 512 * 1024;
#[cfg(target_os = "macos")]
const READ_FLAGS: i32 = 0x100 | 0x4; // O_NOFOLLOW | O_NONBLOCK
#[cfg(target_os = "linux")]
const READ_FLAGS: i32 = 0x20000 | 0x800;

unsafe extern "C" {
    fn geteuid() -> u32;
}

fn cache_path(create: bool) -> Option<PathBuf> {
    let root = env::var_os("XDG_CACHE_HOME")
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .or_else(|| Some(PathBuf::from(env::var_os("HOME")?).join(".cache")))?;
    if !root.is_absolute() {
        return None;
    }
    let dir = root.join("ai-usage-dashboard");
    if create {
        fs::DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(&dir)
            .ok()?;
    }
    // SAFETY: geteuid has no arguments or preconditions.
    let owner = unsafe { geteuid() };
    let meta = dir.symlink_metadata().ok()?;
    if !meta.is_dir() || meta.uid() != owner || meta.mode() & 0o022 != 0 {
        return None;
    }
    let path = dir.join("priced-month.cache");
    match path.symlink_metadata() {
        Ok(m) if m.is_file() && m.uid() == owner && m.mode() & 0o777 == 0o600 => Some(path),
        Err(e) if create && e.kind() == std::io::ErrorKind::NotFound => Some(path),
        _ => None,
    }
}

// Keep paths and file identities out of the payload. The minute is deliberately
// excluded: the projection is recomputed for the current instant on every hit.
fn header(
    path: &Path,
    revision: &Revision,
    prices: &crate::pricing::Catalog,
    body: &[u8],
) -> Option<String> {
    let key = serde_json::to_vec(&(
        path.as_os_str().as_encoded_bytes(),
        revision.db.as_ref()?,
        &revision.wal,
        &revision.rates,
        revision.generation,
        revision.timezone.name(),
        revision.day.to_string(),
    ))
    .ok()?;
    let digest = Sha256::new()
        .chain_update(env!("BILL_REVISION"))
        .chain_update(prices.feed_digest())
        .chain_update(key)
        .chain_update(body)
        .finalize();
    Some(format!("native-bill-1 {digest:x}"))
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Snapshot {
    as_of: i64,
    cost: f64,
    summary: Value,
    landing: Value,
}

pub(crate) fn read(
    db: &Path,
    revision: &Revision,
    prices: &crate::pricing::Catalog,
    window: &Window,
    health: &Value,
) -> Option<Value> {
    let file = OpenOptions::new()
        .read(true)
        .custom_flags(READ_FLAGS)
        .open(cache_path(false)?)
        .ok()?;
    let info = file.metadata().ok()?;
    // SAFETY: geteuid has no arguments or preconditions.
    if !info.is_file()
        || info.uid() != unsafe { geteuid() }
        || info.mode() & 0o777 != 0o600
        || info.len() > LIMIT
    {
        return None;
    }
    let mut bytes = Vec::new();
    file.take(LIMIT + 1).read_to_end(&mut bytes).ok()?;
    let n = bytes.iter().position(|b| *b == b'\n')?;
    let body = &bytes[n + 1..];
    if bytes.len() > LIMIT as usize || &bytes[..n] != header(db, revision, prices, body)?.as_bytes()
    {
        return None;
    }
    let saved: Snapshot = serde_json::from_slice(body).ok()?;
    if saved.as_of > window.end.timestamp_micros()
        || !saved.summary.is_object()
        || !saved.landing["models"].is_array()
        || !saved.landing["timeline"].is_array()
    {
        return None;
    }
    let analytics = period::analytics(
        "month",
        window,
        &json!({"cost_cached_usd":saved.cost}),
        &saved.landing["timeline"],
        &[],
    );
    Some(json!({
        "tool":"all","time_range":"month","timezone":window.end.timezone().name(),
        "store":health, "summary":saved.summary,"view":"bill",
        "analytics":crate::views::projection(&analytics),
        "landing":saved.landing,
    }))
}

pub(crate) fn write(
    db: &Path,
    revision: &Revision,
    prices: &crate::pricing::Catalog,
    now: Time,
    cost: f64,
    bill: &Value,
) -> Option<()> {
    let body = serde_json::to_vec(&Snapshot {
        as_of: now.timestamp_micros(),
        cost,
        summary: bill["summary"].clone(),
        landing: bill["landing"].clone(),
    })
    .ok()?;
    let line = header(db, revision, prices, &body)?;
    if body.len() + line.len() + 1 > LIMIT as usize || *revision != Revision::current(db, now) {
        return None;
    }
    let path = cache_path(true)?;
    let tmp = path.with_file_name(format!(
        ".priced-month-{}-{}",
        std::process::id(),
        now.timestamp_micros()
    ));
    let mut f = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&tmp)
        .ok()?;
    let result = writeln!(f, "{line}")
        .and_then(|_| f.write_all(&body))
        .and_then(|_| fs::rename(&tmp, &path));
    if result.is_err() {
        let _ = fs::remove_file(&tmp);
    }
    result.ok()
}
