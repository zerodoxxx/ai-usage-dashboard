//! Render dashboard representations from a common, transactionally consistent read.
use crate::{
    aggregate, cache::Revision, compare, groups, period, pricing::Catalog, store, types::*,
};
use chrono::Days;
use serde_json::{Map, Value, json};
use std::{collections::BTreeSet, path::Path};

#[derive(Clone, Debug, Eq, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct Query {
    pub tool: String,
    pub range: String,
    pub start: Option<String>,
    pub end: Option<String>,
    pub view: String,
    pub bounds: bool,
    pub breakdown: bool,
    pub deferred: BTreeSet<String>,
}

pub fn canonical(tool: &str) -> Result<&'static str, String> {
    let name = tool.trim().to_ascii_lowercase().replace(['_', ' '], "-");
    let name = name
        .split('-')
        .filter(|s| !s.is_empty())
        .collect::<Vec<_>>()
        .join("-");
    Ok(match name.as_str() {
        "" | "all" => "all",
        "codex" | "openai-codex" | "codex-cli" => "codex",
        "claude-code" | "claude" | "anthropic" | "cc" => "claude-code",
        "antigravity" | "agy" | "antigravity-cli" => "antigravity",
        _ => {
            return Err(format!(
                "Unsupported tool: '{tool}'. Expected one of: all, codex, antigravity, claude-code."
            ));
        }
    })
}
impl Query {
    pub fn parse(p: &Params, staged: bool) -> Result<Self, String> {
        let tool = canonical(p.get("tool").map_or("all", String::as_str))?.to_owned();
        let range = p
            .get("time_range")
            .map_or("30d", String::as_str)
            .trim()
            .to_lowercase();
        let range = if range.is_empty() {
            "all".to_owned()
        } else {
            range
        };
        let view = p.get("view").map_or("full", String::as_str);
        let bill = view == "bill";
        if bill
            && (tool != "all"
                || range != "month"
                || p.contains_key("start")
                || p.contains_key("end"))
        {
            return Err(
                "The bill view is available only for the all-tools month without custom dates."
                    .into(),
            );
        }
        let mut deferred = BTreeSet::new();
        if staged {
            let raw = if bill {
                "comparison,heatmap,session_groups"
            } else {
                p.get("defer").map_or("", String::as_str)
            };
            for token in raw.split(',').map(str::trim).filter(|v| !v.is_empty()) {
                if !matches!(token, "heatmap" | "comparison" | "session_groups") {
                    return Err(format!(
                        "Unsupported defer value: '{token}'. Expected one of: comparison, heatmap, session_groups."
                    ));
                }
                deferred.insert(token.to_owned());
            }
        }
        if range == "all" || range == "custom" && p.contains_key("end") {
            deferred.clear()
        }
        Ok(Self {
            tool,
            range,
            start: p.get("start").cloned(),
            end: p.get("end").cloned(),
            view: if bill && !staged {
                "summary".into()
            } else {
                view.into()
            },
            bounds: !bill && p.get("include_window_bounds").is_none_or(|v| v == "true"),
            breakdown: bill || p.get("include_cost_breakdown").is_some_and(|v| v == "true"),
            deferred,
        })
    }
    pub fn window(&self, now: Time) -> Result<Window, String> {
        period::window(&self.range, self.start.as_deref(), self.end.as_deref(), now)
    }
    /// A staged bill and its follow-up should not scan the same month's events twice.
    pub fn details(&self) -> Self {
        let mut details = self.clone();
        details.view = "summary".into();
        details.deferred.remove("heatmap");
        details
    }
}

fn subset(value: &Value, fields: &[&str]) -> Value {
    Value::Object(
        fields
            .iter()
            .map(|field| ((*field).to_owned(), value[*field].clone()))
            .collect(),
    )
}
fn map_items(v: &Value, keys: &[&str]) -> Vec<Value> {
    v.as_array()
        .into_iter()
        .flatten()
        .map(|x| subset(x, keys))
        .collect()
}
pub(crate) fn projection(analytics: &Value) -> Value {
    subset(
        analytics,
        &[
            "monthly_projection_usd",
            "projected_30d_usd",
            "projection_basis",
        ],
    )
}
fn bill(details: &Value) -> Value {
    let mut result = subset(
        details,
        &["tool", "time_range", "timezone", "store", "summary"],
    );
    result["view"] = "bill".into();
    result["analytics"] = projection(&details["analytics"]);
    let models = map_items(
        &details["models"],
        &[
            "key",
            "model",
            "tool",
            "provider",
            "total_tokens",
            "cached_input",
            "call_count",
            "est_cost_cached_usd",
            "estimated",
            "token_source",
            "unpriced",
            "priced",
            "cost_available",
            "tools",
        ],
    );
    let timeline = map_items(
        &details["timeline"],
        &["date", "total_tokens", "cost_cached_usd", "call_count"],
    );
    let mut by_model = Map::new();
    let mut index = Map::new();
    for model in &models {
        let Some(k) = model["key"].as_str() else {
            continue;
        };
        index.insert(k.to_owned(), details["model_index"][k].clone());
        by_model.insert(
            k.to_owned(),
            Value::Array(map_items(
                &details["timeline_by_model"][k],
                &["total_tokens", "cached_input"],
            )),
        );
    }
    result["landing"] = json!({"models":models,"timeline":timeline,"model_index":index,"timeline_by_model":by_model});
    result
}

