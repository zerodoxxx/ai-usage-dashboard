//! Optional Artificial Analysis task-cost catalog.
//!
//! Cache reads never require the network. A configured key enables a bounded
//! background refresh and is supplied to curl over stdin, never as an argument.
use std::collections::HashMap;
use std::fs;
#[cfg(unix)]
use std::fs::OpenOptions;
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{Arc, Condvar, Mutex, OnceLock};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use regex::Regex;
use serde::{
    Deserialize, Serialize,
    de::{Deserializer, MapAccess, SeqAccess, Visitor},
};
use serde_json::{Map, Number, Value, json};
use sha2::{Digest, Sha256};

const TTL: f64 = 7.0 * 24.0 * 60.0 * 60.0;
const MAX_BYTES: usize = 4 * 1024 * 1024;
const MAX_PAGES: u64 = 50;
const BUDGET: Duration = Duration::from_secs(8);
const ENDPOINT: &str = "https://artificialanalysis.ai/api/v2/language/models/free";

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Catalog {
    pub status: String,
    pub rows: Vec<Value>,
    pub version: Option<String>,
    pub fetched_at: Option<f64>,
}

impl Catalog {
    fn empty(status: &str) -> Self {
        Self {
            status: status.into(),
            rows: vec![],
            version: None,
            fetched_at: None,
        }
    }
    fn with_data(status: &str, data: &Data) -> Self {
        Self {
            status: status.into(),
            rows: data.rows.clone(),
            version: Some(data.version.clone()),
            fetched_at: Some(data.fetched_at),
        }
    }
}

#[derive(Debug, Clone)]
struct Data {
    rows: Vec<Value>,
    version: String,
    fetched_at: f64,
}

#[derive(Default)]
struct State {
    data: Option<Data>,
    loaded: bool,
    refreshing: bool,
    key_hash: Vec<u8>,
    failures: u32,
    retry_at: f64,
    error: String,
}
type Shared = Arc<(Mutex<State>, Condvar)>;
static STATES: OnceLock<Mutex<HashMap<PathBuf, Shared>>> = OnceLock::new();

fn states(path: &Path) -> Shared {
    let mut entries = STATES.get_or_init(Default::default).lock().unwrap();
    entries
        .entry(path.to_path_buf())
        .or_insert_with(|| Arc::new((Mutex::new(State::default()), Condvar::new())))
        .clone()
}
fn now() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs_f64()
}
fn home() -> PathBuf {
    std::env::var_os("HOME")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("."))
}
pub fn aa_key_path() -> PathBuf {
    home().join(".config/ai-usage-dashboard/artificial-analysis.key")
}
pub fn aa_cache_path() -> PathBuf {
    std::env::var_os("XDG_CACHE_HOME")
        .filter(|v| !v.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| home().join(".cache"))
        .join("ai-usage-dashboard/aa-task-costs.json")
}
#[cfg(unix)]
fn read_key() -> Option<String> {
    let s = fs::read_to_string(aa_key_path()).ok()?;
    let key = s.trim();
    if key.is_empty() || key.contains(['\r', '\n', '\0']) {
        None
    } else {
        Some(key.to_owned())
    }
}
#[cfg(not(unix))]
fn read_key() -> Option<String> {
    // Key configuration and private cache persistence require POSIX permissions.
    None
}
fn fresh(data: &Data, now: f64) -> bool {
    let age = now - data.fetched_at;
    (0.0..TTL).contains(&age)
}
fn positive(v: &Value, allow_zero: bool) -> Option<f64> {
    let f = v.as_f64()?;
    (f.is_finite() && if allow_zero { f >= 0.0 } else { f > 0.0 }).then_some(f)
}
fn version(v: &Value) -> Option<String> {
    let re = VERSION_RE.get_or_init(|| Regex::new(r"^[0-9]+(?:\.[0-9]+)?$").unwrap());
    let s = match v {
        Value::String(s) => s.trim().to_owned(),
        Value::Number(n) => {
            let value = n.as_f64()?;
            return (value.is_finite() && value > 0.0).then(|| n.to_string());
        }
        _ => return None,
    };
    (re.is_match(&s) && s.parse::<f64>().is_ok_and(|f| f.is_finite() && f > 0.0)).then_some(s)
}
static VERSION_RE: OnceLock<Regex> = OnceLock::new();
fn row(name: &Value, slug: &Value, cost: &Value) -> Option<Value> {
    let name = name.as_str()?.trim();
    let slug = slug.as_str()?.trim();
    if name.is_empty() || slug.is_empty() {
        return None;
    }
    Some(json!({"name":name,"slug":slug,"cost_per_task":positive(cost,false)?}))
}

