//! Counterfactual pricing preserves each call's cache mix and request size.
//! Reported dollars and the API-equivalent task baseline are separate totals.
use super::*;

fn pct(n: f64, d: f64) -> Option<f64> {
    if d == 0.0 {
        return None;
    }
    let value = n / d * 100.;
    // Python rounds the exact binary value rather than a scaled intermediate.
    format!("{value:.2}").parse().ok()
}

fn add_cost(total: &mut Cost, c: Cost) {
    total.usd += c.usd;
    total.baseline += c.baseline;
    total.savings += c.savings;
}

#[derive(Default)]
struct Bucket {
    tokens: Tokens,
    calls: i64,
    sessions: usize,
    last: Option<usize>,
    before: Cost,
    after: Cost,
}
impl Bucket {
    fn add(&mut self, index: usize, e: &Event) {
        // Each session is streamed once; the same session can touch several buckets.
        if self.last != Some(index) {
            self.sessions += 1;
            self.last = Some(index);
        }
        self.calls += e.calls;
        self.tokens.uncached += e.tokens.uncached;
        self.tokens.cached += e.tokens.cached;
        self.tokens.writes += e.tokens.writes;
        self.tokens.w5 += e.tokens.w5;
        self.tokens.w1 += e.tokens.w1;
        self.tokens.output += e.tokens.output;
        self.tokens.reasoning += e.tokens.reasoning;
    }
    fn summary(&self) -> Value {
        let t = self.tokens;
        json!({"session_count":self.sessions,"call_count":self.calls,"uncached_input":t.uncached,"cached_input":t.cached,
        "cache_write":t.writes,"cache_write_5m":t.w5,"cache_write_1h":t.w1,"output":t.output,
        "reasoning_output":t.reasoning,"total_tokens":t.total()})
    }
}

#[derive(Default)]
struct Exclusions<'a> {
    all: Bucket,
    by_reason: BTreeMap<String, Bucket>,
    models: BTreeSet<&'a str>,
    assessment: BTreeSet<String>,
}
impl<'a> Exclusions<'a> {
    fn record(&mut self, index: usize, e: &'a Event, reason: &str, selected: bool) {
        self.all.add(index, e);
        self.by_reason
            .entry(reason.to_owned())
            .or_default()
            .add(index, e);
        if matches!(reason, "unknown_price" | "unknown_source_price") {
            self.models.insert(e.model.as_ref());
        }
        if selected {
            self.assessment.insert(reason.to_owned());
        }
    }
    fn summary(&self) -> Value {
        let mut s = self.all.summary();
        s["models"] = json!(self.models);
        s["by_reason"] = self
            .by_reason
            .iter()
            .map(|(k, b)| (k.clone(), b.summary()))
            .collect();
        s
    }
}

/// Limited to one simulation, using shared model IDs. Quotes never activate
/// a new catalog entry. Time-sensitive tariffs must see each event timestamp.
struct Quotes<'a> {
    catalog: &'a Catalog,
    rates: HashMap<(&'a str, &'a str, Option<&'a str>, bool), pricing::Tariff>,
}
impl<'a> Quotes<'a> {
    fn charge(
        &mut self,
        provider: &'a str,
        name: &'a str,
        tier: Option<&'a str>,
        size: Option<i64>,
        e: &Event,
    ) -> Option<Cost> {
        let key = (provider, name, tier, size.is_some_and(|n| n > 272_000));
        let resolve = || self.catalog.quote_tariff(provider, name, tier, size, e.at);
        let cached = self.rates.entry(key).or_insert_with(resolve);
        let dynamic;
        let rate = if cached.time_dependent {
            dynamic = resolve();
            &dynamic
        } else {
            &*cached
        };
        (rate.status.as_ref() == "known").then(|| rate.charge(e.tokens))
    }

    fn destination(&mut self, t: &'a Target, e: &'a Event) -> Option<Cost> {
        let name = t.name.as_deref()?;
        let mut tier = e.tier.as_deref();
        if tier == Some("ultrafast")
            && t.provider == "codex"
            && pricing::codex_tier_multiplier(name, tier, e.at).is_none()
        {
            tier = None;
        }
        self.charge(&t.provider, name, tier, e.request_size, e)
    }

    fn api(&mut self, e: &'a Event) -> Option<Cost> {
        if !e.reported && e.status.as_ref() == "known" {
            return Some(e.cost);
        }
        self.charge(
            &e.provider,
            &e.canonical,
            e.tier.as_deref(),
            e.request_size,
            e,
        )
    }
}

