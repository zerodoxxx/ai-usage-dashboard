//! Strict provider-aware pricing. Cached rates are only applied to observed model IDs.
//! Never round individual charges: the dashboard rounds the final sums.
use crate::types::{Cost, Time, Tokens};
use chrono::{Datelike, Timelike, Utc};
use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    collections::HashMap,
    path::Path,
    sync::{Arc, LazyLock, Mutex},
};
#[path = "pricing/feed.rs"]
mod feed;
pub use feed::{cache_path, generation, refresh};
#[cfg(test)]
#[path = "pricing/tests.rs"]
mod tests;

pub fn normalize_provider(raw: &str) -> String {
    let p = raw.trim().to_ascii_lowercase();
    match p.as_str() {
        "agy" | "gemini" | "google" => "antigravity".into(),
        "anthropic" | "claude-code" => "claude".into(),
        "openai" | "chatgpt" => "codex".into(),
        "deep-seek" => "deepseek".into(),
        _ => p,
    }
}

pub fn model_provider<'a>(model: &str, fallback: &'a str) -> &'a str {
    let name = model.trim().to_ascii_lowercase();
    for (provider, keys) in [
        ("deepseek", &["deepseek"][..]),
        ("antigravity", &["gemini"][..]),
        ("claude", &["claude", "sonnet", "opus", "haiku"][..]),
        ("codex", &["gpt-", "o1", "o3", "o4"][..]),
    ] {
        if keys.iter().any(|k| name.starts_with(k)) {
            return provider;
        }
    }
    fallback
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize)]
struct Rates {
    uncached_input: f64,
    cached_input: f64,
    output: f64,
    #[serde(skip_serializing_if = "Option::is_none")]
    cache_write: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    cache_creation: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    cache_write_5m: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    cache_write_1h: Option<f64>,
}

fn fast(name: &str) -> bool {
    matches!(
        name,
        "gpt-6.3-astra"
            | "gpt-6.2-astra"
            | "gpt-6.1-terra"
            | "gpt-6-astra"
            | "gpt-6-luna"
            | "gpt-6-sol"
            | "gpt-6.1-sol"
            | "gpt-6.2-sol"
            | "gpt-5.6-sol"
            | "gpt-5.6-terra"
            | "gpt-5.6-luna"
    )
}

pub fn codex_tier_multiplier(model: &str, tier: Option<&str>, at: Option<Time>) -> Option<f64> {
    let model = model.trim().to_ascii_lowercase();
    let m = model.as_str();
    match tier
        .unwrap_or_default()
        .trim()
        .to_ascii_lowercase()
        .as_str()
    {
        "" | "default" | "standard" | "auto" => Some(1.),
        "priority" | "fast" => Some(if m == "gpt-5.5" {
            2.5
        } else if fast(m) {
            2.
        } else {
            1.
        }),
        "ultrafast" if matches!(m, "gpt-6-astra" | "gpt-6.1-sol") => Some(6.),
        "ultrafast" if matches!(m, "gpt-6.2-astra" | "gpt-6.2-sol") => {
            let utc = at.map(|t| t.with_timezone(&Utc)).unwrap_or_else(Utc::now);
            Some(
                if (utc.year(), utc.month(), utc.day(), utc.hour()) < (2027, 3, 1, 8) {
                    3.
                } else {
                    6.
                },
            )
        }
        _ => None,
    }
}

