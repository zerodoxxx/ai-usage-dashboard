//! Aggregate the selected, already-priced sessions without expanding each call into JSON.
use crate::types::*;
use chrono::{Datelike, Duration, NaiveDate, Timelike};
use serde_json::{Map, Value, json};
use std::collections::{BTreeSet, HashMap};

#[cfg(test)]
#[path = "aggregate/tests.rs"]
mod tests;

const WEEK: [&str; 7] = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];

// Match the dashboard's decimal rounding (including ties) for display metrics.
fn decimal(value: f64, places: usize) -> f64 {
    format!("{value:.places$}").parse().unwrap_or(value)
}
fn hit(t: Tokens) -> f64 {
    if t.input() > 0 {
        decimal(t.cached as f64 / t.input() as f64 * 100., 2)
    } else {
        0.
    }
}

#[derive(Default)]
struct Bucket {
    t: Tokens,
    calls: i64,
    total: i64,
    cost: Cost,
    sessions: usize,
    last_session: Option<usize>,
}
impl Bucket {
    fn add(&mut self, e: &Event, index: usize) {
        self.calls += e.calls;
        self.total += e.tokens.total();
        self.t.uncached += e.tokens.uncached;
        self.t.cached += e.tokens.cached;
        self.t.output += e.tokens.output;
        self.t.reasoning += e.tokens.reasoning;
        self.t.writes += e.tokens.writes;
        self.cost.usd += e.cost.usd;
        self.cost.baseline += e.cost.baseline;
        self.cost.savings += e.cost.savings;
        // Store visits each session once; even interleaved dates need no set of IDs.
        if self.last_session != Some(index) {
            self.sessions += 1;
            self.last_session = Some(index);
        }
    }
    fn row(&self) -> Value {
        json!({
          "total_tokens":self.total,"call_count":self.calls,"session_count":self.sessions,
          "cached_input":self.t.cached,"uncached_input":self.t.uncached,"cache_write":self.t.writes,
          "total_input":self.t.input(),"output":self.t.output,"reasoning_output":self.t.reasoning,
          "cache_hit_rate":hit(self.t),"cost_cached_usd":round_usd(self.cost.usd),
          "cost_uncached_usd":round_usd(self.cost.baseline),"savings_usd":round_usd(self.cost.savings)
        })
    }
}

#[derive(Default)]
struct Day {
    tokens: i64,
    cached: i64,
    calls: i64,
    cost: f64,
}
impl Day {
    fn add(&mut self, e: &Event) {
        self.tokens += e.tokens.total();
        self.cached += e.tokens.cached;
        self.calls += e.calls;
        self.cost += e.cost.usd;
    }
    fn row(&self, model: bool) -> Value {
        let mut row =
            json!({"total_tokens":self.tokens,"call_count":self.calls,"cost_cached_usd":self.cost});
        if model {
            row["cached_input"] = self.cached.into();
        }
        row
    }
}
type Series = HashMap<NaiveDate, Day>;
fn aligned(days: &[NaiveDate], series: &Series, model: bool) -> Value {
    let empty = Day::default();
    Value::Array(
        days.iter()
            .map(|d| series.get(d).unwrap_or(&empty).row(model))
            .collect(),
    )
}

