//! Read and refresh the existing LiteLLM cache without sending any usage data.
use super::Rates;
use chrono::{DateTime, Utc};
use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    collections::{HashMap, HashSet},
    env, fs,
    io::{Read, Write},
    path::{Path, PathBuf},
    process::Command,
    sync::{LazyLock, Mutex},
};

const URL: &str =
    "https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json";
const MAX: usize = 16 * 1024 * 1024;
const TTL: i64 = 86_400;
type Index = HashMap<String, RateRow>;

#[derive(Debug, Clone, Deserialize, Serialize)]
pub(super) struct RateRow {
    #[serde(flatten)]
    pub rates: Rates,
    litellm_provider: String,
}
impl RateRow {
    pub fn provider(&self) -> &'static str {
        match self.litellm_provider.as_str() {
            "anthropic" => "claude",
            "gemini" | "vertex_ai-language-models" => "antigravity",
            "deepseek" => "deepseek",
            _ => "codex",
        }
    }
    pub fn for_provider(&self, provider: &str) -> Rates {
        let mut r = self.rates;
        if provider == "claude" {
            if r.cache_write_5m.is_none() {
                if r.cache_creation.is_none() {
                    r.cache_write = Some(round_rate(r.uncached_input * 1.25));
                    r.cache_creation = r.cache_write;
                }
                r.cache_write_5m = r.cache_creation;
            }
            r.cache_write_1h
                .get_or_insert(round_rate(r.uncached_input * 2.));
        }
        r
    }
}
pub(super) fn round_rate(n: f64) -> f64 {
    format!("{n:.10}").parse().unwrap_or(n)
}
pub(super) fn lookup<'a>(index: &'a Index, name: &str) -> Option<(&'a String, &'a RateRow)> {
    static SUFFIX: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"(?:\s*(?:\[[^\]]*\]|\([^)]*\)))+\s*$").unwrap());
    static SEP: LazyLock<Regex> = LazyLock::new(|| Regex::new(r"[\s_]+").unwrap());
    let lower = name.trim().to_lowercase();
    let trimmed = SUFFIX.replace(&lower, "");
    let model = ["openai/", "anthropic/", "google/", "gemini/", "deepseek/"]
        .iter()
        .find_map(|p| trimmed.strip_prefix(p))
        .unwrap_or(&trimmed);
    let base = SEP.replace_all(model, "-");
    let key = base.trim_matches('-');
    let hyphens = key.replace('.', "-");
    let alias = match key {
        "gemini-4-helium" => "gemini-helium",
        "gemini-3.7-flash-tiered" | "gemini-3.7-flash-control" => "gemini-3.7-flash",
        "gemini-3.6-flash-tiered" => "gemini-3.6-flash",
        "gemini-3.1-pro-low" => "gemini-3.1-pro-preview",
        _ => "",
    };
    for k in [
        key,
        hyphens.as_str(),
        alias,
        key.strip_suffix("-latest")
            .unwrap_or("")
            .trim_end_matches('-'),
        hyphens
            .strip_suffix("-latest")
            .unwrap_or("")
            .trim_end_matches('-'),
    ] {
        if let Some(hit) = index.get_key_value(k) {
            if key == "gemini-4-helium" && k == "gemini-helium" && hit.1.provider() != "antigravity"
            {
                continue;
            }
            return Some(hit);
        }
    }
    None
}
fn config_path(raw: std::ffi::OsString) -> PathBuf {
    let path = PathBuf::from(raw);
    if let Ok(rest) = path.strip_prefix("~") {
        return PathBuf::from(env::var_os("HOME").unwrap_or_default()).join(rest);
    }
    path
}
pub fn cache_path() -> PathBuf {
    if let Some(p) = env::var_os("AI_USAGE_PRICING_CACHE").filter(|p| !p.is_empty()) {
        return config_path(p);
    }
    let dir = env::var_os("XDG_CACHE_HOME")
        .filter(|p| !p.is_empty())
        .map(config_path)
        .unwrap_or_else(|| config_path("~/.cache".into()));
    dir.join("ai-usage-dashboard/litellm-pricing.json")
}
pub(super) fn metadata() -> Value {
    json!({"source":"bundled","source_url":URL,"fetched_at":null,"last_checked_at":null,
         "next_retry_at":null,"stale":true,"error":null,"persistence_warning":null,"etag":null,
         "last_modified":null,"initialized":true,"failure_count":0,"models":{}})
}
fn valid(index: &Index) -> bool {
    if index.len() < 20 {
        return false;
    }
    let mut providers = HashSet::new();
    for (k, r) in index {
        let rates = r.rates;
        if k.trim().is_empty()
            || r.litellm_provider.trim().is_empty()
            || [
                Some(rates.uncached_input),
                Some(rates.cached_input),
                Some(rates.output),
                rates.cache_write,
                rates.cache_creation,
                rates.cache_write_5m,
                rates.cache_write_1h,
            ]
            .into_iter()
            .flatten()
            .any(|v| !v.is_finite() || v < 0.)
        {
            return false;
        }
        if matches!(
            r.litellm_provider.as_str(),
            "openai" | "anthropic" | "gemini" | "vertex_ai-language-models" | "deepseek"
        ) {
            providers.insert(r.provider());
        }
    }
    providers.len() >= 3
}