impl Rates {
    fn long(mut self, m: &str, request_size: Option<i64>) -> Self {
        if request_size.unwrap_or_default() > 272_000
            && (fast(m) || matches!(m, "gpt-5.5" | "gpt-5.5-pro" | "gpt-5.4" | "gpt-5.4-pro"))
        {
            self.uncached_input *= 2.;
            self.cached_input *= 2.;
            self.output *= 1.5;
            for val in [
                &mut self.cache_write,
                &mut self.cache_creation,
                &mut self.cache_write_5m,
                &mut self.cache_write_1h,
            ]
            .into_iter()
            .flatten()
            {
                *val *= 2.;
            }
        }
        self
    }
    fn peak_adjusted(self) -> Self {
        let half = |v: f64| feed::round_rate(v * 0.5);
        Self {
            uncached_input: half(self.uncached_input),
            cached_input: half(self.cached_input),
            output: half(self.output),
            cache_write: self.cache_write.map(half),
            cache_creation: self.cache_creation.map(half),
            cache_write_5m: self.cache_write_5m.map(half),
            cache_write_1h: self.cache_write_1h.map(half),
        }
    }
}

#[derive(Debug, Clone, Deserialize, Serialize)]
struct Entry {
    provider: String,
    model: String,
    rates: Rates,
    aliases: Vec<String>,
    off_peak_rates: Option<Rates>,
    #[serde(default)]
    exact_only: bool,
}
impl Entry {
    fn rates_at(&self, at: Option<Time>, size: Option<i64>) -> Rates {
        if let (Some(discount), Some(t)) = (self.off_peak_rates, at) {
            let t = t.with_timezone(&Utc);
            if t.weekday().number_from_monday() > 5 || !matches!(t.hour(),1..=3|6..=9) {
                return discount;
            }
        }
        if self.provider == "codex" {
            self.rates.long(&self.model.to_ascii_lowercase(), size)
        } else {
            self.rates
        }
    }
}
#[derive(Debug, Clone)]
pub struct Price {
    pub provider: String,
    pub canonical: String,
    pub status: String,
    pub cost: Cost,
}
#[derive(Debug, Clone)]
pub struct Tariff {
    pub provider: Arc<str>,
    pub canonical: Arc<str>,
    pub status: Arc<str>,
    pub time_dependent: bool,
    rates: Option<Rates>,
    multiplier: f64,
}
impl Tariff {
    pub fn charge(&self, t: Tokens) -> Cost {
        let Some(r) = self.rates else {
            return Cost::default();
        };
        let input = t.uncached.max(0) as f64 * r.uncached_input;
        let cached = t.cached.max(0);
        let read = cached as f64 * r.cached_input;
        let output = t.output.max(0) as f64 * r.output;
        let w5 = t.w5.max(0);
        let w1 = t.w1.max(0);
        let ordinary = t.writes.max(0).saturating_sub(w5).saturating_sub(w1).max(0);
        let write_rate = r
            .cache_write
            .or(r.cache_creation)
            .unwrap_or(r.uncached_input);
        let create_rate = r
            .cache_creation
            .or(r.cache_write)
            .unwrap_or(r.uncached_input);
        let write = ordinary as f64 * write_rate
            + w5 as f64 * r.cache_write_5m.unwrap_or(write_rate)
            + w1 as f64 * r.cache_write_1h.unwrap_or(create_rate);
        let replacement =
            (cached as f64 + ordinary as f64 + w5 as f64 + w1 as f64) * r.uncached_input;
        let usd = |n: f64| n / 1e6 * self.multiplier;
        Cost {
            usd: usd(input + read + write + output),
            baseline: usd(input + replacement + output),
            savings: usd(replacement - read - write),
            split: [usd(read), usd(write), usd(input), usd(output)],
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Catalog(Arc<Mutex<Inner>>);
type Matches = HashMap<String, HashMap<String, Result<usize, &'static str>>>;

#[derive(Debug, Serialize, Deserialize)]
struct Inner {
    entries: Vec<Entry>,
    index: HashMap<String, feed::RateRow>,
    meta: Value,
    // Once an observed name has been applied, later lookups need no regex matching.
    #[serde(skip)]
    memo: Matches,
    #[serde(skip)]
    quotes: Matches,
    #[serde(skip)]
    feed_digest: std::sync::OnceLock<[u8; 32]>,
}

fn version(name: &str) -> Option<&str> {
    static GPT: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"gpt[-\s]?(\d+(?:\.\d+)*)").unwrap());
    GPT.captures(name)?.get(1).map(|m| m.as_str())
}
fn split<'a>(provider: &str, raw: &'a str) -> (String, &'a str) {
    let mut p = normalize_provider(provider);
    let raw = raw.trim();
    for sep in ['/', ':'] {
        if let Some((prefix, model)) = raw.split_once(sep) {
            let prefix = normalize_provider(prefix);
            if matches!(
                prefix.as_str(),
                "claude" | "codex" | "antigravity" | "deepseek"
            ) {
                if p.is_empty() {
                    p = prefix;
                }
                return (p, model.trim());
            }
        }
    }
    (p, raw)
}
impl Inner {
    fn find(&self, p: &str, raw: &str) -> Result<(usize, bool), &'static str> {
        let name = raw.trim().to_lowercase();
        if name.is_empty() {
            return Err("unknown");
        }
        let requested = version(&name);
        let mut best = 0;
        let mut found = Err("unknown");
        for (idx, e) in self.entries.iter().enumerate() {
            if !p.is_empty() && p != e.provider {
                continue;
            }
            let canonical = e.model.to_ascii_lowercase();
            let weight = if canonical == name {
                usize::MAX
            } else if e.aliases.iter().any(|k| k.eq_ignore_ascii_case(&name)) {
                usize::MAX - 1
            } else if e.exact_only
                || requested
                    .zip(version(&canonical))
                    .is_some_and(|(a, b)| a != b)
            {
                continue;
            } else {
                std::iter::once(&canonical)
                    .chain(e.aliases.iter())
                    .filter(|k| name.contains(*k))
                    .map(|k| k.len())
                    .max()
                    .unwrap_or_default()
            };
            if weight == 0 || weight < best {
                continue;
            }
            found = if weight == best {
                Err("ambiguous")
            } else {
                Ok((idx, weight >= usize::MAX - 1))
            };
            best = weight;
        }
        found
    }
    // Simulated routes must never add an unobserved model to the catalog.
    fn resolve(&mut self, provider: &str, raw: &str) -> Result<usize, &'static str> {
        if let Some(&v) = self.quotes.get(provider).and_then(|models| models.get(raw)) {
            return v;
        }
        let (p, m) = split(provider, raw);
        let result = self.find(&p, m).map(|v| v.0);
        if self.quotes.len() < 32 && raw.len() <= 512 && provider.len() <= 64 {
            let cache = self.quotes.entry(provider.to_string()).or_default();
            if cache.len() < 1024 {
                cache.insert(raw.to_string(), result);
            }
        }
        result
    }
    fn observe(&mut self, provider: &str, raw: &str) -> Result<usize, &'static str> {
        if let Some(&hit) = self.memo.get(provider).and_then(|m| m.get(raw)) {
            return hit;
        }
        let (p, model) = split(provider, raw);
        let matched = self.find(&p, model);
        let mut result = matched.map(|m| m.0);
        if !self.index.is_empty()
            && !matches!(
                raw.trim().to_ascii_lowercase().as_str(),
                "" | "mixed" | "unknown"
            )
        {
            let hit = feed::lookup(&self.index, raw);
            let existing = matched.ok().filter(|&(idx, strict)| {
                let name = &self.entries[idx].model;
                name.eq_ignore_ascii_case(raw.trim())
                    || match hit {
                        Some((key, _)) => {
                            feed::lookup(&self.index, name).is_some_and(|other| other.0 == key)
                        }
                        None => strict,
                    }
            });
            let source = hit.or_else(|| {
                existing.and_then(|(i, _)| feed::lookup(&self.index, &self.entries[i].model))
            });
            if let Some((key, source)) = source {
                let mut entry = if let Some((idx, _)) = existing {
                    self.entries[idx].clone()
                } else {
                    let provider = if p.is_empty() {
                        source.provider().to_string()
                    } else {
                        p
                    };
                    Entry {
                        provider,
                        model: model.to_string(),
                        rates: source.rates,
                        off_peak_rates: None,
                        aliases: if raw != model {
                            vec![raw.to_ascii_lowercase()]
                        } else {
                            vec![]
                        },
                        exact_only: true,
                    }
                };
                entry.rates = source.for_provider(&entry.provider);
                entry.off_peak_rates =
                    (entry.provider == "deepseek").then(|| entry.rates.peak_adjusted());
                self.meta["models"][raw.trim()] =
                    json!({"litellm_key":key,"canonical_model":entry.model});
                let idx = if let Some(i) = self.entries.iter().position(|e| {
                    e.provider == entry.provider && e.model.eq_ignore_ascii_case(&entry.model)
                }) {
                    self.entries[i] = entry;
                    i
                } else {
                    self.entries.push(entry);
                    self.entries.len() - 1
                };
                self.quotes.clear();
                result = Ok(idx);
            }
        }
        if self.memo.len() < 32 {
            let by_name = self.memo.entry(provider.to_string()).or_default();
            if by_name.len() < 1024 {
                by_name.insert(raw.to_string(), result);
            }
        }
        result
    }
}
impl Catalog {
    /// Disk metadata alone cannot identify downloaded rates when a feed
    /// refresh succeeded but could not be persisted.
    #[cfg(any(target_os = "macos", target_os = "linux"))]
    pub(crate) fn feed_digest(&self) -> [u8; 32] {
        use sha2::{Digest, Sha256};
        let db = self.0.lock().unwrap();
        *db.feed_digest.get_or_init(|| {
            let ordered: std::collections::BTreeMap<_, _> = db.index.iter().collect();
            let mut digest = Sha256::new();
            serde_json::to_writer(&mut digest, &ordered).expect("validated feed");
            digest.finalize().into()
        })
    }
    pub(crate) fn same_catalog(&self, other: &Self) -> bool {
        Arc::ptr_eq(&self.0, &other.0)
    }
    pub(crate) fn observed(&self) -> Vec<(String, String)> {
        let db = self.0.lock().unwrap();
        db.memo
            .iter()
            .flat_map(|(provider, names)| {
                names
                    .keys()
                    .map(move |name| (provider.clone(), name.clone()))
            })
            .collect()
    }
    pub fn load() -> Self {
        Self::from_path(&cache_path())
    }
    pub fn from_path(path: &Path) -> Self {
        let (index, meta) = feed::load(path);
        Self::create(index, meta)
    }
    pub fn bundled() -> Self {
        Self::create(HashMap::new(), feed::metadata())
    }
    fn create(index: HashMap<String, feed::RateRow>, meta: Value) -> Self {
        // Canonical model names, pricing rates and aliases from src/pricing.py::_build_catalog.
        let entries = serde_json::from_str(include_str!("pricing/bundled.json"))
            .expect("valid bundled pricing");
        Self(Arc::new(Mutex::new(Inner {
            entries,
            index,
            meta,
            memo: HashMap::new(),
            quotes: HashMap::new(),
            feed_digest: Default::default(),
        })))
    }
    pub fn observe(&self, provider: &str, model: &str) {
        let _ = self.0.lock().unwrap().observe(provider, model);
    }
    pub fn has_feed(&self) -> bool {
        !self.0.lock().unwrap().index.is_empty()
    }