#[derive(Default)]
struct Metrics<'a> {
    rates: Vec<f64>,
    output: i64,
    seconds: f64,
    ttft: Vec<f64>,
    kinds: BTreeSet<&'a str>,
}
fn percentile(values: &[f64], fraction: f64, digits: usize) -> Option<f64> {
    if values.is_empty() {
        return None;
    }
    let pos = (values.len() - 1) as f64 * fraction;
    let lo = pos.floor() as usize;
    let hi = pos.ceil() as usize;
    let result = if fraction == 0.5 {
        (values[lo] + values[hi]) * 0.5
    } else {
        values[lo] + (values[hi] - values[lo]) * (pos - lo as f64)
    };
    Some(decimal(result, digits))
}
impl<'a> Metrics<'a> {
    fn add(&mut self, e: &'a Event) {
        if let Some((output, duration)) = e.timing {
            self.output += output;
            self.seconds += duration;
            self.rates.push(output as f64 / duration);
        }
        if let Some((seconds, kind)) = &e.ttft {
            self.ttft.push(*seconds);
            self.kinds.insert(kind);
        }
    }
    fn write(&mut self, row: &mut Value) {
        self.rates.sort_unstable_by(f64::total_cmp);
        self.ttft.sort_unstable_by(f64::total_cmp);
        row["tps_calls"] = self.rates.len().into();
        row["tps_output_tokens"] = self.output.into();
        row["tps_duration_seconds"] = decimal(self.seconds, 6).into();
        row["tps"] = if self.seconds > 0. {
            decimal(self.output as f64 / self.seconds, 1).into()
        } else {
            Value::Null
        };
        row["tps_status"] = if self.rates.is_empty() {
            "unavailable"
        } else {
            "approximate"
        }
        .into();
        row["ttft_samples"] = self.ttft.len().into();
        row["ttft_kinds"] = json!(self.kinds);
        row["ttft_status"] = if self.ttft.is_empty() {
            "unavailable"
        } else if self.kinds.len() == 1 && self.kinds.contains("recorded") {
            "recorded"
        } else {
            "approximate"
        }
        .into();
        for (label, p) in [("median", 0.5), ("p10", 0.1), ("p90", 0.9)] {
            row[format!("tps_{label}")] = percentile(&self.rates, p, 1).into();
            row[format!("ttft_{label}_seconds")] = percentile(&self.ttft, p, 3).into();
        }
    }
}

#[derive(Default)]
struct Model<'a> {
    provider: &'a str,
    name: &'a str,
    tool: &'a str,
    token_source: &'a str,
    totals: Bucket,
    by_tool: Vec<(&'a str, Day)>,
    days: Series,
    measured: Metrics<'a>,
    reported: bool,
    estimated: bool,
    unavailable: bool,
    missing_reason: usize,
}
const MISSING: [&str; 4] = ["unavailable", "unknown", "unpriced", "ambiguous"];
impl<'a> Model<'a> {
    fn add(&mut self, e: &'a Event, id: usize, tool: &'a str, source: &'a str, timing: bool) {
        self.token_source = if self.token_source.is_empty() {
            source
        } else if self.token_source != source {
            "mixed"
        } else {
            source
        };
        self.totals.add(e, id);
        if timing {
            self.measured.add(e);
        }
        if e.reported {
            self.reported = true;
        } else if e.status.as_ref() == "known" {
            self.estimated = true;
        } else {
            self.unavailable = true;
            self.missing_reason = self.missing_reason.max(
                MISSING
                    .iter()
                    .position(|s| *s == e.status.as_ref())
                    .unwrap_or(0),
            );
        }
        if let Some((_, share)) = self.by_tool.iter_mut().find(|(name, _)| *name == tool) {
            share.add(e);
        } else {
            let mut d = Day::default();
            d.add(e);
            self.by_tool.push((tool, d));
        }
    }
    fn key(&self) -> String {
        format!("{}|{}", self.provider, self.name)
    }
    fn render(&mut self, key: &str, timing: bool) -> Value {
        let has_price = self.reported || self.estimated;
        let (status, source) =
            if (self.reported && self.estimated) || (self.unavailable && has_price) {
                ("mixed", "mixed")
            } else if self.reported {
                ("reported", "reported")
            } else if self.estimated {
                ("known", "estimated")
            } else {
                (MISSING[self.missing_reason], "unavailable")
            };
        let totals = &self.totals;
        let cost = if has_price {
            totals.cost
        } else {
            Cost::default()
        };
        self.by_tool
            .sort_by_key(|(_, v)| std::cmp::Reverse(v.tokens));
        let mut cumulative = 0.;
        let mut last = 0.;
        let mut tools = Vec::with_capacity(self.by_tool.len());
        for (i, (tool, share)) in self.by_tool.iter().enumerate() {
            cumulative += share.cost;
            // Round the running subtotal so the last share consumes the rounding remainder.
            let next = if !has_price {
                0.
            } else if i + 1 == self.by_tool.len() {
                round_usd(cost.usd)
            } else {
                round_usd(cumulative)
            };
            tools.push(json!({
                "tool": tool, "total_tokens": share.tokens, "call_count": share.calls,
                "cost_cached_usd": round_usd(next-last)
            }));
            last = next;
        }
        let token_source = match self.token_source {
            "estimated" => "estimated",
            "reported" => "reported",
            _ => "mixed",
        };
        let mut row = json!({
           "key":key,"tool":self.tool,"model":self.name,"provider":self.provider,"canonical_model":self.name,
           "session_count":totals.sessions,"call_count":totals.calls,"total_tokens":totals.total,
           "uncached_input":totals.t.uncached,"cached_input":totals.t.cached,"cache_write":totals.t.writes,
           "output":totals.t.output,"reasoning_output":totals.t.reasoning,"total_input":totals.t.input(),
           "cache_hit_rate":hit(totals.t),"est_cost_cached_usd":cost.usd,"est_cost_uncached_usd":cost.baseline,
           "est_savings_usd":cost.savings,"pricing_status":status,"cost_source":source,"cost_available":!self.unavailable,
           "priced":!self.unavailable,"unpriced":self.unavailable,"estimated":token_source=="estimated","token_source":token_source,
        });
        row["tools"] = Value::Array(tools);
        if timing {
            self.measured.write(&mut row);
        }
        row
    }
}

