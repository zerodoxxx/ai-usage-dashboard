use crate::{
    pricing::{Catalog, codex_tier_multiplier},
    types::{Session, Time, Window, round_usd},
};
use chrono::{Duration, TimeZone, Utc};
use serde_json::{Value, json};
use std::collections::{BTreeMap, BTreeSet};

const KEYS: [&str; 8] = [
    "sessions",
    "calls_per_session",
    "tokens_per_call",
    "model_mix",
    "token_composition",
    "caching",
    "rate_tier",
    "other",
];
fn f(row: &Value, key: &str) -> f64 {
    row.get(key)
        .and_then(Value::as_f64)
        .filter(|v| v.is_finite())
        .unwrap_or(0.0)
}
fn n(row: &Value, key: &str) -> i64 {
    row.get(key).and_then(Value::as_i64).unwrap_or(0).max(0)
}
fn text<'a>(row: &'a Value, key: &str) -> &'a str {
    row.get(key).and_then(Value::as_str).unwrap_or("")
}
fn neutral(a: Option<f64>, b: Option<f64>) -> (f64, f64) {
    match (a, b) {
        (Some(a), Some(b)) => (a, b),
        (Some(v), None) | (None, Some(v)) => (v, v),
        _ => (0.0, 0.0),
    }
}
fn bool_false(row: &Value, key: &str) -> bool {
    row.get(key).and_then(Value::as_bool) == Some(false)
}
fn shapley(p: [f64; 4], c: [f64; 4]) -> ([f64; 4], f64) {
    let mut out = [0.0; 4];
    let mut volume = 0.0;
    for i in 0..4 {
        let other: Vec<usize> = (0..4).filter(|j| *j != i).collect();
        let (j, k, m) = (other[0], other[1], other[2]);
        let weight = (p[j] * p[k] * p[m] + c[j] * c[k] * c[m]) / 4.0
            + (c[j] * p[k] * p[m]
                + p[j] * c[k] * p[m]
                + p[j] * p[k] * c[m]
                + c[j] * c[k] * p[m]
                + c[j] * p[k] * c[m]
                + p[j] * c[k] * c[m])
                / 12.0;
        if i == 3 {
            volume = weight
        };
        out[i] = (c[i] - p[i]) * weight;
    }
    (out, volume)
}
#[derive(Clone, Default)]
struct Detail {
    weighted: [f64; 4],
    neutral: [f64; 4],
    weight: f64,
    uncached: f64,
    valid: bool,
}
#[derive(Clone, Default)]
struct Model {
    name: String,
    provider: String,
    uncached: i64,
    cached: i64,
    writes: i64,
    output: i64,
    total: i64,
    calls: i64,
    cost: f64,
    baseline: f64,
    has_baseline: bool,
    unpriced: bool,
    reliable: bool,
    codex: bool,
    detail: Option<Detail>,
    details_complete: bool,
}
fn model_key(row: &Value) -> String {
    if !text(row, "key").trim().is_empty() {
        return text(row, "key").trim().to_owned();
    }
    let provider = [text(row, "provider"), text(row, "tool"), "unknown"]
        .into_iter()
        .find(|v| !v.trim().is_empty())
        .unwrap_or("unknown");
    let name = [text(row, "canonical_model"), text(row, "model"), "unknown"]
        .into_iter()
        .find(|v| !v.trim().is_empty())
        .unwrap_or("unknown");
    format!("{}|{}", provider.trim(), name.trim())
}
fn detail_from_events(sessions: &[Session], catalog: &Catalog) -> BTreeMap<String, Detail> {
    let mut output: BTreeMap<String, Detail> = BTreeMap::new();
    for session in sessions {
        if text(&session.row, "tool") != "codex" {
            continue;
        }
        for e in &session.events {
            let key = format!("{}|{}", e.provider, e.canonical);
            let d = output.entry(key).or_insert_with(|| Detail {
                valid: true,
                ..Default::default()
            });
            let buckets = [
                e.tokens.uncached,
                e.tokens.cached,
                e.tokens.writes,
                e.tokens.output,
            ];
            let weight: i64 = buckets.iter().sum();
            let rates = catalog.adjusted_rates(&e.provider, &e.model, e.request_size, e.at);
            let multiplier = codex_tier_multiplier(&e.canonical, e.tier.as_deref(), e.at);
            if e.reported
                || e.calls != 1
                || multiplier.is_none()
                || rates.is_none()
                || e.status.as_ref() != "known"
            {
                d.valid = false;
                continue;
            }
            let rates = rates.unwrap();
            let mult = multiplier.unwrap();
            let input = f(&rates, "uncached_input");
            let wr = rates
                .get("cache_write")
                .and_then(Value::as_f64)
                .or_else(|| rates.get("cache_creation").and_then(Value::as_f64))
                .unwrap_or(input);
            let amounts = [
                e.cost.split[2],
                e.cost.split[0],
                e.cost.split[1],
                e.cost.split[3],
            ];
            for (i, rate) in [input, f(&rates, "cached_input"), wr, f(&rates, "output")]
                .iter()
                .enumerate()
            {
                d.weighted[i] += amounts[i];
                d.neutral[i] += rate * mult * weight as f64 / 1e6;
            }
            d.weight += weight as f64;
            d.uncached += e.cost.baseline;
        }
    }
    output
}
fn models(
    rows: &Value,
    sessions: &[Session],
    catalog: &Catalog,
) -> (BTreeMap<String, Model>, bool) {
    let mut out: BTreeMap<String, Model> = BTreeMap::new();
    let mut any_unpriced = false;
    let details = detail_from_events(sessions, catalog);
    for row in rows.as_array().into_iter().flatten() {
        if !row.is_object() {
            continue;
        }
        let key = model_key(row);
        let status = text(row, "pricing_status").trim().to_ascii_lowercase();
        let source = text(row, "cost_source").trim().to_ascii_lowercase();
        let unpriced = row.get("unpriced").and_then(Value::as_bool) == Some(true)
            || bool_false(row, "priced")
            || bool_false(row, "cost_available")
            || ["unpriced", "unknown", "ambiguous", "unavailable"].contains(&status.as_str())
            || source == "unavailable";
        let reliable = !unpriced
            && !["reported", "mixed"].contains(&status.as_str())
            && !["reported", "mixed", "unavailable"].contains(&source.as_str());
        any_unpriced |= unpriced;
        let provider = [text(row, "provider"), text(row, "tool")]
            .into_iter()
            .find(|x| !x.is_empty() && !x.eq_ignore_ascii_case("all"))
            .unwrap_or_else(|| key.split('|').next().unwrap_or(""));
        let name = [text(row, "canonical_model"), text(row, "model")]
            .into_iter()
            .find(|x| !x.is_empty())
            .unwrap_or_else(|| key.split_once('|').map(|(_, n)| n).unwrap_or(""));
        let detail = details.get(&key).cloned();
        let first = !out.contains_key(&key);
        let m = out.entry(key.clone()).or_insert_with(|| Model {
            name: name.to_owned(),
            provider: provider.to_owned(),
            has_baseline: true,
            reliable: true,
            details_complete: true,
            ..Default::default()
        });
        m.uncached += n(row, "uncached_input");
        m.cached += n(row, "cached_input");
        m.writes += n(row, "cache_write");
        m.output += n(row, "output");
        m.total += n(row, "total_tokens");
        m.calls += n(row, "call_count");
        m.cost += f(row, "est_cost_cached_usd");
        m.has_baseline &= row
            .get("est_cost_uncached_usd")
            .is_some_and(|v| !v.is_null());
        m.baseline += f(row, "est_cost_uncached_usd");
        m.unpriced |= unpriced;
        m.reliable &= reliable;
        m.codex |= text(row, "tool") == "codex";
        if first {
            m.details_complete = detail.as_ref().is_some_and(|d| d.valid);
            m.detail = detail
        } else {
            m.details_complete = false
        }
    }
    (out, any_unpriced)
}
#[derive(Copy, Clone, Debug, PartialEq)]
struct Rates {
    u: f64,
    c: f64,
    o: f64,
    w: f64,
    wc: f64,
    w5: f64,
    w1: f64,
}
fn rates(v: &Value) -> Rates {
    let u = f(v, "uncached_input");
    let w = v.get("cache_write").and_then(Value::as_f64);
    let creation = v.get("cache_creation").and_then(Value::as_f64);
    Rates {
        u,
        c: f(v, "cached_input"),
        o: f(v, "output"),
        w: w.or(creation).unwrap_or(u),
        wc: creation.or(w).unwrap_or(u),
        w5: v
            .get("cache_write_5m")
            .and_then(Value::as_f64)
            .or(w)
            .or(creation)
            .unwrap_or(u),
        w1: v
            .get("cache_write_1h")
            .and_then(Value::as_f64)
            .or(creation)
            .or(w)
            .unwrap_or(u),
    }
}
fn ref_time(hour: u32) -> Time {
    chrono_tz::UTC
        .with_ymd_and_hms(2026, 12, 7, hour, 0, 0)
        .single()
        .unwrap()
}
fn costs(m: &Model, r: Rates, w: f64) -> (f64, f64) {
    (
        (m.uncached as f64 * r.u
            + m.cached as f64 * r.c
            + m.writes as f64 * w
            + m.output as f64 * r.o)
            / 1e6,
        ((m.uncached + m.cached + m.writes) as f64 * r.u + m.output as f64 * r.o) / 1e6,
    )
}
fn schedule(m: &Model, catalog: &Catalog) -> Option<([f64; 4], bool)> {
    let peak = rates(&catalog.adjusted_rates(&m.provider, &m.name, None, Some(ref_time(2)))?);
    let off = catalog
        .adjusted_rates(&m.provider, &m.name, None, Some(ref_time(12)))
        .map(|x| rates(&x));
    let buckets = [m.uncached, m.cached, m.writes, m.output];
    let btotal: i64 = buckets.iter().sum();
    if btotal <= 0 || btotal > m.total {
        return None;
    }
    let calls = m.calls.max(1) as f64;
    if m.codex && m.details_complete {
        if let Some(d) = &m.detail {
            let observed: f64 = d.weighted.iter().sum();
            let tol = (1e-6 + 0.5e-6 * calls).max(1e-4 * observed.max(m.cost.abs()));
            if d.valid
                && d.weight > 0.0
                && (observed - m.cost).abs() <= tol
                && (!m.has_baseline || (d.uncached - m.baseline).abs() <= tol)
            {
                return Some((
                    std::array::from_fn(|i| {
                        if buckets[i] > 0 {
                            d.weighted[i] / buckets[i] as f64
                        } else {
                            d.neutral[i] / d.weight
                        }
                    }),
                    true,
                ));
            }
        }
    }
    if m.codex && m.detail.is_none() && m.has_baseline && off.is_none_or(|v| v == peak) {
        if let Some(mult) = codex_tier_multiplier(&m.name, Some("fast"), None) {
            if mult != 1.0 && codex_tier_multiplier(&m.name, Some("ultrafast"), None).is_none() {
                let (c, u) = costs(m, peak, peak.w);
                let tol = (1e-6 + 0.5e-6 * calls).max(1e-4 * m.cost.abs().max((u * mult).abs()));
                if (m.cost - c * mult).abs() <= tol && (m.baseline - u * mult).abs() <= tol {
                    return Some((
                        [
                            peak.u * mult / 1e6,
                            peak.c * mult / 1e6,
                            peak.w * mult / 1e6,
                            peak.o * mult / 1e6,
                        ],
                        true,
                    ));
                }
            }
        }
    }
    if let Some(off) = off.filter(|r| *r != peak) {
        let (cp, up) = costs(m, peak, peak.w);
        let (co, uo) = costs(m, off, off.w);
        let tol = (1e-6 + 0.5e-6 * calls).max(1e-4 * cp.max(co).max(m.cost.abs()));
        if m.cost < cp.min(co) - tol || m.cost > cp.max(co) + tol {
            return None;
        }
        let utol = (1e-6 + 0.5e-6 * calls).max(1e-4 * up.max(uo).max(m.baseline.abs()));
        if m.has_baseline && (m.baseline < up.min(uo) - utol || m.baseline > up.max(uo) + utol) {
            return None;
        }
        let alpha = if cp <= co {
            0.0
        } else {
            ((cp - m.cost) / (cp - co)).clamp(0.0, 1.0)
        };
        return Some((
            [
                ((1.0 - alpha) * peak.u + alpha * off.u) / 1e6,
                ((1.0 - alpha) * peak.c + alpha * off.c) / 1e6,
                ((1.0 - alpha) * peak.w + alpha * off.w) / 1e6,
                ((1.0 - alpha) * peak.o + alpha * off.o) / 1e6,
            ],
            true,
        ));
    }
    let wmin = peak.w.min(peak.wc).min(peak.w5).min(peak.w1);
    let wmax = peak.w.max(peak.wc).max(peak.w5).max(peak.w1);
    let (cmin, u) = costs(m, peak, wmin);
    let (cmax, _) = costs(m, peak, wmax);
    let tol = (1e-6 + 0.5e-6 * calls).max(1e-4 * cmax.max(m.cost.abs()));
    if m.cost < cmin - tol || m.cost > cmax + tol {
        return None;
    }
    let utol = (1e-6 + 0.5e-6 * calls).max(1e-4 * u.max(m.baseline.abs()));
    if m.has_baseline && (m.baseline - u).abs() > utol {
        return None;
    }
    let mut w = peak.w;
    if m.writes > 0 && wmax > wmin {
        let non = m.uncached as f64 * peak.u + m.cached as f64 * peak.c + m.output as f64 * peak.o;
        w = ((m.cost * 1e6 - non) / m.writes as f64).clamp(wmin, wmax);
    }
    Some(([peak.u / 1e6, peak.c / 1e6, w / 1e6, peak.o / 1e6], false))
}
fn rate_change(p: &Model, c: &Model, rp: f64, rc: f64, cat: &Catalog) -> [f64; 4] {
    if !p.reliable || !c.reliable {
        return [0.0, 0.0, 0.0, rc - rp];
    }
    let Some((pr, pt)) = schedule(p, cat) else {
        return [0.0, 0.0, 0.0, rc - rp];
    };
    let Some((cr, ct)) = schedule(c, cat) else {
        return [0.0, 0.0, 0.0, rc - rp];
    };
    let ps = [
        p.uncached as f64 / p.total as f64,
        p.cached as f64 / p.total as f64,
        p.writes as f64 / p.total as f64,
        p.output as f64 / p.total as f64,
    ];
    let cs = [
        c.uncached as f64 / c.total as f64,
        c.cached as f64 / c.total as f64,
        c.writes as f64 / c.total as f64,
        c.output as f64 / c.total as f64,
    ];
    let ip = ps[0] + ps[1] + ps[2];
    let ic = cs[0] + cs[1] + cs[2];
    let (hcp, hcc) = neutral(
        (ip > 0.0).then_some(ps[1] / ip),
        (ic > 0.0).then_some(cs[1] / ic),
    );
    let (hwp, hwc) = neutral(
        (ip > 0.0).then_some(ps[2] / ip),
        (ic > 0.0).then_some(cs[2] / ic),
    );
    let bar: [f64; 4] = std::array::from_fn(|i| 0.5 * (pr[i] + cr[i]));
    let rinp = bar[0] + hcp * (bar[1] - bar[0]) + hwp * (bar[2] - bar[0]);
    let rinc = bar[0] + hcc * (bar[1] - bar[0]) + hwc * (bar[2] - bar[0]);
    let comp = (ic - ip) * 0.5 * (rinp + rinc) + (cs[3] - ps[3]) * bar[3];
    let mut cache =
        0.5 * (ip + ic) * ((hcc - hcp) * (bar[1] - bar[0]) + (hwc - hwp) * (bar[2] - bar[0]));
    let tier = if pt || ct {
        (0..4)
            .map(|i| 0.5 * (ps[i] + cs[i]) * (cr[i] - pr[i]))
            .sum()
    } else {
        cache += 0.5 * (ps[2] + cs[2]) * (cr[2] - pr[2]);
        0.0
    };
    let rprev: f64 = (0..4).map(|i| ps[i] * pr[i]).sum();
    let rcurr: f64 = (0..4).map(|i| cs[i] * cr[i]).sum();
    [comp, cache, tier, (rc - rcurr) - (rp - rprev)]
}
fn round_components(raw: [f64; 8], delta: f64) -> Value {
    let target = (round_usd(delta) * 1e6).round() as i64;
    let scaled: Vec<f64> = raw.iter().map(|v| v * 1e6).collect();
    let mut rounded: Vec<i64> = scaled.iter().map(|v| v.round_ties_even() as i64).collect();
    let diff = target - rounded.iter().sum::<i64>();
    if diff != 0 {
        let mut indexes: Vec<usize> = (0..8).filter(|i| scaled[*i].abs() > 1e-9).collect();
        if indexes.len() < diff.unsigned_abs() as usize {
            indexes = (0..8).collect();
        }
        indexes.sort_by(|&a, &b| {
            let ea = scaled[a] - rounded[a] as f64;
            let eb = scaled[b] - rounded[b] as f64;
            let cmp = if diff > 0 {
                eb.total_cmp(&ea)
            } else {
                ea.total_cmp(&eb)
            };
            cmp.then(a.cmp(&b))
        });
        for i in 0..diff.unsigned_abs() as usize {
            rounded[indexes[i % indexes.len()]] += diff.signum()
        }
    }
    let mut result = serde_json::Map::new();
    for (i, k) in KEYS.iter().enumerate() {
        result.insert(k.to_string(), json!(rounded[i] as f64 / 1e6));
    }
    Value::Object(result)
}
fn decomposition(
    prev: &Value,
    curr: &Value,
    prev_models: &Value,
    curr_models: &Value,
    ps: &[Session],
    cs: &[Session],
    cat: &Catalog,
) -> Value {
    let (pm, pu) = models(prev_models, ps, cat);
    let (cm, cu) = models(curr_models, cs, cat);
    let complete = !(pu
        || cu
        || bool_false(prev, "cost_complete")
        || bool_false(curr, "cost_complete")
        || n(prev, "unpriced_model_count") > 0
        || n(curr, "unpriced_model_count") > 0);
    let (s0, s1) = (
        n(prev, "session_count") as f64,
        n(curr, "session_count") as f64,
    );
    let (c0, c1) = (n(prev, "call_count") as f64, n(curr, "call_count") as f64);
    let (t0, t1) = (
        n(prev, "total_tokens") as f64,
        n(curr, "total_tokens") as f64,
    );
    let (u0, u1) = (f(prev, "cost_cached_usd"), f(curr, "cost_cached_usd"));
    let (a0, a1) = neutral((s0 > 0.0).then_some(c0 / s0), (s1 > 0.0).then_some(c1 / s1));
    let (b0, b1) = neutral((c0 > 0.0).then_some(t0 / c0), (c1 > 0.0).then_some(t1 / c1));
    let (p0, p1) = neutral((t0 > 0.0).then_some(u0 / t0), (t1 > 0.0).then_some(u1 / t1));
    let (phi, weight) = shapley([s0, a0, b0, p0], [s1, a1, b1, p1]);
    let residual = (u1 - s1 * a1 * b1 * p1) - (u0 - s0 * a0 * b0 * p0);
    let mut mix = 0.0;
    let mut comp = 0.0;
    let mut cache = 0.0;
    let mut tier = 0.0;
    let mut other = 0.0;
    if weight != 0.0 && p0 != p1 {
        let total0: i64 = pm.values().filter(|m| m.total > 0).map(|m| m.total).sum();
        let total1: i64 = cm.values().filter(|m| m.total > 0).map(|m| m.total).sum();
        if total0 <= 0 || total1 <= 0 {
            other = weight * (p1 - p0)
        } else {
            let pmod0 = pm
                .values()
                .filter(|m| m.total > 0)
                .map(|m| m.cost)
                .sum::<f64>()
                / total0 as f64;
            let pmod1 = cm
                .values()
                .filter(|m| m.total > 0)
                .map(|m| m.cost)
                .sum::<f64>()
                / total1 as f64;
            let mut other_rate = (p1 - pmod1) - (p0 - pmod0);
            let keys: BTreeSet<&String> = pm.keys().chain(cm.keys()).collect();
            for key in keys {
                let (p, c) = (pm.get(key), cm.get(key));
                let (np, nc) = (p.map_or(0, |m| m.total), c.map_or(0, |m| m.total));
                if np <= 0 && nc <= 0 {
                    continue;
                }
                let (wp, wc) = (
                    np.max(0) as f64 / total0 as f64,
                    nc.max(0) as f64 / total1 as f64,
                );
                let (rp, rc) = neutral(
                    p.filter(|_| np > 0).map(|m| m.cost / np as f64),
                    c.filter(|_| nc > 0).map(|m| m.cost / nc as f64),
                );
                mix += (wc - wp) * 0.5 * (rp + rc);
                if np > 0 && nc > 0 {
                    let d = rate_change(p.unwrap(), c.unwrap(), rp, rc, cat);
                    let w = 0.5 * (wp + wc);
                    comp += w * d[0];
                    cache += w * d[1];
                    tier += w * d[2];
                    other_rate += w * d[3];
                }
            }
            mix *= weight;
            comp *= weight;
            cache *= weight;
            tier *= weight;
            other = weight * other_rate;
        }
    }
    json!({"components":round_components([phi[0],phi[1],phi[2],mix,comp,cache,tier,other+residual],u1-u0),"cost_complete":complete})
}
fn normalized(row: &Value, start: Time, end: Time, inclusive: bool) -> Value {
    let count = n(row, "session_count");
    let cost = f(row, "cost_cached_usd");
    let end = if !inclusive && end > start {
        end.with_timezone(&Utc) - Duration::microseconds(1)
    } else {
        end.with_timezone(&Utc)
    };
    let end = end
        .with_timezone(&start.timezone())
        .date_naive()
        .max(start.date_naive());
    json!({"total_tokens":n(row,"total_tokens"),"cost_cached_usd":cost,"call_count":n(row,"call_count"),"session_count":count,
           "cost_per_session_usd":if count>0{Some(cost/count as f64)}else{None},"start_date":start.date_naive().to_string(),"end_date":end.to_string()})
}
fn change(a: f64, b: f64) -> Value {
    if b == 0.0 {
        Value::Null
    } else {
        json!(((a - b) / b * 10000.0).round_ties_even() / 100.0)
    }
}
fn previous_models(rows: &Value) -> Vec<Value> {
    let mut models: Vec<_> = rows
        .as_array()
        .into_iter()
        .flatten()
        .filter(|r| {
            f(r, "est_cost_cached_usd") != 0.0
                || n(r, "total_tokens") != 0
                || n(r, "call_count") != 0
        })
        .collect();
    models.sort_by(|a, b| f(b, "est_cost_cached_usd").total_cmp(&f(a, "est_cost_cached_usd")));
    models.into_iter().map(|r|json!({"key":r["key"],"model":r["model"],"tool":r["tool"],"cost_cached_usd":round_usd(f(r,"est_cost_cached_usd")),
        "total_tokens":n(r,"total_tokens"),"call_count":n(r,"call_count"),"tools":r["tools"]})).collect()
}
/// Builds the public previous-period comparison using complete-precision aggregate inputs.
pub fn comparison(
    range: &str,
    current: &Value,
    prior: &Value,
    window: &Window,
    previous: &Window,
    _now: Time,
    current_sessions: &[Session],
    prior_sessions: &[Session],
    catalog: &Catalog,
) -> Value {
    let start = window.start.unwrap_or(window.end);
    let prior_start = previous.start.unwrap_or(previous.end);
    let cur = &current["summary"];
    let prev = &prior["summary"];
    let current_models = current["models"].clone();
    let mut current = normalized(cur, start, window.end, true);
    let mut previous = normalized(prev, prior_start, previous.end, false);
    previous["models"] = json!(previous_models(&prior["models"]));
    let mut delta = serde_json::Map::new();
    let mut changes = serde_json::Map::new();
    for key in ["total_tokens", "call_count", "session_count"] {
        let a = n(&current, key);
        let b = n(&previous, key);
        delta.insert(key.to_string(), json!(a - b));
        changes.insert(key.to_string(), change(a as f64, b as f64));
    }
    delta.insert(
        "cost_cached_usd".into(),
        json!(round_usd(
            f(&current, "cost_cached_usd") - f(&previous, "cost_cached_usd")
        )),
    );
    changes.insert(
        "cost_cached_usd".into(),
        change(
            f(&current, "cost_cached_usd"),
            f(&previous, "cost_cached_usd"),
        ),
    );
    let (a, b) = (
        current["cost_per_session_usd"].as_f64(),
        previous["cost_per_session_usd"].as_f64(),
    );
    delta.insert(
        "cost_per_session_usd".into(),
        a.zip(b)
            .map_or(Value::Null, |(a, b)| json!(round_usd(a - b))),
    );
    changes.insert(
        "cost_per_session_usd".into(),
        a.zip(b).map_or(Value::Null, |(a, b)| change(a, b)),
    );
    let d = decomposition(
        prev,
        cur,
        &prior["models"],
        &current_models,
        prior_sessions,
        current_sessions,
        catalog,
    );
    for p in [&mut current, &mut previous] {
        for key in ["cost_cached_usd", "cost_per_session_usd"] {
            if let Some(v) = p[key].as_f64() {
                p[key] = json!(round_usd(v));
            }
        }
    }
    let label = match range {
        "month" => "previous calendar month to date".to_string(),
        "today" => "same period yesterday".to_string(),
        "30d" => "previous 30 days".to_string(),
        "7d" => "previous 7 days".to_string(),
        "24h" => "previous 24 hours".to_string(),
        "custom" => {
            let days = (window.end.date_naive() - start.date_naive())
                .num_days()
                .max(0)
                + 1;
            format!("previous {days} {}", if days == 1 { "day" } else { "days" })
        }
        _ => String::new(),
    };
    json!({"label":label,"current":current,"previous":previous,"delta":delta,"change_pct":changes,"decomposition":d})
}
#[cfg(test)]
mod tests {
    use super::*;
    use chrono::TimeZone;