    pub fn models(&self) -> Vec<(String, String)> {
        self.0
            .lock()
            .unwrap()
            .entries
            .iter()
            .map(|e| (e.provider.clone(), e.model.clone()))
            .collect()
    }
    pub fn has_off_peak(&self, provider: &str, model: &str) -> bool {
        let mut db = self.0.lock().unwrap();
        db.resolve(provider, model)
            .is_ok_and(|i| db.entries[i].off_peak_rates.is_some())
    }
    pub fn adjusted_rates(
        &self,
        provider: &str,
        model: &str,
        size: Option<i64>,
        at: Option<Time>,
    ) -> Option<Value> {
        let mut db = self.0.lock().unwrap();
        let i = db.resolve(provider, model).ok()?;
        Some(json!(db.entries[i].rates_at(at, size)))
    }
    pub fn rates(&self, provider: &str, model: &str) -> Option<Value> {
        self.adjusted_rates(provider, model, None, None)
    }
    pub fn tariff(
        &self,
        provider: &str,
        model: &str,
        tier: Option<&str>,
        size: Option<i64>,
        at: Option<Time>,
    ) -> Tariff {
        let mut db = self.0.lock().unwrap();
        let observed = db.observe(provider, model);
        Self::tariff_for(&db, observed, provider, model, tier, size, at)
    }