// Python's sum() uses compensated summation for the session-level costs.
#[derive(Default, Copy, Clone)]
struct Sum {
    hi: f64,
    lo: f64,
}
impl Sum {
    fn add(&mut self, v: f64) {
        let next = self.hi + v;
        self.lo += if self.hi.abs() >= v.abs() {
            (self.hi - next) + v
        } else {
            (v - next) + self.hi
        };
        self.hi = next;
    }
    fn value(self) -> f64 {
        self.hi + self.lo
    }
}
#[derive(Default)]
struct Summary {
    totals: Bucket,
    usd: Sum,
    baseline: Sum,
    savings: Sum,
    covered: i64,
    estimated: i64,
    unknown: i64,
}
impl Summary {
    fn coverage(&mut self, n: i64, source: &str) {
        self.covered += n;
        match source {
            "estimated" => self.estimated += n,
            "reported" => {}
            _ => self.unknown += n,
        }
    }
    fn session(&mut self, s: &Session) {
        let count = |key: &str| s.row[key].as_i64().unwrap_or(0);
        let cost = |key: &str| s.row[key].as_f64().unwrap_or(0.);
        let b = &mut self.totals;
        b.sessions += 1;
        b.total += count("total_tokens");
        b.calls += count("call_count");
        b.t.uncached += count("uncached_input");
        b.t.cached += count("cached_input");
        b.t.writes += count("cache_write");
        b.t.output += count("output");
        b.t.reasoning += count("reasoning_output");
        self.usd.add(cost("cost_cached_usd"));
        self.baseline.add(cost("cost_uncached_usd"));
        self.savings.add(cost("savings_usd"));
        for (to, from) in b.cost.split.iter_mut().zip(s.split) {
            *to += from;
        }
    }
    fn render(self, mut missing: Vec<&str>) -> Value {
        missing.sort_unstable();
        let mut row = self.totals.row();
        row["cost_cached_usd"] = self.usd.value().into();
        row["total_cost_usd"] = self.usd.value().into();
        row["cost_uncached_usd"] = self.baseline.value().into();
        row["savings_usd"] = self.savings.value().into();
        let [read, write, input, output] = self.totals.cost.split;
        row["cost_split_usd"] =
            json!({"cache_read":read,"cache_write":write,"input":input,"output":output});
        row["unpriced_model_count"] = missing.len().into();
        row["cost_complete"] = missing.is_empty().into();
        row["unpriced_models"] = json!(missing);
        let pct = (self.covered > 0)
            .then(|| decimal(self.estimated as f64 / self.covered as f64 * 100., 2));
        row["estimate_coverage"] = json!({
            "total_tokens": self.covered, "estimated_tokens": self.estimated,
            "unknown_tokens": self.unknown, "estimated_pct": pct
        });
        row
    }
}

fn dates(window: &Window, buckets: &HashMap<NaiveDate, Bucket>) -> Vec<NaiveDate> {
    let mut end = window.end.date_naive();
    let mut start = if let Some(t) = window.start {
        t.date_naive()
    } else if let Some(&earliest) = buckets.keys().min() {
        if earliest > end {
            end = *buckets.keys().max().unwrap();
        }
        earliest
    } else {
        return vec![];
    };
    if start > end {
        std::mem::swap(&mut start, &mut end);
    }
    (0..=(end - start).num_days())
        .map(|d| start + Duration::days(d))
        .collect()
}