// serde_json normally keeps the last repeated key. Cache validation rejects
// duplicates at every nesting level, matching the existing dashboard.
struct Unique(Value);
impl<'de> Deserialize<'de> for Unique {
    fn deserialize<D: Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
        struct V;
        impl<'de> Visitor<'de> for V {
            type Value = Unique;
            fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
                f.write_str("a JSON value without duplicate keys")
            }
            fn visit_bool<E: serde::de::Error>(self, v: bool) -> Result<Unique, E> {
                Ok(Unique(Value::Bool(v)))
            }
            fn visit_i64<E: serde::de::Error>(self, v: i64) -> Result<Unique, E> {
                Ok(Unique(Value::Number(v.into())))
            }
            fn visit_u64<E: serde::de::Error>(self, v: u64) -> Result<Unique, E> {
                Ok(Unique(Value::Number(v.into())))
            }
            fn visit_f64<E: serde::de::Error>(self, v: f64) -> Result<Unique, E> {
                Number::from_f64(v)
                    .map(|n| Unique(Value::Number(n)))
                    .ok_or_else(|| E::custom("non-finite number"))
            }
            fn visit_str<E: serde::de::Error>(self, v: &str) -> Result<Unique, E> {
                Ok(Unique(Value::String(v.into())))
            }
            fn visit_string<E: serde::de::Error>(self, v: String) -> Result<Unique, E> {
                Ok(Unique(Value::String(v)))
            }
            fn visit_none<E: serde::de::Error>(self) -> Result<Unique, E> {
                Ok(Unique(Value::Null))
            }
            fn visit_unit<E: serde::de::Error>(self) -> Result<Unique, E> {
                Ok(Unique(Value::Null))
            }
            fn visit_seq<A: SeqAccess<'de>>(self, mut a: A) -> Result<Unique, A::Error> {
                let mut v = Vec::new();
                while let Some(Unique(x)) = a.next_element()? {
                    v.push(x)
                }
                Ok(Unique(Value::Array(v)))
            }
            fn visit_map<A: MapAccess<'de>>(self, mut a: A) -> Result<Unique, A::Error> {
                let mut m = Map::new();
                while let Some(k) = a.next_key::<String>()? {
                    if m.contains_key(&k) {
                        return Err(serde::de::Error::custom("duplicate key"));
                    }
                    let Unique(v) = a.next_value()?;
                    m.insert(k, v);
                }
                Ok(Unique(Value::Object(m)))
            }
        }
        d.deserialize_any(V)
    }
}
fn parse_cache(bytes: &[u8]) -> Option<Data> {
    if bytes.is_empty() || bytes.len() > MAX_BYTES {
        return None;
    }
    let Unique(v) = serde_json::from_slice::<Unique>(bytes).ok()?;
    if v.get("schema_version")?.as_i64()? != 1 {
        return None;
    }
    let ver = version(v.get("version")?)?;
    let fetched_at = positive(v.get("fetched_at")?, true)?;
    let values = v.get("rows")?.as_array()?;
    if values.is_empty() {
        return None;
    }
    let mut rows = Vec::with_capacity(values.len());
    for v in values {
        let obj = v.as_object()?;
        if obj.len() != 3
            || !obj.contains_key("name")
            || !obj.contains_key("slug")
            || !obj.contains_key("cost_per_task")
        {
            return None;
        }
        rows.push(row(&v["name"], &v["slug"], &v["cost_per_task"])?);
    }
    Some(Data {
        rows,
        version: ver,
        fetched_at,
    })
}
fn read_cache(path: &Path) -> Option<Data> {
    let meta = fs::metadata(path).ok()?;
    if !meta.is_file() || meta.len() == 0 || meta.len() > MAX_BYTES as u64 {
        return None;
    }
    let mut buf = Vec::new();
    fs::File::open(path)
        .ok()?
        .take((MAX_BYTES + 1) as u64)
        .read_to_end(&mut buf)
        .ok()?;
    parse_cache(&buf)
}
#[cfg(unix)]
fn write_cache(path: &Path, data: &Data) -> std::io::Result<()> {
    use std::os::unix::fs::{DirBuilderExt, OpenOptionsExt};
    let parent = path
        .parent()
        .ok_or_else(|| std::io::Error::other("cache has no parent"))?;
    let mut builder = fs::DirBuilder::new();
    builder.recursive(true).mode(0o700).create(parent)?;
    // create_new protects against collisions and existing links.
    let payload = serde_json::to_vec(
        &json!({"schema_version":1,"version":data.version,"fetched_at":data.fetched_at,"rows":data.rows}),
    )?;
    for n in 0..100u32 {
        let candidate = parent.join(format!(".aa-task-costs.{}.{}", std::process::id(), n));
        let mut f = match OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&candidate)
        {
            Ok(f) => f,
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(e) => return Err(e),
        };
        let result = (|| {
            f.write_all(&payload)?;
            f.sync_all()?;
            fs::rename(&candidate, path)
        })();
        if result.is_err() {
            let _ = fs::remove_file(candidate);
        }
        return result;
    }
    Err(std::io::Error::other("unable to create cache file"))
}
#[cfg(not(unix))]
fn write_cache(_path: &Path, _data: &Data) -> std::io::Result<()> {
    Err(std::io::Error::new(
        std::io::ErrorKind::Unsupported,
        "private cache storage is unsupported on this platform",
    ))
}