fn tool_costs(sessions: &[Session]) -> Value {
    // Preserve last occurrence ordering, which determines the donut label.
    let mut totals: Vec<(&str, &str, i64, f64)> = vec![];
    for s in sessions {
        let tool = s.row["tool"].as_str().unwrap_or_default();
        let provider = s.row["provider"].as_str().unwrap_or_default();
        let (_, _, tokens, usd) = totals
            .iter()
            .position(|v| v.0 == tool && v.1 == provider)
            .map(|i| totals.remove(i))
            .unwrap_or((tool, provider, 0, 0.0));
        totals.push((
            tool,
            provider,
            tokens + s.row["total_tokens"].as_i64().unwrap_or_default(),
            usd + s.row["cost_cached_usd"].as_f64().unwrap_or_default(),
        ));
    }
    Value::Array(totals.into_iter().map(|(tool,provider,tokens,usd)|
        json!({"tool":tool,"provider":provider,"total_tokens":tokens,"cost_cached_usd":usd})).collect())
}
fn round_fields(row: &mut Value, names: &[&str]) {
    for field in names {
        if let Some(cost) = row[*field].as_f64() {
            row[*field] = round_usd(cost).into()
        }
    }
}
fn round_costs(data: &mut Value) {
    round_fields(
        &mut data["summary"],
        &[
            "cost_cached_usd",
            "cost_uncached_usd",
            "savings_usd",
            "total_cost_usd",
        ],
    );
    if let Some(rows) = data["models"].as_array_mut() {
        for row in rows {
            round_fields(
                row,
                &[
                    "est_cost_cached_usd",
                    "est_cost_uncached_usd",
                    "est_savings_usd",
                ],
            );
        }
    }
}
fn activity(s: &Session) -> &str {
    ["activity_at", "created_at", "start_time"]
        .iter()
        .find_map(|k| s.row[*k].as_str())
        .unwrap_or("")
}

/// The worker can hand a priced month to the immediately following details
/// request. No SQLite transaction or per-call data goes to the parent.
pub(crate) struct Month {
    details: Query,
    revision: Revision,
    window: Window,
    sessions: Vec<Session>,
}

impl Month {
    fn start(
        path: &Path,
        catalog: &Catalog,
        q: &Query,
        window: &Window,
        staged: &mut Option<Self>,
    ) -> Result<Value, String> {
        let now = window.end;
        let revision = Revision::current(path, now);
        let health = store::health(path);
        let readable = health["readable"] == true;
        #[cfg(any(target_os = "macos", target_os = "linux"))]
        if readable
            && let Some(hit) = crate::cache::month::read(path, &revision, catalog, window, &health)
            && store::discover(path, catalog)
            && revision == Revision::current(path, now)
        {
            return Ok(hit);
        }

        // A clock-skewed event later today can enter the month without a
        // write. Check today's tail before deciding whether to cache the bill.
        let day = now.date_naive().to_string();
        let through_today = Window {
            end: period::window("custom", Some(&day), Some(&day), now)?.end,
            ..window.clone()
        };
        let mut sessions = if readable {
            store::load(path, &q.tool, &through_today, catalog)?
        } else {
            Vec::new()
        };
        let future = sessions
            .iter()
            .flat_map(|s| &s.events)
            .any(|e| e.at.is_some_and(|at| at > now));
        if future {
            store::narrow(&mut sessions, window);
        }
        sessions.sort_by(|a, b| activity(b).cmp(activity(a)));
        let mut data = aggregate::landing(&sessions, window);
        data["analytics"] = period::analytics(
            "month",
            window,
            &data["summary"],
            &data["timeline"],
            &sessions,
        );
        data["store"] = health;
        data["time_range"] = "month".into();
        #[cfg(any(target_os = "macos", target_os = "linux"))]
        let cost = data["summary"]["cost_cached_usd"]
            .as_f64()
            .unwrap_or_default();
        round_costs(&mut data);
        let result = bill(&data);
        if readable && !future {
            #[cfg(any(target_os = "macos", target_os = "linux"))]
            crate::cache::month::write(path, &revision, catalog, now, cost, &result);
            *staged = Some(Self {
                details: q.details(),
                revision,
                window: window.clone(),
                sessions,
            });
        }
        Ok(result)
    }

