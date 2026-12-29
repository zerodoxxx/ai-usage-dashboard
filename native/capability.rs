//! Capability evidence bundled with the dashboard and its scoring policy.
use crate::types::Params;
use chrono::NaiveDate;
use regex::Regex;
use serde::de::{self, DeserializeSeed, MapAccess, SeqAccess, Visitor};
use serde_json::{Map, Value, json};
use std::{
    collections::HashMap,
    fmt,
    fs::{self, OpenOptions},
    io::Read,
    path::Path,
    sync::OnceLock,
};

const EFFORTS: [&str; 6] = ["low", "medium", "high", "xhigh", "max", "non-reasoning"];
const VERSION_KEYS: [(&str, &str); 3] = [
    ("intelligence", "5.0.2"),
    ("frontiercode", "2.0"),
    ("terminalbench", "4.1"),
];

fn provider(p: &str) -> Option<&'static str> {
    match p.to_ascii_lowercase().as_str() {
        "claude" | "claude-code" | "anthropic" => Some("claude"),
        "codex" | "openai" | "chatgpt" => Some("codex"),
        "antigravity" | "agy" | "gemini" | "google" => Some("antigravity"),
        _ => None,
    }
}

fn identity(model: &str) -> String {
    model
        .to_lowercase()
        .split(|c: char| !c.is_ascii_alphanumeric())
        .filter(|s| !s.is_empty())
        .collect::<Vec<_>>()
        .join(" ")
}

fn claude_regex() -> &'static Regex {
    static REGEX: OnceLock<Regex> = OnceLock::new();
    REGEX.get_or_init(|| {
        Regex::new(r"^(?:claude )?(opus|sonnet|haiku) (\d{1,2}(?: \d{1,2})?)(?: (latest|\d{8}))?$")
            .unwrap()
    })
}
fn claude_reverse_regex() -> &'static Regex {
    static REGEX: OnceLock<Regex> = OnceLock::new();
    REGEX.get_or_init(|| {
        Regex::new(r"^claude (\d{1,2}(?: \d{1,2})?) (opus|sonnet|haiku)(?: (latest|\d{8}))?$")
            .unwrap()
    })
}

fn model_identity(provider: &str, model: &str, strict: bool) -> Result<String, ()> {
    let value = identity(model);
    if provider == "claude" {
        let matched = claude_regex()
            .captures(&value)
            .map(|c| {
                (
                    c[1].to_owned(),
                    c[2].to_owned(),
                    c.get(3).map(|m| m.as_str().to_owned()),
                )
            })
            .or_else(|| {
                claude_reverse_regex().captures(&value).map(|c| {
                    (
                        c[2].to_owned(),
                        c[1].to_owned(),
                        c.get(3).map(|m| m.as_str().to_owned()),
                    )
                })
            });
        if let Some((family, version, suffix)) = matched {
            if let Some(suffix) = suffix {
                if suffix != "latest" && NaiveDate::parse_from_str(&suffix, "%Y%m%d").is_err() {
                    return if strict { Err(()) } else { Ok(value) };
                }
            }
            return Ok(format!("claude {family} {version}"));
        }
    }
    Ok(value)
}

fn explicit_generation(provider: &str, name: &str) -> bool {
    if name.chars().any(|c| c.is_ascii_alphabetic())
        && name
            .split_whitespace()
            .any(|word| word.chars().all(|c| c.is_ascii_digit()))
    {
        return true;
    }
    static COMPACT: OnceLock<Regex> = OnceLock::new();
    provider == "codex"
        && COMPACT
            .get_or_init(|| Regex::new(r"^(?:gpt \d+o|o\d+)(?: |$)").unwrap())
            .is_match(name)
}