#[derive(Debug)]
struct FetchError {
    status: &'static str,
    retry_after: Option<f64>,
}
fn unavailable() -> FetchError {
    FetchError {
        status: "unavailable",
        retry_after: None,
    }
}
fn retry_after(raw: &str, now: f64) -> Option<f64> {
    let text = raw.trim();
    let delay = text.parse::<f64>().ok().or_else(|| {
        chrono::DateTime::parse_from_rfc2822(text)
            .ok()
            .map(|date| date.timestamp() as f64 - now)
    })?;
    (delay.is_finite() && delay > 0.0).then_some(delay.min(86400.0))
}
fn parse_pages<F>(mut fetch: F) -> Result<(Vec<Value>, String), FetchError>
where
    F: FnMut(u64) -> Result<Value, FetchError>,
{
    let mut expected_version = None;
    let mut expected_total: Option<Option<u64>> = None;
    let mut rows = Vec::new();
    for page in 1..=MAX_PAGES {
        let v = fetch(page)?;
        let next_version = version(
            v.get("intelligence_index_version")
                .ok_or_else(unavailable)?,
        )
        .ok_or_else(unavailable)?;
        if expected_version
            .as_ref()
            .is_some_and(|x| x != &next_version)
        {
            return Err(unavailable());
        }
        expected_version = Some(next_version);
        for item in v
            .get("data")
            .and_then(Value::as_array)
            .ok_or_else(unavailable)?
        {
            if let Some(r) = row(
                &item["name"],
                &item["slug"],
                &item["artificial_analysis_intelligence_index_cost"]["cost_per_task"]["total_cost"],
            ) {
                rows.push(r)
            }
        }
        let p = v
            .get("pagination")
            .and_then(Value::as_object)
            .ok_or_else(unavailable)?;
        if p.contains_key("page") && p["page"].as_u64() != Some(page) {
            return Err(unavailable());
        }
        let total = match p.get("total_pages") {
            None | Some(Value::Null) => None,
            Some(v) => Some(
                v.as_u64()
                    .filter(|n| *n >= page && *n <= MAX_PAGES)
                    .ok_or_else(unavailable)?,
            ),
        };
        if expected_total.is_some_and(|x| x != total) {
            return Err(unavailable());
        }
        expected_total = Some(total);
        let more = p
            .get("has_more")
            .and_then(Value::as_bool)
            .ok_or_else(unavailable)?;
        if total.is_some_and(|n| if more { page >= n } else { page < n }) {
            return Err(unavailable());
        }
        if !more {
            return if rows.is_empty() {
                Err(unavailable())
            } else {
                Ok((rows, expected_version.unwrap()))
            };
        }
    }
    Err(unavailable())
}