fn activity(s: &Session, tz: chrono_tz::Tz) -> Option<(NaiveDate, Option<usize>)> {
    for key in [
        "activity_at",
        "created_at",
        "start_time",
        "end_time",
        "date",
    ] {
        let Some(v) = s.row[key].as_str() else {
            continue;
        };
        if let Ok(t) = chrono::DateTime::parse_from_rfc3339(v) {
            let t = t.with_timezone(&tz);
            return Some((t.date_naive(), Some(t.hour() as usize)));
        }
        if let Some(d) = v.get(..10).and_then(|s| s.parse().ok()) {
            return Some((d, None));
        }
    }
    None
}

fn render_hours(hours: &[Bucket], by_weekday: bool) -> Value {
    let mut rows = Vec::with_capacity(hours.len());
    for (i, b) in hours.iter().enumerate() {
        if by_weekday {
            rows.push(json!({
                "weekday": i/24, "weekday_label": WEEK[i/24], "hour": i%24,
                "total_tokens": b.total, "call_count": b.calls, "session_count": b.sessions,
                "cost_cached_usd": round_usd(b.cost.usd)
            }));
        } else {
            let mut item = b.row();
            item["hour"] = i.into();
            item["label"] = format!("{i:02}:00").into();
            rows.push(item);
        }
    }
    Value::Array(rows)
}

#[derive(Clone, Copy, PartialEq)]
enum View {
    History,
    Calendar,
    Bill,
}