#[derive(Default)]
struct Benchmark {
    api: Cost,
    unknown: bool,
    standard: f64,
    adjusted: f64,
}
impl Benchmark {
    fn add<'a>(
        &mut self,
        quotes: &mut Quotes<'a>,
        dest: &'a Target,
        e: &'a Event,
        api: Option<Cost>,
    ) {
        let Some(cost) = api else {
            self.unknown = true;
            return;
        };
        add_cost(&mut self.api, cost);
        let Some(standard) = quotes.charge(&e.provider, &e.canonical, None, None, e) else {
            self.unknown = true;
            return;
        };
        // AA benchmark prices are standard-tier. Preserve the original number
        // of tasks, then price them with the destination's applicable premium.
        let mut multiplier = 1.0;
        if dest.provider == "codex" {
            let name = dest.name.as_deref().unwrap_or(dest.bare);
            if e.tier.is_some() {
                multiplier =
                    pricing::codex_tier_multiplier(name, e.tier.as_deref(), e.at).unwrap_or(1.);
            }
            if e.request_size.is_some_and(|n| n > 272_000)
                && let Some(long) = quotes.charge(&dest.provider, name, None, e.request_size, e)
                && let Some(short) = quotes.charge(&dest.provider, name, None, None, e)
                && short.usd != 0.
            {
                multiplier *= long.usd / short.usd;
            }
        }
        self.standard += standard.usd;
        self.adjusted += standard.usd * multiplier;
    }
    fn estimate(
        &self,
        index: &aa::TaskCostIndex,
        routed: &mut Bucket,
        identity: bool,
        src: &Target,
        dest: &Target,
    ) -> Value {
        let mut value = json!({"method":"tokens","reason":null,"source_name":null,"destination_name":null,
            "source_cost_per_task":null,"destination_cost_per_task":null,"estimated_tasks":null});
        if identity {
            value["method"] = "identity".into()
        } else if index.row_count == 0 {
            value["reason"] = "no_data".into()
        } else if routed.sessions > 0 {
            if self.unknown {
                value["reason"] = "unpriced".into();
            } else if let (Some(a), Some(b)) = (
                src.name.as_deref().and_then(|s| index.lookup(s)),
                dest.name.as_deref().and_then(|s| index.lookup(s)),
            ) {
                routed.before = self.api;
                routed.after.usd = self.adjusted * (b.cost_per_task / a.cost_per_task);
                value = json!({"method":"task","reason":null,"source_name":a.name,"destination_name":b.name,
                    "source_cost_per_task":a.cost_per_task,"destination_cost_per_task":b.cost_per_task,
                    "estimated_tasks":self.standard/a.cost_per_task});
            } else {
                value["reason"] = "unmatched".into();
            }
        }
        value
    }
}

fn scenario_totals(r: &Bucket, u: &Bucket, by_task: bool) -> Value {
    let before = r.before.usd + u.before.usd;
    let after = r.after.usd + u.before.usd;
    let saved = r.before.usd - r.after.usd;
    let mut routed = r.summary();
    routed["cache_hit_rate"] =
        json!(pct(r.tokens.cached as f64, r.tokens.input() as f64).unwrap_or(0.));
    routed["baseline_cost_usd"] = json!(round_usd(r.before.usd));
    routed["simulated_cost_usd"] = json!(round_usd(r.after.usd));
    routed["savings_usd"] = json!(round_usd(saved));
    routed["savings_pct"] = json!(pct(saved, r.before.usd));
    let mut untouched = u.summary();
    untouched["cost_usd"] = json!(round_usd(u.before.usd));
    json!({
        "baseline_cost_usd":round_usd(before),"simulated_cost_usd":round_usd(after),
        "cost_delta_usd":round_usd(after-before),"savings_usd":round_usd(before-after),
        "savings_pct":pct(before-after,before),"cost_change_pct":pct(after-before,before),
        "cache_preservation":{
            "baseline_cost_uncached_usd":round_usd(r.before.baseline+u.before.baseline),
            "simulated_cost_uncached_usd":(!by_task).then(||round_usd(r.after.baseline+u.before.baseline)),
            "baseline_cache_savings_usd":round_usd(r.before.savings+u.before.savings),
            "simulated_cache_savings_usd":(!by_task).then(||round_usd(r.after.savings+u.before.savings))
        },
        "routed":routed,"untouched":untouched
    })
}

