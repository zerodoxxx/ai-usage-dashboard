//! Routing works on the same filtered, unrounded events used by the dashboard.
//! The API exposes only model aggregates. Session identities never leave this module.
use crate::{
    aa, capability, groups,
    pricing::{self, Catalog},
    types::*,
};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};

mod scenario;
use scenario::simulate;
#[cfg(test)]
mod tests;

const SCENARIO: [&str; 8] = [
    "source_model",
    "destination_model",
    "role",
    "source_provider",
    "destination_provider",
    "source_effort",
    "destination_effort",
    "frontiercode_weight",
];

fn enabled(p: &Params) -> bool {
    p.get("capability").is_some_and(|v| {
        matches!(
            v.to_ascii_lowercase().as_str(),
            "true" | "yes" | "on" | "1" | "t" | "y"
        )
    })
}

pub fn validate(p: &Params) -> Result<(), String> {
    if enabled(p) {
        let mut unexpected: Vec<_> = p
            .keys()
            .map(String::as_str)
            .filter(|k| {
                !SCENARIO.contains(k)
                    && !["tool", "time_range", "start", "end", "capability"].contains(k)
            })
            .collect();
        unexpected.sort_unstable();
        if !unexpected.is_empty() {
            return Err(format!(
                "Unsupported query parameters: {}.",
                unexpected.join(", ")
            ));
        }
    } else if SCENARIO[5..].iter().any(|k| p.contains_key(*k)) {
        return Err("Effort and weight parameters require capability=true.".into());
    }
    if let Some(role) = p.get("role") {
        if !matches!(role.as_str(), "all" | "driver" | "subagent") {
            return Err(format!(
                "Unsupported role: '{role}'. Expected one of: all, driver, subagent."
            ));
        }
    }
    if SCENARIO.iter().any(|k| p.contains_key(*k)) {
        if ["source_model", "destination_model"]
            .iter()
            .any(|k| p.get(*k).is_none_or(|s| s.trim().is_empty()))
        {
            return Err("Scenario simulation requires non-empty 'source_model' and 'destination_model' parameters.".into());
        }
        for k in ["source_provider", "destination_provider"] {
            if p.get(k).is_some_and(|v| v.trim().is_empty()) {
                return Err(format!(
                    "Query parameter '{k}' must not be empty when provided."
                ));
            }
        }
    }
    Ok(())
}

type SessionKey = (String, String);
type Parents = HashMap<SessionKey, SessionKey>;

fn classify(s: &Session, parents: Option<&Parents>) -> &'static str {
    let Some(parents) = parents else {
        return "unknown";
    };
    let (Some(tool), Some(id)) = (s.row["tool"].as_str(), s.row["id"].as_str()) else {
        return "unknown";
    };
    if id.trim().is_empty() || !matches!(tool, "codex" | "antigravity" | "claude-code") {
        return "unknown";
    }
    let key = (tool.to_owned(), id.to_owned());
    let Some(mut parent) = parents.get(&key) else {
        return "driver";
    };
    // Never attribute savings to a cycle or to a session descending from a cycle.
    let mut seen = HashSet::new();
    loop {
        if !seen.insert(parent) {
            return "unknown";
        }
        let Some(next) = parents.get(parent) else {
            return "subagent";
        };
        parent = next;
    }
}

/// Resolve the optional benchmark in the long-lived HTTP process. Capability
/// options use the bundled snapshot and require no lookup. Capability scenarios
/// may read a cached legacy catalog but must never schedule a network refresh.
pub(crate) fn benchmark(p: &Params) -> Option<aa::Catalog> {
    let capable = enabled(p);
    if capable && !p.contains_key("source_model") {
        None
    } else if capable {
        Some(aa::get_cached_catalog())
    } else {
        Some(aa::get_catalog())
    }
}

pub fn query(p: &Params, sessions: &[Session], catalog: &Catalog) -> Result<Value, String> {
    validate(p)?;
    query_with_benchmark(p, sessions, catalog, benchmark(p))
}

pub(crate) fn query_with_benchmark(
    p: &Params,
    sessions: &[Session],
    catalog: &Catalog,
    benchmark: Option<aa::Catalog>,
) -> Result<Value, String> {
    validate(p)?;
    let links = if sessions.is_empty() {
        Parents::new()
    } else {
        groups::parents()
    };
    let parents = Some(&links);
    let roles: Vec<_> = sessions.iter().map(|s| classify(s, parents)).collect();
    let capable = enabled(p);
    let scenario = p.contains_key("source_model");
    let mut metadata = if capable {
        capability::metadata()
    } else {
        Value::Null
    };
    let mut legacy = None;
    let mut rows = Vec::new();
    if !capable || scenario {
        let data = benchmark.ok_or("Missing benchmark catalog")?;
        let info =
            json!({"status":data.status,"version":data.version,"fetched_at":data.fetched_at});
        if capable {
            legacy = Some(info)
        } else {
            metadata = info
        }
        rows = data.rows;
    }
    let mut payload = if scenario {
        simulate(p, sessions, &roles, parents.is_some(), catalog, &rows)
    } else {
        let mut values = options(sessions, &roles, catalog);
        if capable {
            capability::decorate(&mut values)
        }
        values
    };
    if payload["ok"] != false {
        payload["benchmark"] = metadata;
        if let Some(info) = legacy {
            payload["legacy_benchmark"] = info;
        }
    }
    Ok(payload)
}