/// Main history receives sessions already sliced to the requested range.
/// The standalone calendar can also consume a wider snapshot.
fn collect<'a>(
    sessions: &'a [Session],
    tool: &'a str,
    window: &Window,
    view: View,
    reused: Option<&Window>,
) -> Value {
    let calendar_only = view == View::Calendar;
    let detailed = view == View::History;
    let mut indices: HashMap<(&str, &str), usize> = HashMap::new();
    let mut models: Vec<Model<'a>> = Vec::new();
    let mut tools: Vec<(&str, Series)> = Vec::new();
    let mut summary = Summary::default();
    let mut daily: HashMap<NaiveDate, Bucket> = HashMap::new();
    let mut hours: [Bucket; 24] = std::array::from_fn(|_| Bucket::default());
    let mut weekdays: [Bucket; 168] = std::array::from_fn(|_| Bucket::default());
    let end = window.end.date_naive();
    let start = window.start.map(|v| v.date_naive());
    let earliest = window
        .end
        .naive_local()
        .checked_sub_signed(Duration::days(3651))
        .unwrap_or(chrono::NaiveDateTime::MIN);
    let latest = window
        .end
        .naive_local()
        .checked_add_signed(Duration::days(1))
        .unwrap_or(chrono::NaiveDateTime::MAX);
    for (index, s) in sessions.iter().enumerate() {
        let session_tool = s.row["tool"].as_str().unwrap_or(tool);
        let source = s.row["token_source"].as_str().unwrap_or_else(|| {
            if s.row["estimated"] == true {
                "estimated"
            } else {
                "reported"
            }
        });
        let mut tool_idx = None;
        let mut event_total = 0;
        let mut fallback = None;
        if !calendar_only {
            summary.session(s);
        }
        for e in &s.events {
            let point = if let Some(t) = e.at {
                let local = t.naive_local();
                if local > latest || local <= earliest {
                    None
                } else {
                    Some((local.date(), Some(local.hour() as usize)))
                }
            } else {
                *fallback.get_or_insert_with(|| activity(s, window.end.timezone()))
            }
            .filter(|(d, _)| d.year() >= 2020 && (end - *d).num_days() <= 3651);
            if calendar_only
                && point.is_none_or(|(d, _)| {
                    start.is_some_and(|from| d < from)
                        || d > end
                        || reused.is_some_and(|w| complete_day(w, window, d))
                })
            {
                continue;
            }
            let provider = if e.provider.is_empty() {
                session_tool
            } else {
                e.provider.as_ref()
            };
            let name = if e.canonical.is_empty() {
                e.model.as_ref()
            } else {
                e.canonical.as_ref()
            };
            let i = *indices.entry((provider, name)).or_insert_with(|| {
                let i = models.len();
                models.push(Model {
                    provider,
                    name,
                    tool: session_tool,
                    ..Default::default()
                });
                i
            });
            let model = &mut models[i];
            if model.tool != session_tool {
                model.tool = "all";
            }
            if !calendar_only {
                model.add(e, index, session_tool, source, detailed);
                let n = e.tokens.total();
                event_total += n;
                summary.coverage(
                    n,
                    if e.source.is_empty() {
                        source
                    } else {
                        e.source.as_ref()
                    },
                );
            }
            if let Some((date, hour)) = point {
                daily.entry(date).or_default().add(e, index);
                model.days.entry(date).or_default().add(e);
                if view == View::Bill {
                    continue;
                }
                let idx = *tool_idx.get_or_insert_with(|| {
                    tools
                        .iter()
                        .position(|(name, _)| *name == session_tool)
                        .unwrap_or_else(|| {
                            tools.push((session_tool, Series::new()));
                            tools.len() - 1
                        })
                });
                tools[idx].1.entry(date).or_default().add(e);
                if detailed && let Some(hour) = hour {
                    hours[hour].add(e, index);
                    weekdays[date.weekday().num_days_from_monday() as usize * 24 + hour]
                        .add(e, index);
                }
            }
        }
        if !calendar_only {
            let residual = s.row["total_tokens"].as_i64().unwrap_or(0) - event_total;
            if residual > 0 {
                summary.coverage(residual, source);
            }
        }
    }
    let span = dates(window, &daily);
    let empty = Bucket::default();
    let timeline = Value::Array(
        span.iter()
            .map(|d| {
                let mut row = daily.get(d).unwrap_or(&empty).row();
                row["date"] = d.to_string().into();
                row
            })
            .collect(),
    );
    let mut by_model = Map::new();
    let mut by_tool = Map::new();
    let mut model_index = Map::new();
    let mut model_rows = Vec::with_capacity(models.len());
    let mut missing = Vec::new();
    let mut unpriced = Vec::new();
    if !calendar_only {
        models.sort_by_key(|m| std::cmp::Reverse(m.totals.total));
    }
    for model in &mut models {
        let key = model.key();
        model_index.insert(key.clone(), json!({"model":model.name,"tool":model.tool}));
        by_model.insert(key.clone(), aligned(&span, &model.days, true));
        if !calendar_only {
            let row = model.render(&key, detailed);
            if model.unavailable {
                unpriced.push(json!({
                    "model": model.name, "provider": model.provider, "pricing_status": row["pricing_status"]
                }));
                missing.push(model.name);
            }
            model_rows.push(row);
        }
    }
    for (name, series) in tools {
        by_tool.insert(name.to_owned(), aligned(&span, &series, false));
    }
    let mut result = Map::new();
    result.insert("model_index".into(), Value::Object(model_index));
    if calendar_only {
        result.insert("heatmap_daily".into(), timeline);
        result.insert("heatmap_by_model".into(), Value::Object(by_model));
        result.insert("heatmap_by_tool".into(), Value::Object(by_tool));
    } else {
        result.insert("tool".into(), tool.into());
        result.insert("timezone".into(), window.end.timezone().name().into());
        result.insert("summary".into(), summary.render(missing));
        result.insert("models".into(), Value::Array(model_rows));
        result.insert("timeline".into(), timeline);
        result.insert("timeline_by_model".into(), Value::Object(by_model));
        if detailed {
            result.insert("timeline_by_tool".into(), Value::Object(by_tool));
            result.insert("hourly_timeline".into(), render_hours(&hours, false));
            result.insert("weekday_hour".into(), render_hours(&weekdays, true));
            result.insert("unpriced_models".into(), Value::Array(unpriced));
        }
    }
    Value::Object(result)
}

pub fn aggregate(sessions: &[Session], tool: &str, window: &Window) -> Value {
    collect(sessions, tool, window, View::History, None)
}

pub(crate) fn landing(sessions: &[Session], window: &Window) -> Value {
    collect(sessions, "all", window, View::Bill, None)
}