    #[test]
    fn comparison_keeps_unpriced_and_rounds_money_only_after_deltas() {
        let tz: chrono_tz::Tz = chrono_tz::Asia::Kolkata;
        let t = |m, d, h| tz.with_ymd_and_hms(2026, m, d, h, 0, 0).single().unwrap();
        let w = Window {
            start: Some(t(12, 1, 0)),
            end: t(12, 12, 10),
            inclusive: true,
        };
        let p = Window {
            start: Some(t(11, 1, 0)),
            end: t(11, 12, 10),
            inclusive: false,
        };
        let c = json!({"summary":{"total_tokens":200,"cost_cached_usd":9.0,"call_count":2,"session_count":2},"models":[]});
        let b = json!({"summary":{"total_tokens":220,"cost_cached_usd":4.0,"call_count":2,"session_count":2,"cost_complete":false},"models":[]});
        let result = comparison("month", &c, &b, &w, &p, w.end, &[], &[], &Catalog::load());
        assert_eq!(result["previous"]["start_date"], "2026-11-01");
        assert_eq!(result["previous"]["end_date"], "2026-11-12");
        assert_eq!(result["current"]["cost_per_session_usd"], 4.5);
        assert_eq!(result["previous"]["cost_per_session_usd"], 2.0);
        assert_eq!(result["delta"]["cost_cached_usd"], 5.0);
        assert_eq!(result["change_pct"]["total_tokens"], -9.09);
        assert_eq!(result["decomposition"]["cost_complete"], false);
        assert_eq!(
            result["decomposition"]["components"]
                .as_object()
                .unwrap()
                .values()
                .map(|v| v.as_f64().unwrap())
                .sum::<f64>(),
            5.0
        );
    }