    fn tariff_for(
        db: &Inner,
        resolved: Result<usize, &'static str>,
        provider: &str,
        model: &str,
        tier: Option<&str>,
        size: Option<i64>,
        at: Option<Time>,
    ) -> Tariff {
        let idx = match resolved {
            Ok(i) => i,
            Err(status) => {
                return Tariff {
                    provider: split(provider, model).0.into(),
                    canonical: model.trim().into(),
                    status: status.into(),
                    time_dependent: false,
                    rates: None,
                    multiplier: 1.,
                };
            }
        };
        let e = &db.entries[idx];
        let service = tier.unwrap_or_default().trim().to_ascii_lowercase();
        // Aliases scope model resolution, but only Codex capture applies its service tiers.
        let codex = provider.trim().eq_ignore_ascii_case("codex");
        let size = if codex { size } else { None };
        let factor = if !codex {
            Some(1.)
        } else if size.unwrap_or_default() > 272000
            && matches!(e.model.as_str(), "gpt-5.4" | "gpt-5.5")
            && matches!(service.as_str(), "fast" | "priority")
        {
            None
        } else {
            codex_tier_multiplier(&e.model, tier, at)
        };
        Tariff {
            provider: e.provider.as_str().into(),
            canonical: e.model.as_str().into(),
            status: if factor.is_some() {
                "known"
            } else {
                "unpriced"
            }
            .into(),
            time_dependent: e.off_peak_rates.is_some() || service == "ultrafast",
            rates: factor.map(|_| e.rates_at(at, size)),
            multiplier: factor.unwrap_or(1.),
        }
    }
    pub fn price(
        &self,
        provider: &str,
        model: &str,
        tier: Option<&str>,
        request_size: Option<i64>,
        at: Option<Time>,
        tokens: Tokens,
    ) -> Price {
        let t = self.tariff(provider, model, tier, request_size, at);
        Self::evaluate(t, tokens)
    }
    pub fn quote(
        &self,
        provider: &str,
        model: &str,
        tier: Option<&str>,
        request_size: Option<i64>,
        at: Option<Time>,
        tokens: Tokens,
    ) -> Price {
        let t = self.quote_tariff(provider, model, tier, request_size, at);
        Self::evaluate(t, tokens)
    }
    pub fn quote_tariff(
        &self,
        provider: &str,
        model: &str,
        tier: Option<&str>,
        size: Option<i64>,
        at: Option<Time>,
    ) -> Tariff {
        let mut db = self.0.lock().unwrap();
        let idx = db.resolve(provider, model);
        Self::tariff_for(&db, idx, provider, model, tier, size, at)
    }
    fn evaluate(t: Tariff, tokens: Tokens) -> Price {
        Price {
            provider: t.provider.to_string(),
            canonical: t.canonical.to_string(),
            status: t.status.to_string(),
            cost: t.charge(tokens),
        }
    }
    pub fn payload(&self) -> Value {
        let db = self.0.lock().unwrap();
        let mut out = json!({});
        for e in &db.entries {
            out[&e.model] = json!(e.rates);
        }
        for name in ["codex-auto-review", "gpt-reserve"] {
            if out.get(name).is_none() {
                out[name] = out["gpt-5.6-luna"].clone();
            }
        }
        out["__meta__"] = db.meta.clone();
        out
    }
}