fn fetch_page(key: &str, page: u64, deadline: Instant) -> Result<Value, FetchError> {
    fetch_page_using(key, page, deadline, Path::new("curl"))
}
fn fetch_page_using(
    key: &str,
    page: u64,
    deadline: Instant,
    curl: &Path,
) -> Result<Value, FetchError> {
    let remain = deadline
        .checked_duration_since(Instant::now())
        .ok_or_else(unavailable)?
        .as_secs_f64();
    if remain <= 0.0 {
        return Err(unavailable());
    }
    // No redirect following, endpoint is fixed, and config is delivered via a pipe.
    let escaped = key.replace('\\', "\\\\").replace('"', "\\\"");
    let config = format!("header = \"x-api-key: {escaped}\"\n");
    let mut child = Command::new(curl)
        .args([
            "-q",
            "--silent",
            "--proto",
            "=https",
            "--max-time",
            &format!("{remain:.3}"),
            "--max-filesize",
            &MAX_BYTES.to_string(),
            "--header",
            "Accept: application/json",
            "--user-agent",
            "ai-usage-dashboard/1.0",
            "--config",
            "-",
            "--write-out",
            "\n%{http_code}\n%{content_type}\n%header{retry-after}",
            "--url",
            &format!("{ENDPOINT}?page={page}"),
        ])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|_| unavailable())?;
    if child
        .stdin
        .take()
        .ok_or_else(unavailable)?
        .write_all(config.as_bytes())
        .is_err()
    {
        let _ = child.kill();
        let _ = child.wait();
        return Err(unavailable());
    }
    let mut bytes = Vec::new();
    let _ = child
        .stdout
        .take()
        .ok_or_else(unavailable)?
        .take((MAX_BYTES + 1025) as u64)
        .read_to_end(&mut bytes);
    if bytes.len() > MAX_BYTES + 1024 {
        let _ = child.kill();
        let _ = child.wait();
        return Err(unavailable());
    }
    if !child.wait().map_err(|_| unavailable())?.success() || Instant::now() > deadline {
        return Err(unavailable());
    }
    let c = bytes
        .iter()
        .rposition(|x| *x == b'\n')
        .ok_or_else(unavailable)?;
    let b = bytes[..c]
        .iter()
        .rposition(|x| *x == b'\n')
        .ok_or_else(unavailable)?;
    let a = bytes[..b]
        .iter()
        .rposition(|x| *x == b'\n')
        .ok_or_else(unavailable)?;
    let code = std::str::from_utf8(&bytes[a + 1..b])
        .map_err(|_| unavailable())?
        .parse::<u16>()
        .map_err(|_| unavailable())?;
    if code == 401 || code == 403 {
        return Err(FetchError {
            status: "invalid_key",
            retry_after: None,
        });
    }
    if code == 429 {
        return Err(FetchError {
            status: "rate_limited",
            retry_after: std::str::from_utf8(&bytes[c + 1..])
                .ok()
                .and_then(|value| retry_after(value, now())),
        });
    }
    if !(200..300).contains(&code) {
        return Err(unavailable());
    }
    let content = std::str::from_utf8(&bytes[b + 1..c])
        .map_err(|_| unavailable())?
        .to_ascii_lowercase();
    if !content.is_empty() && !content.contains("json") {
        return Err(unavailable());
    }
    if a > MAX_BYTES {
        return Err(unavailable());
    }
    serde_json::from_slice(&bytes[..a]).map_err(|_| unavailable())
}
fn refresh(shared: Shared, path: PathBuf, key: String, fingerprint: Vec<u8>) {
    let deadline = Instant::now() + BUDGET;
    let outcome = parse_pages(|p| fetch_page(&key, p, deadline));
    let (lock, changed) = &*shared;
    let mut s = lock.lock().unwrap();
    if s.key_hash == fingerprint {
        match outcome {
            Ok((rows, version)) => {
                let d = Data {
                    rows,
                    version,
                    fetched_at: now(),
                };
                let _ = write_cache(&path, &d);
                s.data = Some(d);
                s.failures = 0;
                s.retry_at = 0.0;
                s.error.clear();
            }
            Err(e) => {
                s.failures = s.failures.saturating_add(1);
                s.error = e.status.into();
                let delay = e.retry_after.unwrap_or_else(|| {
                    (60u64.saturating_mul(1u64 << s.failures.saturating_sub(1).min(6))).min(3600)
                        as f64
                });
                s.retry_at = now() + delay;
            }
        }
    }
    s.refreshing = false;
    changed.notify_all();
}
fn catalog(network: bool) -> Catalog {
    catalog_with(read_key(), aa_cache_path(), network)
}
fn catalog_with(key: Option<String>, path: PathBuf, network: bool) -> Catalog {
    let Some(key) = key else {
        return Catalog::empty("unconfigured");
    };
    let shared = states(&path);
    let (lock, changed) = &*shared;
    let fingerprint = Sha256::digest(key.as_bytes()).to_vec();
    let mut s = lock.lock().unwrap();
    if s.key_hash != fingerprint {
        s.key_hash = fingerprint.clone();
        s.failures = 0;
        s.retry_at = 0.0;
        s.error.clear();
    }
    if !s.loaded {
        s.data = read_cache(&path);
        s.loaded = true;
    }
    let instant = now();
    if s.data.as_ref().is_some_and(|d| fresh(d, instant)) {
        return Catalog::with_data("fresh", s.data.as_ref().unwrap());
    }
    if network && !s.refreshing && instant >= s.retry_at {
        s.refreshing = true;
        let clone = shared.clone();
        let cache_path = path.clone();
        thread::spawn(move || refresh(clone, cache_path, key, fingerprint));
    }
    if let Some(d) = &s.data {
        return Catalog::with_data("stale", d);
    }
    if network && s.refreshing {
        let (guard, _) = changed
            .wait_timeout_while(s, BUDGET, |s| s.refreshing)
            .unwrap();
        s = guard;
    }
    if let Some(d) = &s.data {
        return Catalog::with_data(if fresh(d, now()) { "fresh" } else { "stale" }, d);
    }
    Catalog::empty(if s.error.is_empty() {
        "unavailable"
    } else {
        &s.error
    })
}
pub fn get_catalog() -> Catalog {
    catalog(std::env::var("AI_USAGE_OFFLINE").as_deref() != Ok("1"))
}
pub fn get_cached_catalog() -> Catalog {
    catalog(false)
}