    #[test]
    fn reverse_decomposition_is_exact_for_volume_change() {
        let a = json!({"session_count":2,"call_count":10,"total_tokens":1_000_000,"cost_cached_usd":5.4});
        let b = json!({"session_count":4,"call_count":20,"total_tokens":2_000_000,"cost_cached_usd":10.8});
        let cat = Catalog::load();
        let fwd = decomposition(&a, &b, &json!([]), &json!([]), &[], &[], &cat);
        let rev = decomposition(&b, &a, &json!([]), &json!([]), &[], &[], &cat);
        assert_eq!(fwd["components"]["sessions"], 5.4);
        for key in KEYS {
            assert_eq!(
                fwd["components"][key].as_f64().unwrap(),
                -rev["components"][key].as_f64().unwrap()
            )
        }
    }

    #[test]
    fn empty_period_change_does_not_divide_by_zero() {
        let a = json!({"session_count":0,"call_count":0,"total_tokens":0,"cost_cached_usd":0.0});
        let b = json!({"session_count":1,"call_count":1,"total_tokens":10,"cost_cached_usd":1.25});
        let d = decomposition(&a, &b, &json!([]), &json!([]), &[], &[], &Catalog::load());
        assert_eq!(d["components"]["sessions"], 1.25);
        assert_eq!(change(10.0, 0.0), Value::Null);
    }
    fn model(
        uncached: i64,
        cached: i64,
        writes: i64,
        output: i64,
        cost: f64,
        baseline: f64,
    ) -> Value {
        json!({"key":"claude|Claude Sonnet 4.6","model":"Claude Sonnet 4.6",
          "provider":"claude","tool":"claude-code","uncached_input":uncached,
          "cached_input":cached,"cache_write":writes,"output":output,
          "total_tokens":uncached+cached+writes+output,"call_count":10,
          "est_cost_cached_usd":cost,"est_cost_uncached_usd":baseline,
          "pricing_status":"known","cost_source":"estimated","priced":true})
    }