pub fn default_effort(model: &str) -> &'static str {
    static SUFFIX: OnceLock<Regex> = OnceLock::new();
    static ASTRA: OnceLock<Regex> = OnceLock::new();
    let stripped = SUFFIX.get_or_init(|| Regex::new(r"(?i)\s*\(\s*(?:low|medium|high|xhigh|max|non-reasoning)\s*(?:,\s*default fallback\s*)?\)\s*$").unwrap()).replace(model, "");
    let name = identity(&stripped);
    if ASTRA
        .get_or_init(|| Regex::new(r"^(?:gemini(?: \d+)* neon|gpt(?: \d+)* astra)$").unwrap())
        .is_match(&name)
    {
        "medium"
    } else {
        "high"
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct Evidence {
    pub provider: String,
    pub model: String,
    pub effort: String,
    pub intelligence: f64,
    pub frontiercode: f64,
    pub terminalbench: f64,
    pub cost_per_task: f64,
}
#[derive(Clone, Debug)]
pub struct Snapshot {
    pub reason: Option<String>,
    pub provenance: Value,
    rows: HashMap<(String, String, String), Evidence>,
    ordered: Vec<Evidence>,
}
impl Default for Snapshot {
    fn default() -> Self {
        Self {
            reason: None,
            provenance: json!({}),
            rows: HashMap::new(),
            ordered: Vec::new(),
        }
    }
}
impl Snapshot {
    fn failed(reason: &str) -> Self {
        Self {
            reason: Some(reason.into()),
            ..Self::default()
        }
    }
    /// Embedded so deployment does not depend on a path or a user's HOME directory.
    pub fn load() -> Self {
        Self::parse(include_str!("../src/data/capabilities.json"))
    }
    pub fn load_path(path: &Path) -> Self {
        let Ok(meta) = fs::symlink_metadata(path) else {
            return Self::failed("snapshot_unavailable");
        };
        if !meta.file_type().is_file() {
            return Self::failed("snapshot_invalid");
        }
        let mut opts = OpenOptions::new();
        opts.read(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            #[cfg(any(target_os = "macos", target_os = "ios"))]
            const NOFOLLOW: i32 = 0x100;
            #[cfg(any(target_os = "linux", target_os = "android"))]
            const NOFOLLOW: i32 = 0x20000;
            #[cfg(any(
                target_os = "macos",
                target_os = "ios",
                target_os = "linux",
                target_os = "android"
            ))]
            opts.custom_flags(NOFOLLOW);
        }
        let Ok(mut file) = opts.open(path) else {
            return Self::failed("snapshot_unavailable");
        };
        if !file.metadata().is_ok_and(|v| v.file_type().is_file()) {
            return Self::failed("snapshot_invalid");
        }
        let mut source = String::new();
        if file.read_to_string(&mut source).is_err() {
            return Self::failed("snapshot_invalid");
        }
        Self::parse(&source)
    }
    pub fn parse(source: &str) -> Self {
        let mut deserializer = serde_json::Deserializer::from_str(source);
        let data = match UniqueValue.deserialize(&mut deserializer) {
            Ok(value) => value,
            Err(e) => {
                return Self::failed(if e.to_string().contains("duplicate capability key") {
                    "snapshot_ambiguous"
                } else {
                    "snapshot_invalid"
                });
            }
        };
        if deserializer.end().is_err() {
            return Self::failed("snapshot_invalid");
        }
        Self::parse_value(data).unwrap_or_else(|reason| Self::failed(reason))
    }
    fn parse_value(data: Value) -> Result<Self, &'static str> {
        let date = data
            .get("date")
            .and_then(Value::as_str)
            .ok_or("snapshot_invalid")?;
        let parsed = NaiveDate::parse_from_str(date, "%Y-%m-%d").map_err(|_| "snapshot_invalid")?;
        if parsed.format("%Y-%m-%d").to_string() != date {
            return Err("snapshot_invalid");
        }
        let source = data
            .get("source")
            .and_then(Value::as_str)
            .filter(|s| !s.trim().is_empty())
            .ok_or("snapshot_invalid")?;
        let versions = data
            .get("versions")
            .and_then(Value::as_object)
            .ok_or("snapshot_invalid")?;
        // Validate all three fields before deciding that a complete snapshot has
        // an incompatible suite version.
        for (key, _) in VERSION_KEYS {
            versions
                .get(key)
                .and_then(Value::as_str)
                .filter(|v| !v.is_empty())
                .ok_or("snapshot_invalid")?;
        }
        for (key, expected) in VERSION_KEYS {
            let value = versions[key].as_str().unwrap();
            if value != expected {
                return Err("version_mismatch");
            }
        }
        if data.get("units").and_then(Value::as_str) != Some("percentage_points") {
            return Err("snapshot_invalid");
        }
        let rows = data
            .get("rows")
            .and_then(Value::as_array)
            .filter(|v| !v.is_empty())
            .ok_or("snapshot_invalid")?;
        let mut snapshot = Self {
            provenance: json!({"date":date,"source":source,"versions":VERSION_KEYS.iter().map(|(k,_)|((*k).to_owned(),versions[*k].clone())).collect::<Map<String,Value>>() }),
            ..Self::default()
        };
        for row in rows {
            let provider = provider(
                row.get("provider")
                    .and_then(Value::as_str)
                    .filter(|s| !s.trim().is_empty())
                    .ok_or("snapshot_invalid")?,
            )
            .ok_or("snapshot_invalid")?;
            let model = row
                .get("model")
                .and_then(Value::as_str)
                .filter(|s| !s.trim().is_empty())
                .ok_or("snapshot_invalid")?;
            let effort = row
                .get("effort")
                .and_then(Value::as_str)
                .filter(|s| !s.trim().is_empty())
                .ok_or("snapshot_invalid")?
                .to_lowercase();
            let ident = model_identity(provider, model, true).map_err(|_| "snapshot_invalid")?;
            if !EFFORTS.contains(&effort.as_str()) || !explicit_generation(provider, &ident) {
                return Err("snapshot_invalid");
            }
            let number = |key, score| -> Result<f64, &'static str> {
                let n = row
                    .get(key)
                    .and_then(Value::as_f64)
                    .filter(|v| v.is_finite())
                    .ok_or("snapshot_invalid")?;
                if (score && !(0.0..=100.0).contains(&n)) || (!score && n <= 0.0) {
                    return Err("snapshot_invalid");
                }
                Ok(n)
            };
            let entry = Evidence {
                provider: provider.into(),
                model: model.into(),
                effort: effort.clone(),
                intelligence: number("intelligence", true)?,
                frontiercode: number("frontiercode", true)?,
                terminalbench: number("terminalbench", true)?,
                cost_per_task: number("cost_per_task", false)?,
            };
            let key = (provider.into(), ident, effort);
            if snapshot.rows.insert(key, entry.clone()).is_some() {
                return Err("snapshot_ambiguous");
            }
            snapshot.ordered.push(entry);
        }
        Ok(snapshot)
    }
    pub fn lookup(&self, p: &str, model: &str, effort: &str) -> Option<&Evidence> {
        let p = provider(p)?;
        let key = (
            p.to_string(),
            model_identity(p, model, false).ok()?,
            effort.to_lowercase(),
        );
        self.rows.get(&key)
    }
    pub fn efforts(&self, p: &str, model: &str) -> Vec<&'static str> {
        EFFORTS
            .into_iter()
            .filter(|effort| self.lookup(p, model, effort).is_some())
            .collect()
    }
    pub fn task_cost_rows(&self) -> Vec<Value> {
        self.ordered.iter().map(|e|json!({"name":format!("{} ({})",e.model,e.effort),"cost_per_task":e.cost_per_task})).collect()
    }
}