// Do not let a duplicate key silently override a rate, including inside an entry.
struct Checked(Value);
impl<'de> Deserialize<'de> for Checked {
    fn deserialize<D: serde::Deserializer<'de>>(d: D) -> Result<Self, D::Error> {
        struct Visitor;
        impl<'de> serde::de::Visitor<'de> for Visitor {
            type Value = Checked;
            fn expecting(&self, out: &mut std::fmt::Formatter) -> std::fmt::Result {
                out.write_str("JSON without duplicate keys")
            }
            fn visit_map<M: serde::de::MapAccess<'de>>(
                self,
                mut map: M,
            ) -> Result<Checked, M::Error> {
                let mut out = serde_json::Map::new();
                while let Some((k, v)) = map.next_entry::<String, Checked>()? {
                    if out.insert(k, v.0).is_some() {
                        return Err(serde::de::Error::custom("Duplicate pricing key"));
                    }
                }
                Ok(Checked(Value::Object(out)))
            }
            fn visit_seq<S: serde::de::SeqAccess<'de>>(
                self,
                mut items: S,
            ) -> Result<Checked, S::Error> {
                let mut out = vec![];
                while let Some(v) = items.next_element::<Checked>()? {
                    out.push(v.0)
                }
                Ok(Checked(Value::Array(out)))
            }
            fn visit_unit<E>(self) -> Result<Checked, E> {
                Ok(Checked(Value::Null))
            }
            fn visit_bool<E>(self, v: bool) -> Result<Checked, E> {
                Ok(Checked(v.into()))
            }
            fn visit_str<E>(self, v: &str) -> Result<Checked, E> {
                Ok(Checked(v.into()))
            }
            fn visit_u64<E>(self, v: u64) -> Result<Checked, E> {
                Ok(Checked(v.into()))
            }
            fn visit_i64<E>(self, v: i64) -> Result<Checked, E> {
                Ok(Checked(v.into()))
            }
            fn visit_f64<E>(self, v: f64) -> Result<Checked, E> {
                Ok(Checked(v.into()))
            }
        }
        d.deserialize_any(Visitor)
    }
}
fn cached(path: &Path) -> Option<(Index, Value)> {
    let file = fs::File::open(path).ok()?;
    let mut bytes = Vec::new();
    file.take(MAX as u64 + 1).read_to_end(&mut bytes).ok()?;
    if bytes.len() > MAX {
        return None;
    }
    let Checked(mut v) = serde_json::from_slice::<Checked>(&bytes).ok()?;
    if v["source"] != "litellm" || v["source_url"] != URL || v["schema_version"] != 1 {
        return None;
    }
    let fetched = DateTime::parse_from_rfc3339(v["fetched_at"].as_str()?).ok()?;
    let mut meta = metadata();
    for key in ["fetched_at", "etag", "last_modified"] {
        if !(v[key].is_null()
            || v[key]
                .as_str()
                .is_some_and(|s| !s.contains(['\r', '\n', '\0'])))
        {
            return None;
        }
        meta[key] = v[key].clone();
    }
    let index = serde_json::from_value(v["index"].take()).ok()?;
    if !valid(&index) {
        return None;
    }
    meta["source"] = json!("litellm-cache");
    meta["stale"] = json!(Utc::now().timestamp() - fetched.timestamp() >= TTL);
    Some((index, meta))
}
// A successful download remains usable even when disk persistence fails. Retain
// just the provenance for a normal refresh so the file stays authoritative.
struct RefreshState {
    path: PathBuf,
    file_timestamp: Value,
    meta: Value,
    volatile: Option<Index>,
}
static LAST: Mutex<Option<RefreshState>> = Mutex::new(None);
static FETCH: Mutex<()> = Mutex::new(());
static GENERATION: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);