    fn summary(cost: f64) -> Value {
        json!({"session_count":1,"call_count":10,"total_tokens":1_000_000,"cost_cached_usd":cost})
    }

    #[test]
    fn isolates_token_composition_and_caching_attribution() {
        let cat = Catalog::load();
        let previous = model(900_000, 0, 0, 100_000, 4.2, 4.2);
        let current = model(500_000, 0, 0, 500_000, 9.0, 9.0);
        let d = decomposition(
            &summary(4.2),
            &summary(9.0),
            &json!([previous]),
            &json!([current]),
            &[],
            &[],
            &cat,
        );
        assert_eq!(d["components"]["token_composition"], 4.8);
        assert_eq!(d["components"]["caching"], 0.0);

        let previous = model(800_000, 0, 0, 200_000, 5.4, 5.4);
        let current = model(300_000, 400_000, 100_000, 200_000, 4.395, 5.4);
        let d = decomposition(
            &summary(5.4),
            &summary(4.395),
            &json!([previous]),
            &json!([current]),
            &[],
            &[],
            &cat,
        );
        assert_eq!(d["components"]["token_composition"], 0.0);
        assert_eq!(d["components"]["caching"], -1.005);
    }

    #[test]
    fn attribution_preserves_exact_dollar_delta_when_rounding() {
        let a =
            json!({"session_count":3,"call_count":7,"total_tokens":771,"cost_cached_usd":0.000003});
        let b = json!({"session_count":8,"call_count":12,"total_tokens":1598,"cost_cached_usd":0.000009});
        let cat = Catalog::load();
        let fwd = decomposition(&a, &b, &json!([]), &json!([]), &[], &[], &cat);
        let rev = decomposition(&b, &a, &json!([]), &json!([]), &[], &[], &cat);
        let sum: f64 = fwd["components"]
            .as_object()
            .unwrap()
            .values()
            .map(|v| v.as_f64().unwrap())
            .sum();
        assert_eq!(round_usd(sum), 0.000006);
        for key in KEYS {
            assert_eq!(
                fwd["components"][key].as_f64().unwrap(),
                -rev["components"][key].as_f64().unwrap()
            )
        }
    }
    #[test]
    fn matches_python_decomposition_fixtures() {
        let cases: Value = serde_json::from_str(include_str!("compare/fixtures.json")).unwrap();
        for case in cases.as_array().unwrap() {
            let actual = decomposition(
                &case["previous"],
                &case["current"],
                &case["previous_models"],
                &case["current_models"],
                &[],
                &[],
                &Catalog::load(),
            );
            assert_eq!(actual, case["expected"], "case {case}");
        }
    }
    #[test]
    fn mixed_codex_tiers_attribute_to_rate_tier() {
        use crate::types::{Event, Tokens};
        use std::sync::Arc;
        let cat = Catalog::load();
        let at = chrono_tz::UTC
            .with_ymd_and_hms(2026, 12, 20, 12, 0, 0)
            .unwrap();
        let event = |uncached, cached, tier: &str| {
            let tokens = Tokens {
                uncached,
                cached,
                ..Default::default()
            };
            let p = cat.price("codex", "gpt-6.1-terra", Some(tier), None, Some(at), tokens);
            Event {
                at: Some(at),
                model: Arc::from("gpt-6.1-terra"),
                canonical: Arc::from(p.canonical),
                provider: Arc::from(p.provider),
                tier: Some(Arc::from(tier)),
                request_size: None,
                tokens,
                calls: 1,
                cost: p.cost,
                status: Arc::from(p.status),
                reported: false,
                source: Arc::from("reported"),
                timing: None,
                ttft: None,
            }
        };
        let sess = |tiers: (&str, &str)| Session {
            row: json!({"tool":"codex"}),
            events: vec![event(500_000, 0, tiers.0), event(0, 500_000, tiers.1)],
            split: [0.; 4],
        };
        let p = sess(("priority", "default"));
        let c = sess(("default", "priority"));
        let row = |s: &Session| {
            let cost: f64 = s.events.iter().map(|e| e.cost.usd).sum();
            let baseline: f64 = s.events.iter().map(|e| e.cost.baseline).sum();
            json!({"key":"codex|gpt-6.1-terra","model":"gpt-6.1-terra","provider":"codex",
                   "tool":"codex","uncached_input":500_000,"cached_input":500_000,"cache_write":0,
                   "output":0,"total_tokens":1_000_000,"call_count":2,"est_cost_cached_usd":cost,
                   "est_cost_uncached_usd":baseline,"pricing_status":"known","cost_source":"estimated","priced":true})
        };
        let pm = row(&p);
        let cm = row(&c);
        let summary = |m: &Value| json!({"session_count":1,"call_count":2,"total_tokens":1_000_000,"cost_cached_usd":m["est_cost_cached_usd"]});
        let d = decomposition(
            &summary(&pm),
            &summary(&cm),
            &json!([pm]),
            &json!([cm]),
            &[p],
            &[c],
            &cat,
        );
        assert_eq!(d["components"]["rate_tier"], -0.475);
        assert_eq!(d["components"]["caching"], 0.0);
        assert_eq!(d["components"]["other"], 0.0);
    }
    #[test]
    fn time_limited_ultrafast_tier_stays_in_rate_tier() {
        use crate::types::{Event, Tokens};
        use std::sync::Arc;
        let cat = Catalog::load();
        let sess = |day: u32, month: u32, hour: u32| {
            let at = chrono_tz::UTC
                .with_ymd_and_hms(2027, month, day, hour, 0, 0)
                .unwrap();
            let tokens = Tokens {
                uncached: 1_000_000,
                ..Default::default()
            };
            let p = cat.price(
                "codex",
                "gpt-6.2-sol",
                Some("ultrafast"),
                None,
                Some(at),
                tokens,
            );
            Session {
                row: json!({"tool":"codex"}),
                events: vec![Event {
                    at: Some(at),
                    model: Arc::from("gpt-6.2-sol"),
                    canonical: Arc::from(p.canonical),
                    provider: Arc::from(p.provider),
                    tier: Some(Arc::from("ultrafast")),
                    request_size: None,
                    tokens,
                    calls: 1,
                    cost: p.cost,
                    status: Arc::from(p.status),
                    reported: false,
                    source: Arc::from("reported"),
                    timing: None,
                    ttft: None,
                }],
                split: [0.; 4],
            }
        };
        let p = sess(28, 2, 23);
        let c = sess(1, 3, 8);
        let row = |s: &Session| {
            json!({"key":"codex|gpt-6.2-sol","model":"gpt-6.2-sol","provider":"codex",
            "tool":"codex","uncached_input":1_000_000,"cached_input":0,"cache_write":0,
            "output":0,"total_tokens":1_000_000,"call_count":1,"est_cost_cached_usd":s.events[0].cost.usd,
            "est_cost_uncached_usd":s.events[0].cost.baseline,"pricing_status":"known","cost_source":"estimated","priced":true})
        };
        let pm = row(&p);
        let cm = row(&c);
        let summary = |m: &Value| json!({"session_count":1,"call_count":1,"total_tokens":1_000_000,"cost_cached_usd":m["est_cost_cached_usd"]});
        let d = decomposition(
            &summary(&pm),
            &summary(&cm),
            &json!([pm]),
            &json!([cm]),
            &[p],
            &[c],
            &cat,
        );
        assert_eq!(d["components"]["rate_tier"], 6.0);
        assert_eq!(d["components"]["other"], 0.0);
    }
}