// serde_json's ordinary map silently accepts duplicate keys. Reject those at every depth.
struct UniqueValue;
impl<'de> DeserializeSeed<'de> for UniqueValue {
    type Value = Value;
    fn deserialize<D: de::Deserializer<'de>>(self, d: D) -> Result<Value, D::Error> {
        d.deserialize_any(UniqueVisitor)
    }
}
struct UniqueVisitor;
impl<'de> Visitor<'de> for UniqueVisitor {
    type Value = Value;
    fn expecting(&self, f: &mut fmt::Formatter) -> fmt::Result {
        f.write_str("JSON value")
    }
    fn visit_bool<E: de::Error>(self, v: bool) -> Result<Value, E> {
        Ok(json!(v))
    }
    fn visit_i64<E: de::Error>(self, v: i64) -> Result<Value, E> {
        Ok(json!(v))
    }
    fn visit_u64<E: de::Error>(self, v: u64) -> Result<Value, E> {
        Ok(json!(v))
    }
    fn visit_f64<E: de::Error>(self, v: f64) -> Result<Value, E> {
        Ok(json!(v))
    }
    fn visit_str<E: de::Error>(self, v: &str) -> Result<Value, E> {
        Ok(json!(v))
    }
    fn visit_string<E: de::Error>(self, v: String) -> Result<Value, E> {
        Ok(json!(v))
    }
    fn visit_none<E: de::Error>(self) -> Result<Value, E> {
        Ok(Value::Null)
    }
    fn visit_unit<E: de::Error>(self) -> Result<Value, E> {
        Ok(Value::Null)
    }
    fn visit_some<D: de::Deserializer<'de>>(self, d: D) -> Result<Value, D::Error> {
        UniqueValue.deserialize(d)
    }
    fn visit_seq<A: SeqAccess<'de>>(self, mut s: A) -> Result<Value, A::Error> {
        let mut v = Vec::new();
        while let Some(x) = s.next_element_seed(UniqueValue)? {
            v.push(x)
        }
        Ok(Value::Array(v))
    }
    fn visit_map<A: MapAccess<'de>>(self, mut a: A) -> Result<Value, A::Error> {
        let mut m = Map::new();
        while let Some(k) = a.next_key::<String>()? {
            if m.contains_key(&k) {
                return Err(de::Error::custom("duplicate capability key"));
            }
            let v = a.next_value_seed(UniqueValue)?;
            m.insert(k, v);
        }
        Ok(Value::Object(m))
    }
}