pub(super) fn simulate(
    p: &Params,
    sessions: &[Session],
    roles: &[&str],
    lineage: bool,
    cat: &Catalog,
    rows: &[Value],
) -> Value {
    let capable = enabled(p);
    let providers: HashSet<_> = cat.models().into_iter().map(|(p, _)| p).collect();
    let src = Target::resolve(
        &p["source_model"],
        p.get("source_provider"),
        &providers,
        cat,
    );
    let dest = Target::resolve(
        &p["destination_model"],
        p.get("destination_provider"),
        &providers,
        cat,
    );
    let identity = src.name.is_some() && src.name == dest.name && src.provider == dest.provider;
    let role = p.get("role").map_or("all", String::as_str);
    let mut reasons: Vec<String> = Vec::new();
    if sessions.is_empty() {
        reasons.push("no_usage_data".into())
    }
    if !src.constrained && src.status == "ambiguous" {
        reasons.push("ambiguous_source_model".into());
    }
    if dest.status != "known" {
        reasons.push(format!("{}_destination_model", dest.status))
    }
    let missing_lineage = !lineage && role != "all";
    if missing_lineage {
        reasons.push("missing_lineage".into())
    }
    let early = !reasons.is_empty();
    let index = aa::TaskCostIndex::new(if identity { &[] } else { rows });
    let mut bench = Benchmark::default();
    let mut quotes = Quotes {
        catalog: cat,
        rates: HashMap::new(),
    };
    let mut routed = Bucket::default();
    let mut untouched = Bucket::default();
    let mut excluded = Exclusions::default();
    let mut raw = BTreeSet::new();
    let mut baseline = 0.;
    let mut known = true;
    let mut unavailable = false;

    for (i, (s, observed_role)) in sessions.iter().zip(roles).enumerate() {
        for e in &s.events {
            let matched = src.matches(e);
            if let Some(reason) = reasons.first() {
                excluded.record(i, e, reason, missing_lineage && matched);
                continue;
            }
            if role != "all" && *observed_role == "unknown" {
                excluded.record(i, e, "unknown_lineage", matched);
                continue;
            }
            let selected = matched && (role == "all" || role == *observed_role);
            if !e.reported
                && matches!(
                    e.status.as_ref(),
                    "unknown" | "ambiguous" | "unpriced" | "unavailable"
                )
            {
                excluded.record(
                    i,
                    e,
                    if selected {
                        "unknown_source_price"
                    } else {
                        "unknown_price"
                    },
                    selected,
                );
                continue;
            }
            if !selected {
                untouched.add(i, e);
                add_cost(&mut untouched.before, e.cost);
                continue;
            }
            let simulated = if identity {
                e.cost
            } else if let Some(cost) = quotes.destination(&dest, e) {
                cost
            } else {
                unavailable = true;
                excluded.record(i, e, "unknown_price", true);
                continue;
            };
            if capable || index.row_count > 0 {
                let api = quotes.api(e);
                if index.row_count > 0 && !bench.unknown {
                    bench.add(&mut quotes, &dest, e, api)
                }
                if capable {
                    raw.insert((e.provider.as_ref(), e.model.as_ref()));
                    if let Some(cost) = api {
                        baseline += cost.usd
                    } else {
                        known = false
                    }
                }
            }
            routed.add(i, e);
            add_cost(&mut routed.before, e.cost);
            add_cost(&mut routed.after, simulated);
        }
    }

    let matched = routed.sessions != 0;
    let ok = !(early
        || !matched && (unavailable || excluded.by_reason.contains_key("unknown_source_price")));
    if !early {
        for reason in ["unknown_source_price", "unknown_price", "unknown_lineage"] {
            if excluded.by_reason.contains_key(reason) {
                reasons.push(reason.into());
            }
        }
        if ok && !matched {
            reasons.push("no_matching_usage".into())
        }
    }
    let partial = excluded.all.sessions > 0;
    let status = if !ok {
        "insufficient_input"
    } else if partial {
        "partial"
    } else if !matched {
        "no_matching_usage"
    } else {
        "ok"
    };
    let estimate = ok.then(|| bench.estimate(&index, &mut routed, identity, &src, &dest));
    let by_task = estimate.as_ref().is_some_and(|v| v["method"] == "task");
    let mut result = scenario_totals(&routed, &untouched, by_task);
    let mut destination = dest.describe();
    destination["rates"] = dest
        .name
        .as_ref()
        .and_then(|s| cat.adjusted_rates(&dest.provider, s, None, None))
        .unwrap_or(Value::Null);
    result["ok"] = ok.into();
    result["status"] = status.into();
    result["reasons"] = json!(reasons);
    result["role"] = role.into();
    result["source"] = src.describe();
    result["destination"] = destination;
    result["is_identity"] = identity.into();
    result["lineage_available"] = lineage.into();
    result["data_source"] = if sessions.is_empty() {
        "none"
    } else {
        "sessions"
    }
    .into();
    result["excluded"] = excluded.summary();
    result["cost_complete"] = (ok && !partial).into();
    if let Some(estimate) = estimate {
        result["estimate"] = estimate;
    }
    if capable {
        let names: Vec<_> = raw
            .into_iter()
            .map(|(provider, model)| (provider.to_owned(), bare(model, &providers).0.to_owned()))
            .collect();
        let subset: Vec<_> = reasons
            .iter()
            .filter(|r| excluded.assessment.contains(*r))
            .cloned()
            .collect();
        result["assessment"] = capability::assess(
            p,
            &src.provider,
            src.bare,
            &dest.provider,
            dest.bare,
            &names,
            baseline,
            known,
            if subset.is_empty() { &reasons } else { &subset },
            matched,
            !excluded.assessment.is_empty(),
        );
    }
    result
}