pub fn heatmap(sessions: &[Session], tool: &str, window: &Window) -> Value {
    collect(sessions, tool, window, View::Calendar, None)
}

/// A model can be present in either time range. The selected window owns its display label.
pub fn merge_heatmap(data: &mut Value, mut calendar: Value) {
    let mut index = match calendar["model_index"].take() {
        Value::Object(index) => index,
        _ => Map::new(),
    };
    let n = calendar["heatmap_daily"].as_array().map_or(0, Vec::len);
    if let Some(selected) = data["model_index"].as_object() {
        for (key, description) in selected {
            index.insert(key.clone(), description.clone());
            if calendar["heatmap_by_model"].get(key).is_none() {
                calendar["heatmap_by_model"][key] =
                    Value::Array((0..n).map(|_| Day::default().row(true)).collect());
            }
        }
    }
    data["model_index"] = Value::Object(index);
    for key in ["heatmap_daily", "heatmap_by_model", "heatmap_by_tool"] {
        data[key] = calendar[key].take();
    }
}

// A rolling 24h/7d range generally starts mid-day: reusing that first
// partially selected day would omit earlier calls from the calendar.
fn complete_day(window: &Window, calendar: &Window, day: NaiveDate) -> bool {
    let Some(start) = window.start else {
        return true;
    };
    let first = start.date_naive();
    let last = window.end.date_naive();
    let covers_start = day > first || (day == first && start.time() == chrono::NaiveTime::MIN);
    let covers_end = day < last
        || day == last
            && window.inclusive
            && (window.end >= calendar.end
                || window.end.time().num_seconds_from_midnight() == 86_399
                    && window.end.timestamp_subsec_micros() == 999_999);
    covers_start && covers_end
}

/// Compute only the dates that the main timeline cannot supply. Call this
/// before discarding older calls from the source snapshot.
pub fn calendar_extra(
    sessions: &[Session],
    tool: &str,
    window: &Window,
    calendar: &Window,
) -> Value {
    let start = calendar.start.unwrap_or(calendar.end).date_naive();
    let full = complete_day(window, calendar, start)
        && complete_day(window, calendar, calendar.end.date_naive());
    collect(
        if full { &[] } else { sessions },
        tool,
        calendar,
        View::Calendar,
        Some(window),
    )
}

/// Fill the complete overlapping dates after building the main timeline.
/// Only small display rows are copied. No call-level records are cloned.
pub fn merge_calendar(data: &mut Value, mut extra: Value, window: &Window, calendar: &Window) {
    let len = extra["heatmap_daily"].as_array().map_or(0, Vec::len);
    let Some(start) = calendar.start.map(|d| d.date_naive()) else {
        merge_heatmap(data, extra);
        return;
    };
    let mut overlap = Vec::with_capacity(len);
    for (i, row) in data["timeline"]
        .as_array()
        .into_iter()
        .flatten()
        .enumerate()
    {
        let Some(day) = row["date"]
            .as_str()
            .and_then(|s| s.parse::<NaiveDate>().ok())
        else {
            continue;
        };
        let day_idx = (day - start).num_days();
        if day_idx < 0 || day_idx as usize >= len || !complete_day(window, calendar, day) {
            continue;
        }
        let j = day_idx as usize;
        extra["heatmap_daily"][j] = row.clone();
        overlap.push((i, j));
    }
    for (src, dst, is_model) in [
        ("timeline_by_tool", "heatmap_by_tool", false),
        ("timeline_by_model", "heatmap_by_model", true),
    ] {
        for (key, series) in data[src].as_object().into_iter().flatten() {
            if !is_model
                && window.start.is_some()
                && !overlap.iter().any(|&(i, _)| {
                    let row = &series[i];
                    row["total_tokens"].as_i64().unwrap_or(0) > 0
                        || row["call_count"].as_i64().unwrap_or(0) > 0
                        || row["cost_cached_usd"].as_f64().unwrap_or(0.) != 0.
                })
            {
                continue;
            }
            if extra[dst].get(key).is_none() {
                extra[dst][key] =
                    Value::Array((0..len).map(|_| Day::default().row(is_model)).collect());
            }
            for &(i, j) in &overlap {
                extra[dst][key][j] = series[i].clone();
            }
        }
    }
    merge_heatmap(data, extra);
}