fn round_score(v: f64) -> f64 {
    ((v * 1e9).floor()
        + if v * 1e9 - (v * 1e9).floor() >= 0.5 {
            1.0
        } else {
            0.0
        })
        / 1e9
}
pub fn score(source: &Evidence, destination: &Evidence, baseline: f64, weight: f64) -> Value {
    let intelligence = round_score((source.intelligence - destination.intelligence).max(0.0));
    let frontier = round_score((source.frontiercode - destination.frontiercode).max(0.0));
    let terminal = round_score((source.terminalbench - destination.terminalbench).max(0.0));
    let gap = round_score(weight * frontier + (1.0 - weight) * terminal);
    let ic = (1.0 - (intelligence / 6.0).powi(2)).max(0.0);
    let mut cc = ((10.0 - gap) / 7.0).clamp(0.0, 1.0);
    let worst = frontier.max(terminal);
    if worst >= 15.0 {
        cc = 0.0
    } else if worst >= 10.0 {
        cc = cc.min(0.4)
    }
    let final_credit = ic.min(cc);
    let status = if intelligence >= 6.0 || gap >= 10.0 || worst >= 15.0 {
        "downgrade"
    } else if intelligence <= 5.0 && gap <= 5.0 && worst < 10.0 {
        "comparable"
    } else {
        "trade_off"
    };
    let limiting = if (ic - cc).abs() <= 1e-9 {
        "both"
    } else if ic < cc {
        "intelligence"
    } else {
        "coding"
    };
    let mut caveats = Vec::new();
    if frontier >= 5.0 {
        caveats.push("FrontierCode loss is at least 5 percentage points.")
    }
    if terminal >= 5.0 {
        caveats.push("Terminal-Bench loss is at least 5 percentage points.")
    }
    let estimated = baseline * (destination.cost_per_task / source.cost_per_task);
    json!({"status":status,"baseline_cost_usd":baseline,"estimated_cost_usd":estimated,"estimated_cost_change":estimated-baseline,
        "credited_savings_usd":(baseline-estimated).max(0.0)*final_credit,"intelligence_loss":intelligence,
        "frontiercode_loss":frontier,"terminalbench_loss":terminal,"coding_gap":gap,"intelligence_credit":ic,
        "coding_credit":cc,"final_credit":final_credit,"limiting_factor":limiting,"caveats":caveats})
}