pub fn generation() -> u64 {
    GENERATION.load(std::sync::atomic::Ordering::Acquire)
}
fn state_for(path: &Path) -> (Index, Value, Value) {
    let (index, meta) = cached(path).unwrap_or_else(|| (Index::new(), metadata()));
    let file_timestamp = meta["fetched_at"].clone();
    let state = LAST.lock().unwrap();
    if let Some(previous) = state
        .as_ref()
        .filter(|s| s.path == path && s.file_timestamp == file_timestamp)
    {
        return (
            previous.volatile.clone().unwrap_or(index),
            previous.meta.clone(),
            file_timestamp,
        );
    }
    (index, meta, file_timestamp)
}
pub(super) fn load(path: &Path) -> (Index, Value) {
    let (index, meta, _) = state_for(path);
    (index, meta)
}
pub fn refresh() -> Result<(), String> {
    refresh_with(&cache_path(), fetch)
}
fn refresh_with(
    path: &Path,
    download: impl FnOnce(&mut Index, &mut Value) -> Result<(), String>,
) -> Result<(), String> {
    let _guard = FETCH.lock().map_err(|_| "pricing lock unavailable")?;
    let (mut index, mut meta, mut file_timestamp) = state_for(path);
    let now = Utc::now();
    let date = |key: &str| {
        meta[key]
            .as_str()
            .and_then(|s| DateTime::parse_from_rfc3339(s).ok())
    };
    let next = date("next_retry_at");
    let recent = date("fetched_at").is_some_and(|t| now.timestamp() - t.timestamp() < TTL);
    if recent || next.is_some_and(|t| t > now) {
        return Ok(());
    }
    meta["last_checked_at"] = json!(now.to_rfc3339());
    let mut result = download(&mut index, &mut meta);
    if let Err(reason) = &result {
        let n = meta["failure_count"].as_u64().unwrap_or_default() + 1;
        meta["failure_count"] = json!(n);
        meta["error"] = json!(reason);
        meta["stale"] = json!(true);
        meta["next_retry_at"] =
            json!((now + chrono::Duration::seconds(900 << (n - 1).min(2))).to_rfc3339());
    } else {
        meta["source"] = json!("litellm");
        meta["fetched_at"] = json!(Utc::now().to_rfc3339());
        meta["stale"] = json!(false);
        meta["error"] = Value::Null;
        meta["failure_count"] = json!(0);
        meta["next_retry_at"] = Value::Null;
        match publish(path, &index, &meta) {
            Ok(()) => {
                meta["persistence_warning"] = Value::Null;
                file_timestamp = meta["fetched_at"].clone();
            }
            Err(err) => {
                meta["persistence_warning"] = json!(err.to_string());
                result = Err(err.to_string());
            }
        }
    }
    let volatile = (!meta["persistence_warning"].is_null()).then_some(index);
    *LAST.lock().unwrap() = Some(RefreshState {
        path: path.to_owned(),
        meta,
        file_timestamp,
        volatile,
    });
    GENERATION.fetch_add(1, std::sync::atomic::Ordering::Release);
    result
}
fn publish(path: &Path, index: &Index, meta: &Value) -> std::io::Result<()> {
    let dir = path.parent().unwrap_or(Path::new("."));
    fs::create_dir_all(dir)?;
    let staging = dir.join(format!(
        ".litellm-{}-{}",
        std::process::id(),
        Utc::now().timestamp_micros()
    ));
    let mut options = fs::OpenOptions::new();
    options.create_new(true).write(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let mut temp = options.open(&staging)?;
    let mut write = || {
        serde_json::to_writer(
            &mut temp,
            &json!({"source":"litellm","schema_version":1,"source_url":URL,"fetched_at":meta["fetched_at"],"etag":meta["etag"],"last_modified":meta["last_modified"],"index":index}),
        )?;
        temp.flush()?;
        temp.sync_all()?;
        fs::rename(&staging, path)
    };
    let result = write();
    if result.is_err() {
        let _ = fs::remove_file(staging);
    }
    result
}
fn fetch(index: &mut Index, meta: &mut Value) -> Result<(), String> {
    let mut cmd = Command::new("curl");
    cmd.args([
        "-q",
        "--silent",
        "--show-error",
        "--proto",
        "=https",
        "--max-time",
        "15",
        "--max-filesize",
        "16777216",
        "-A",
        "ai-usage-dashboard/1.0",
        "-H",
        "Accept: application/json, text/plain",
        "--suppress-connect-headers",
        "--dump-header",
        "-",
    ]);
    for (k, h) in [
        ("etag", "If-None-Match"),
        ("last_modified", "If-Modified-Since"),
    ] {
        if let Some(s) = meta[k].as_str() {
            cmd.arg("-H").arg(format!("{h}: {s}"));
        }
    }
    let response = cmd.arg(URL).output().map_err(|e| e.to_string())?;
    if !response.status.success() {
        return Err(format!("LiteLLM download failed: {}", response.status));
    }
    let end = response
        .stdout
        .windows(4)
        .position(|w| w == b"\r\n\r\n")
        .ok_or("Missing HTTP headers")?;
    let head = std::str::from_utf8(&response.stdout[..end]).map_err(|_| "Invalid headers")?;
    let header = |key: &str| {
        head.lines()
            .filter_map(|l| l.split_once(':'))
            .find(|(n, _)| n.eq_ignore_ascii_case(key))
            .map(|(_, v)| v.trim())
    };
    match head.split_whitespace().nth(1) {
        Some("304") if !index.is_empty() => return Ok(()),
        Some("200") => {}
        _ => return Err("Unexpected LiteLLM response".into()),
    }
    let content_type = header("content-type")
        .unwrap_or_default()
        .to_ascii_lowercase();
    if !content_type.contains("application/json") && !content_type.contains("text/plain") {
        return Err("Expected JSON or text".into());
    }
    *index = parse_feed(&response.stdout[end + 4..])?;
    meta["etag"] = json!(header("etag"));
    meta["last_modified"] = json!(header("last-modified"));
    Ok(())
}
fn parse_feed(bytes: &[u8]) -> Result<Index, String> {
    if bytes.len() > MAX {
        return Err("Feed too large".into());
    }
    let Checked(feed) = serde_json::from_slice::<Checked>(bytes).map_err(|e| e.to_string())?;
    let feed = feed.as_object().ok_or("Expected JSON object")?;
    let mut index = Index::new();
    let mut bare = HashSet::new();
    let mut direct = HashMap::new();
    let mut aliases = Vec::new();
    for (name, obj) in feed {
        let raw = name.trim().to_lowercase();
        let mut key = raw.as_str();
        if raw == "sample_spec" || key.is_empty() || !obj.is_object() {
            continue;
        }
        let provider = obj["litellm_provider"].as_str();
        let mode = obj["mode"].as_str();
        if let Some((prefix, suffix)) = raw.split_once('/') {
            if !matches!(prefix, "openai" | "anthropic" | "gemini" | "deepseek")
                || suffix.is_empty()
                || suffix.contains('/')
            {
                continue;
            }
            key = suffix;
            if prefix == "gemini"
                && matches!(provider, None | Some("gemini"))
                && matches!(mode, None | Some("chat" | "responses"))
            {
                if let Some(target) = obj["alias_of"].as_str() {
                    aliases.push((key.to_string(), target.trim().to_lowercase()));
                }
            }
        }
        if !matches!(mode, Some("chat" | "responses")) {
            continue;
        }
        let Some(
            p @ ("openai" | "anthropic" | "gemini" | "vertex_ai-language-models" | "deepseek"),
        ) = provider
        else {
            continue;
        };
        let amount = |k: &str| {
            obj[k]
                .as_f64()
                .filter(|n| *n >= 0.)
                .map(|n| n * 1e6)
                .filter(|n| n.is_finite())
        };
        let (Some(input), Some(output)) = (
            amount("input_cost_per_token"),
            amount("output_cost_per_token"),
        ) else {
            continue;
        };
        if input == 0. && output == 0. {
            continue;
        }
        let creation = amount("cache_creation_input_token_cost").map(round_rate);
        let rates = Rates {
            uncached_input: round_rate(input),
            cached_input: round_rate(amount("cache_read_input_token_cost").unwrap_or(input)),
            output: round_rate(output),
            cache_write: creation,
            cache_creation: creation,
            cache_write_5m: creation,
            cache_write_1h: creation
                .and_then(|_| amount("cache_creation_input_token_cost_above_1hr").map(round_rate)),
        };
        let value = RateRow {
            rates,
            litellm_provider: p.to_string(),
        };
        if raw.starts_with("gemini/") && p == "gemini" && obj.get("alias_of").is_none() {
            direct.insert(raw.clone(), value.clone());
        }
        if raw == key {
            bare.insert(raw.clone());
        } else if bare.contains(key) {
            continue;
        }
        index.insert(key.to_string(), value);
    }
    for (alias, target) in aliases {
        if let Some(row) = direct.get(&target) {
            index.entry(alias).or_insert_with(|| row.clone());
        }
    }
    if !valid(&index) {
        return Err("LiteLLM feed missing models or providers".into());
    }
    Ok(index)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{pricing::Catalog, types::Tokens};
    fn fixture() -> Value {
        let mut feed = json!({});
        for i in 0..20 {
            feed[format!("filler-{i}")] = json!({"mode":"chat","litellm_provider":(["openai","anthropic","gemini"][i%3]),"input_cost_per_token":1e-6,"output_cost_per_token":2e-6});
        }
        feed["o3"] = json!({"mode":"responses","litellm_provider":"openai","input_cost_per_token":2e-6,"output_cost_per_token":8e-6});
        feed["claude-opus-5-5"] = json!({"mode":"chat","litellm_provider":"anthropic","input_cost_per_token":15e-6,"output_cost_per_token":75e-6});
        feed["gemini/gemini-helium"] = json!({"mode":"chat","litellm_provider":"gemini","input_cost_per_token":0.75e-6,"output_cost_per_token":4e-6});
        feed["gemini/gemini-4-helium"] = json!({"alias_of":"gemini/gemini-helium"});
        feed
    }

    #[test]
    fn cached_prices_apply_to_observed_models_without_replacing_alias_targets() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("nested/pricing.json");
        let idx = parse_feed(&serde_json::to_vec(&fixture()).unwrap()).unwrap();
        let mut meta = metadata();
        meta["fetched_at"] = json!("2026-01-01T00:00:00Z");
        publish(&path, &idx, &meta).unwrap();
        let catalog = Catalog::from_path(&path);
        assert_eq!(catalog.payload()["__meta__"]["source"], "litellm-cache");
        let initial = catalog.payload();
        assert_eq!(
            catalog
                .quote("codex", "o3", None, None, None, Tokens::default())
                .canonical,
            "o3-mini"
        );
        assert_eq!(initial, catalog.payload());
        catalog.observe("codex", "o3");
        assert_eq!(catalog.rates("codex", "o3").unwrap()["uncached_input"], 2.);
        assert_eq!(
            catalog.rates("codex", "o3-mini").unwrap()["uncached_input"],
            1.10
        );
        catalog.observe("claude", "claude-opus-5-5");
        let rates = catalog.rates("claude", "Claude Opus 5.5").unwrap();
        assert_eq!(rates["cache_write_5m"], 18.75);
        assert_eq!(rates["cache_write_1h"], 30.);
        catalog.observe("antigravity", "gemini-4-helium");
        assert_eq!(catalog.payload()["gemini-4-helium"]["output"], 4.);
    }
    #[test]
    fn malformed_cache_is_ignored_even_if_it_looks_complete() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("pricing.json");
        let idx = parse_feed(&serde_json::to_vec(&fixture()).unwrap()).unwrap();
        let valid = json!({"schema_version":1,"source":"litellm","source_url":URL,"index":idx,"fetched_at":"2026-01-01T00:00:00Z"});
        let mut invalid = valid.clone();
        invalid["index"]["o3"]["output"] = json!(-5);
        for raw in [
            invalid.to_string(),
            valid
                .to_string()
                .replacen("{", "{\"source\":\"injected\",", 1),
            valid.to_string().replace(URL, "https://wrong.example"),
        ] {
            fs::write(&path, raw).unwrap();
            assert_eq!(
                Catalog::from_path(&path).payload()["__meta__"]["source"],
                "bundled"
            );
        }
    }

    #[test]
    fn failed_refresh_preserves_prices_and_respects_backoff() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("rates.json");
        let idx = parse_feed(&serde_json::to_vec(&fixture()).unwrap()).unwrap();
        let mut meta = metadata();
        meta["fetched_at"] = json!("2020-01-01T00:00:00Z");
        publish(&path, &idx, &meta).unwrap();
        let before = fs::read(&path).unwrap();
        let err = refresh_with(&path, |_, _| Err("offline".into())).unwrap_err();
        assert_eq!(err, "offline");
        assert_eq!(fs::read(&path).unwrap(), before);
        let (index, meta) = load(&path);
        assert_eq!(index["o3"].rates.uncached_input, 2.0);
        assert_eq!(meta["error"], "offline");
        assert_eq!(meta["stale"], true);
        refresh_with(&path, |_, _| panic!("retry before backoff expires")).unwrap();

        let blocked = dir.path().join("blocked");
        fs::write(&blocked, b"ordinary file").unwrap();
        let missing = blocked.join("pricing.json");
        assert!(
            refresh_with(&missing, |index, _| {
                *index = idx;
                Ok(())
            })
            .is_err()
        );
        let (memory, meta) = load(&missing);
        assert!(meta["persistence_warning"].is_string());
        assert_eq!(meta["source"], "litellm");
        assert_eq!(memory["o3"].rates.uncached_input, 2.);
    }
}