#[derive(Debug, Clone)]
pub struct TaskCostEntry {
    pub row: Value,
    pub name: String,
    pub cost_per_task: f64,
}
pub struct TaskCostIndex {
    entries: HashMap<String, Option<TaskCostEntry>>,
    pub row_count: usize,
}
static EFFORT: OnceLock<Regex> = OnceLock::new();
static WORDS: OnceLock<Regex> = OnceLock::new();
static MEDIUM: OnceLock<Regex> = OnceLock::new();
fn effort() -> &'static Regex {
    EFFORT.get_or_init(||Regex::new(r"(?i)\s*\(\s*(low|medium|high|xhigh|max|non-reasoning)\s*(?:,\s*default fallback\s*)?\)\s*$").unwrap())
}
fn identity(s: &str) -> String {
    let lower = s.to_lowercase();
    WORDS
        .get_or_init(|| Regex::new(r"[a-z0-9]+").unwrap())
        .find_iter(&lower)
        .map(|m| m.as_str())
        .collect::<Vec<_>>()
        .join(" ")
}
impl TaskCostIndex {
    pub fn new(rows: &[Value]) -> Self {
        let mut entries = HashMap::new();
        let medium = MEDIUM.get_or_init(|| {
            Regex::new(r"^(?:gemini(?: [0-9]+)* neon|gpt(?: [0-9]+)* astra)$").unwrap()
        });
        for row in rows {
            let Some(name) = row.get("name").and_then(Value::as_str) else {
                continue;
            };
            let Some(cost) = row.get("cost_per_task").and_then(|x| positive(x, false)) else {
                continue;
            };
            let Some(caps) = effort().captures(name) else {
                continue;
            };
            let m = caps.get(0).unwrap();
            let name_key = identity(&name[..m.start()]);
            let desired = if medium.is_match(&name_key) {
                "medium"
            } else {
                "high"
            };
            if name_key.is_empty() || !caps[1].eq_ignore_ascii_case(desired) {
                continue;
            }
            let e = TaskCostEntry {
                row: row.clone(),
                name: name.to_owned(),
                cost_per_task: cost,
            };
            match entries.entry(name_key) {
                std::collections::hash_map::Entry::Vacant(v) => {
                    v.insert(Some(e));
                }
                std::collections::hash_map::Entry::Occupied(mut o) => {
                    o.insert(None);
                }
            }
        }
        Self {
            entries,
            row_count: rows.len(),
        }
    }
    pub fn lookup(&self, model: &str) -> Option<TaskCostEntry> {
        let stripped = effort().replace(model, "");
        self.entries.get(&identity(&stripped)).cloned().flatten()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn cache_rejects_duplicate_keys_invalid_shapes_and_values() {
        let ok=br#"{"schema_version":1,"version":"4.2","fetched_at":123,"rows":[{"name":"X","slug":"x","cost_per_task":0.5}]}"#;
        assert_eq!(parse_cache(ok).unwrap().rows.len(), 1);
        for bad in [br#"{"schema_version":1,"schema_version":1,"version":"4.2","fetched_at":123,"rows":[{"name":"X","slug":"x","cost_per_task":0.5}]}"#.as_slice(),br#"{"schema_version":1,"version":"4.2","fetched_at":123,"rows":[{"name":"X","slug":"x","cost_per_task":0}]}"#,br#"{"schema_version":1,"version":"4.2","fetched_at":123,"rows":[{"name":"X","slug":"x","cost_per_task":1,"extra":1}]}"#] {assert!(parse_cache(bad).is_none());}
        assert!(version(&json!(1e-12)).is_some());
        assert!(version(&json!("1e-12")).is_none());
    }
    #[test]
    fn private_cache_roundtrip() {
        use std::os::unix::fs::PermissionsExt;
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("nested/cache.json");
        let d = Data {
            rows: vec![json!({"name":"X","slug":"x","cost_per_task":1.5})],
            version: "4.2".into(),
            fetched_at: 123.0,
        };
        write_cache(&path, &d).unwrap();
        assert_eq!(
            fs::metadata(&path).unwrap().permissions().mode() & 0o777,
            0o600
        );
        assert_eq!(read_cache(&path).unwrap().rows, d.rows);
    }
    #[test]
    fn cached_catalog_never_starts_a_refresh() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("cache.json");
        let d = Data {
            rows: vec![json!({"name":"X","slug":"x","cost_per_task":1.0})],
            version: "4".into(),
            fetched_at: now() - TTL - 10.0,
        };
        write_cache(&path, &d).unwrap();
        assert_eq!(
            catalog_with(None, path.clone(), false).status,
            "unconfigured"
        );
        let result = catalog_with(Some("test-key".into()), path.clone(), false);
        assert_eq!(result.status, "stale");
        assert_eq!(result.rows, d.rows);
        assert!(!states(&path).0.lock().unwrap().refreshing);
    }
    #[test]
    fn pages_require_consistent_metadata_and_collect_valid_rows() {
        let p = |n, more, total| json!({"intelligence_index_version":"4.2","data":[{"name":"X","slug":"x","artificial_analysis_intelligence_index_cost":{"cost_per_task":{"total_cost":1}}}],"pagination":{"page":n,"total_pages":total,"has_more":more}});
        let (rows, version) = parse_pages(|n| Ok(p(n, n == 1, 2))).unwrap();
        assert_eq!(rows.len(), 2);
        assert_eq!(version, "4.2");
        assert!(parse_pages(|n| Ok(p(n, true, 1))).is_err());
    }
    #[test]
    fn fetch_passes_key_on_stdin_and_handles_server_status_without_network() {
        use std::os::unix::fs::PermissionsExt;
        let dir = tempfile::tempdir().unwrap();
        let script = dir.path().join("curl");
        let input = dir.path().join("input");
        let args = dir.path().join("args");
        fs::write(&script, format!("#!/bin/sh\nprintf '%s\\n' \"$@\" > '{}'\ncat > '{}'\nprintf '{{\"data\":[]}}\\n429\\napplication/json\\n120'\n", args.display(), input.display())).unwrap();
        fs::set_permissions(&script, fs::Permissions::from_mode(0o700)).unwrap();
        let err = fetch_page_using(
            "key-with-\\\"-quote",
            1,
            Instant::now() + Duration::from_secs(2),
            &script,
        )
        .unwrap_err();
        assert_eq!(err.status, "rate_limited");
        assert_eq!(err.retry_after, Some(120.0));
        let passed = fs::read_to_string(args).unwrap();
        assert!(!passed.contains("key-with"));
        assert!(!passed.contains("--location"));
        assert!(passed.contains(&format!("{ENDPOINT}?page=1")));
        assert!(fs::read_to_string(input).unwrap().contains("key-with"));
        assert_eq!(retry_after("86401", 0.0), Some(86400.0));
        assert_eq!(
            retry_after("Thu, 01 Jan 1970 00:02:00 GMT", 30.0),
            Some(90.0)
        );
    }
    #[test]
    fn task_lookup_requires_correct_effort_and_unique_match() {
        let rows = vec![
            json!({"name":"GPT 6 Astra (medium)","slug":"a","cost_per_task":1}),
            json!({"name":"Claude Opus (high)","slug":"b","cost_per_task":2}),
            json!({"name":"Claude Opus (high, default fallback)","slug":"c","cost_per_task":3}),
            json!({"name":"Gemini Neon (high)","slug":"d","cost_per_task":4}),
        ];
        let i = TaskCostIndex::new(&rows);
        assert_eq!(i.row_count, 4);
        assert_eq!(i.lookup("gpt-6-astra").unwrap().cost_per_task, 1.0);
        assert!(i.lookup("Claude Opus").is_none());
        assert!(i.lookup("Gemini Neon").is_none());
    }
}