#[derive(Default)]
struct Observed<'a> {
    tokens: i64,
    calls: i64,
    roles: BTreeSet<&'a str>,
}

fn options(sessions: &[Session], roles: &[&str], cat: &Catalog) -> Value {
    let mut models: BTreeMap<(&str, &str), Observed> = BTreeMap::new();
    for (s, role) in sessions.iter().zip(roles) {
        for e in &s.events {
            let name = if e.canonical.is_empty() {
                &e.model
            } else {
                &e.canonical
            };
            let bucket = models.entry((&e.provider, name)).or_default();
            bucket.tokens += e.tokens.total();
            bucket.calls += e.calls;
            if *role != "unknown" {
                bucket.roles.insert(role);
            }
        }
    }
    let mut sources = Vec::new();
    let mut destinations = Vec::new();
    for ((provider, canonical), row) in models {
        let key = format!(
            "{}|{canonical}",
            if provider.is_empty() {
                "unknown"
            } else {
                provider
            }
        );
        // A particular request tier can be unpriced even when the model has a standard rate.
        let price = cat.quote(provider, canonical, None, None, None, Tokens::default());
        let priced = price.status == "known";
        sources.push(json!({
            "key": key,
            "provider": (!provider.is_empty()).then_some(provider),
            "canonical_model": canonical,
            "pricing_status": price.status,
            "priced": priced,
            "total_tokens": row.tokens,
            "call_count": row.calls,
            "roles": row.roles,
        }));
        if priced && let Some(rates) = cat.rates(provider, canonical) {
            destinations.push(json!({
                "key": key,
                "provider": provider,
                "canonical_model": canonical,
                "rates": rates,
                "has_off_peak": cat.has_off_peak(provider,canonical)
            }))
        }
    }
    sources.sort_by(|a, b| {
        b["total_tokens"]
            .as_i64()
            .cmp(&a["total_tokens"].as_i64())
            .then_with(|| a["key"].as_str().cmp(&b["key"].as_str()))
    });
    json!({"source_models":sources,"destination_models":destinations})
}

fn bare<'a>(value: &'a str, providers: &HashSet<String>) -> (&'a str, Option<String>) {
    for sep in ['|', '/', ':'] {
        if let Some((prefix, model)) = value.split_once(sep) {
            let provider = pricing::normalize_provider(prefix);
            if !provider.is_empty() && (sep == '|' || providers.contains(&provider)) {
                return (model.trim(), Some(provider));
            }
        }
    }
    (value.trim(), None)
}

struct Target<'a> {
    input: &'a str,
    bare: &'a str,
    provider: String,
    constrained: bool,
    name: Option<String>,
    status: String,
}
impl<'a> Target<'a> {
    fn resolve(
        input: &'a str,
        explicit: Option<&String>,
        providers: &HashSet<String>,
        cat: &Catalog,
    ) -> Self {
        let input = input.trim();
        let (bare, prefix) = bare(input, providers);
        let scope = explicit.map(|s| pricing::normalize_provider(s)).or(prefix);
        let resolution = cat.quote(
            scope.as_deref().unwrap_or(""),
            bare,
            None,
            None,
            None,
            Tokens::default(),
        );
        let name = (!matches!(resolution.status.as_str(), "ambiguous" | "unknown"))
            .then_some(resolution.canonical);
        Target {
            input,
            bare,
            constrained: scope.is_some(),
            provider: resolution.provider,
            name,
            status: resolution.status,
        }
    }
    fn matches(&self, e: &Event) -> bool {
        if let Some(name) = &self.name {
            return e.canonical.as_ref() == name
                && (self.provider.is_empty() || self.provider == e.provider.as_ref());
        }
        self.bare.eq_ignore_ascii_case(e.model.trim())
            && (!self.constrained || e.provider.as_ref() == self.provider)
    }
    fn describe(&self) -> Value {
        json!({
            "input_model": self.input,
            "provider": (!self.provider.is_empty()).then_some(&self.provider),
            "canonical_model": self.name,
            "pricing_status": self.status,
        })
    }
}