pub struct Assessment<'a> {
    pub source_provider: &'a str,
    pub source_model: &'a str,
    pub destination_provider: &'a str,
    pub destination_model: &'a str,
    pub raw_models: &'a [(String, String)],
    pub baseline: f64,
    pub baseline_known: bool,
    pub reasons: &'a [String],
    pub routed: bool,
    pub excluded: bool,
}
pub fn assess_with(snapshot: &Snapshot, params: &Params, input: &Assessment<'_>) -> Value {
    let sd = default_effort(input.source_model);
    let dd = default_effort(input.destination_model);
    let se = params
        .get("source_effort")
        .map(String::as_str)
        .filter(|s| !s.is_empty())
        .unwrap_or(sd);
    let de = params
        .get("destination_effort")
        .map(String::as_str)
        .filter(|s| !s.is_empty())
        .unwrap_or(dd);
    let weight = params
        .get("frontiercode_weight")
        .and_then(|n| n.parse::<f64>().ok())
        .unwrap_or(60.0)
        / 100.0;
    let source = snapshot.lookup(input.source_provider, input.source_model, se);
    let destination = snapshot.lookup(input.destination_provider, input.destination_model, de);
    let same = source
        .zip(destination)
        .is_some_and(|(s, d)| s.provider == d.provider && s.model == d.model && se == de);
    let mut result = json!({"status":"unassessed","reason":null,"credited_savings_usd":null,
        "inputs":{"source_effort":se,"destination_effort":de,"frontiercode_weight":(weight*100.0).round_ties_even() as i64,"source_override":se!=sd,"destination_override":de!=dd,"identity":same},
        "provenance":snapshot.provenance,"coverage":{"partial":input.excluded,"excluded":input.excluded,"routed":input.routed}});
    let reason = if let Some(reason) = snapshot.reason.as_deref() {
        Some(reason)
    } else if !input.routed {
        Some(if input.excluded && !input.reasons.is_empty() {
            &input.reasons[0]
        } else {
            "no_matching_usage"
        })
    } else if source.is_none() {
        Some("source_evidence_unavailable")
    } else if destination.is_none() {
        Some("destination_evidence_unavailable")
    } else if input.raw_models.iter().any(|(p, m)| {
        snapshot.lookup(p, m, se).is_none_or(|e| {
            e.provider != source.unwrap().provider || e.model != source.unwrap().model
        })
    }) {
        Some("source_identity_unavailable")
    } else if !input.baseline_known {
        Some("source_price_unavailable")
    } else {
        None
    };
    if let Some(reason) = reason {
        result["reason"] = json!(reason)
    } else if let Some(fields) = score(
        source.unwrap(),
        destination.unwrap(),
        input.baseline,
        weight,
    )
    .as_object()
    {
        result.as_object_mut().unwrap().extend(fields.clone());
    }
    result
}

pub fn assess(
    params: &Params,
    source_provider: &str,
    source_model: &str,
    destination_provider: &str,
    destination_model: &str,
    raw_models: &[(String, String)],
    baseline: f64,
    baseline_known: bool,
    reasons: &[String],
    routed: bool,
    excluded: bool,
) -> Value {
    assess_with(
        &Snapshot::load(),
        params,
        &Assessment {
            source_provider,
            source_model,
            destination_provider,
            destination_model,
            raw_models,
            baseline,
            baseline_known,
            reasons,
            routed,
            excluded,
        },
    )
}
pub fn metadata() -> Value {
    let s = Snapshot::load();
    json!({"status":s.reason.as_deref().unwrap_or("local"),"version":s.provenance.pointer("/versions/intelligence"),"fetched_at":null})
}
pub fn decorate(options: &mut Value) {
    let s = Snapshot::load();
    options["capability_reason"] = json!(s.reason);
    for group in ["source_models", "destination_models"] {
        if let Some(models) = options.get_mut(group).and_then(Value::as_array_mut) {
            for model in models {
                let name = model
                    .get("canonical_model")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_owned();
                let p = model
                    .get("provider")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_owned();
                model["available_efforts"] = json!(s.efforts(&p, &name));
                model["default_effort"] = json!(default_effort(&name));
            }
        }
    }
}

#[cfg(test)]
#[path = "capability/tests.rs"]
mod tests;