    fn resume(
        self,
        q: &Query,
        path: &Path,
        prices: &Catalog,
        now: Time,
        calendar: &Window,
    ) -> Result<Option<(Vec<Session>, Value)>, String> {
        if self.details != *q || self.revision != Revision::current(path, now) {
            return Ok(None);
        }
        // Earlier days of the rolling calendar weren't needed by the bill.
        // Never combine two snapshots if a writer intervened during this read.
        let mut older = Vec::new();
        if calendar.start < self.window.start {
            let prefix = Window {
                start: calendar.start,
                end: self.window.start.expect("monthly bill has a start"),
                inclusive: false,
            };
            older = store::load(path, &q.tool, &prefix, prices)?;
            if self.revision != Revision::current(path, now) {
                return Ok(None);
            }
        }
        let extra = aggregate::calendar_extra(&older, &q.tool, &self.window, calendar);
        Ok(Some((self.sessions, extra)))
    }
}

pub fn usage(
    path: &Path,
    catalog: &Catalog,
    q: &Query,
    now: Time,
    window: &Window,
    page_cache: Option<&mut Option<groups::PackedRows>>,
    staged: &mut Option<Month>,
) -> Result<Value, String> {
    if q.view == "bill" {
        *staged = None;
        return Month::start(path, catalog, q, window, staged);
    }
    let previous = if q.deferred.contains("comparison") {
        None
    } else {
        period::previous(&q.range, window, now)
    };
    let calendar = if q.deferred.contains("heatmap") {
        None
    } else {
        let day = now
            .date_naive()
            .checked_sub_days(Days::new(29))
            .unwrap()
            .to_string();
        Some(period::window("custom", Some(&day), None, now)?)
    };
    let mut cover = window.clone();
    for span in previous.iter().chain(calendar.iter()) {
        cover.start = cover.start.min(span.start);
        cover.end = cover.end.max(span.end);
    }
    let health = store::health(path);
    let resumed = match (staged.take(), calendar.as_ref()) {
        (Some(month), Some(cal)) if health["readable"] == true => {
            month.resume(q, path, catalog, now, cal)?
        }
        _ => None,
    };
    let (mut sessions, extra) = if let Some((sessions, extra)) = resumed {
        cover = window.clone();
        (sessions, Some(extra))
    } else {
        let sessions = if health["readable"] == true {
            store::load(path, &q.tool, &cover, catalog)?
        } else {
            Vec::new()
        };
        let extra = calendar
            .as_ref()
            .map(|cal| aggregate::calendar_extra(&sessions, &q.tool, window, cal));
        (sessions, extra)
    };
    let prior = if let Some(p) = &previous {
        Some(store::partition(&mut sessions, window, p))
    } else {
        if cover.start != window.start || cover.end != window.end {
            store::narrow(&mut sessions, window)
        }
        None
    };
    if let Some(slot) = page_cache
        && slot.is_none()
        && health["readable"] == true
    {
        *slot = groups::PackedRows::new(sessions.iter().map(|s| &s.row));
    }
    sessions.sort_by(|a, b| activity(b).cmp(activity(a)));
    let mut data = aggregate::aggregate(&sessions, &q.tool, window);
    if let (Some(cal), Some(extra)) = (calendar.as_ref(), extra) {
        aggregate::merge_calendar(&mut data, extra, window, cal);
    }
    let mut analytics = period::analytics(
        &q.range,
        window,
        &data["summary"],
        &data["timeline"],
        &sessions,
    );
    if let (Some(prev), Some(mut earlier)) = (previous, prior) {
        earlier.sort_by(|a, b| activity(b).cmp(activity(a)));
        let prior = aggregate::aggregate(&earlier, &q.tool, &prev);
        analytics["comparison"] = compare::comparison(
            &q.range, &data, &prior, window, &prev, now, &sessions, &earlier, catalog,
        );
    }
    // No per-call data is needed by the session group or response renderer.
    for s in &mut sessions {
        s.events = Vec::new();
    }
    if !q.deferred.contains("session_groups") {
        let rows: Vec<_> = sessions.iter().map(|s| &s.row).collect();
        let group = groups::analytics(&rows, path, &data["summary"]);
        if let Value::Object(fields) = group {
            analytics.as_object_mut().unwrap().extend(fields);
        }
    }
    if !q.bounds {
        let map = analytics.as_object_mut().unwrap();
        map.remove("window_start");
        map.remove("window_end");
    }
    if !q.breakdown {
        data["summary"]
            .as_object_mut()
            .unwrap()
            .remove("cost_split_usd");
    }
    if !q.deferred.is_empty() {
        data["deferred"] = json!(q.deferred);
    }
    round_costs(&mut data);
    data["analytics"] = analytics;
    data["store"] = health;
    data["time_range"] = q.range.as_str().into();
    if q.view == "full" {
        data["sessions"] = Value::Array(sessions.into_iter().map(|s| s.row).collect());
    } else {
        data["tool_costs"] = tool_costs(&sessions);
    }
    data["pricing"] = catalog.payload();
    Ok(data)
}
