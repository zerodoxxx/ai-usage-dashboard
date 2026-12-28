use crate::types::{Session, Time, Window, iso, round_usd};
use chrono::{Datelike, Duration, LocalResult, NaiveDate, NaiveDateTime, TimeZone};
use chrono_tz::Tz;
use serde_json::{Value, json};

/// Resolve the same system and environment timezone as the Python dashboard.
pub fn timezone() -> Tz {
    let from_env = ["AI_USAGE_TIMEZONE", "TZ"]
        .into_iter()
        .filter_map(|name| std::env::var(name).ok())
        .map(|value| value.trim().trim_start_matches(':').trim().to_owned())
        .find(|value| !value.is_empty());
    let name = from_env
        .or_else(|| {
            std::fs::canonicalize("/etc/localtime").ok().and_then(|p| {
                let s = p.to_string_lossy().into_owned();
                s.split_once("zoneinfo/").map(|(_, tz)| tz.to_owned())
            })
        })
        .or_else(|| {
            std::fs::read_to_string("/etc/timezone")
                .ok()
                .map(|s| s.trim().to_owned())
        });
    name.and_then(|s| s.parse().ok()).unwrap_or(chrono_tz::UTC)
}

/// Attach a zone to a wall clock time, choosing the first occurrence of a fold.
/// Gaps are advanced using the offset before the transition, as Python's
/// zoneinfo does when its default fold value is used.
fn local(tz: Tz, naive: NaiveDateTime) -> Time {
    match tz.from_local_datetime(&naive) {
        LocalResult::Single(t) => t,
        LocalResult::Ambiguous(first, _) => first,
        LocalResult::None => {
            let before = (1..=172_800)
                .find_map(|s| {
                    tz.from_local_datetime(&(naive - Duration::seconds(s)))
                        .earliest()
                })
                .expect("timezone has no valid instant in preceding two days");
            use chrono::Offset;
            tz.from_utc_datetime(
                &(naive - Duration::seconds(before.offset().fix().local_minus_utc() as i64)),
            )
        }
    }
}

fn midnight(tz: Tz, d: NaiveDate) -> Time {
    local(tz, d.and_hms_opt(0, 0, 0).expect("valid midnight"))
}
fn last_day(year: i32, month: u32) -> u32 {
    let (y, m) = if month == 12 {
        (year + 1, 1)
    } else {
        (year, month + 1)
    };
    (NaiveDate::from_ymd_opt(y, m, 1).expect("valid next month") - Duration::days(1)).day()
}

pub fn window(
    range: &str,
    start: Option<&str>,
    end: Option<&str>,
    now: Time,
) -> Result<Window, String> {
    let normalized = if range.is_empty() {
        "all".to_owned()
    } else {
        range.trim().to_lowercase()
    };
    let range = normalized.as_str();
    let tz = now.timezone();
    let mut until = now;
    let cutoff = match range {
        "all" => None,
        "month" => Some(midnight(
            tz,
            NaiveDate::from_ymd_opt(now.year(), now.month(), 1).unwrap(),
        )),
        "today" => Some(midnight(tz, now.date_naive())),
        "30d" => Some(now - Duration::days(30)),
        "7d" => Some(now - Duration::days(7)),
        "24h" => Some(now - Duration::hours(24)),
        "custom" => {
            let from = start
                .filter(|s| !s.is_empty())
                .ok_or("Custom time range requires a 'start' query parameter (YYYY-MM-DD).")?;
            let d = NaiveDate::parse_from_str(from.trim(), "%Y-%m-%d").map_err(|_| {
                format!("Invalid custom start date: '{from}'. Expected format YYYY-MM-DD.")
            })?;
            let from_time = midnight(tz, d);
            if let Some(value) = end.filter(|s| !s.is_empty()) {
                let d = NaiveDate::parse_from_str(value.trim(), "%Y-%m-%d").map_err(|_| {
                    format!("Invalid custom end date: '{value}'. Expected format YYYY-MM-DD.")
                })?;
                until = local(tz, d.and_hms_micro_opt(23, 59, 59, 999_999).unwrap());
            }
            if from_time > until {
                return Err(if let Some(to) = end.filter(|s| !s.is_empty()) {
                    format!("Invalid custom range: start date '{from}' is after end date '{to}'.")
                } else {
                    format!("Invalid custom range: start date '{from}' is after the current time.")
                });
            }
            Some(from_time)
        }
        _ => {
            return Err(format!(
                "Unsupported time range: '{range}'. Expected one of: all, month, today, 30d, 7d, 24h, custom."
            ));
        }
    };
    Ok(Window {
        start: cutoff,
        end: until,
        inclusive: true,
    })
}

pub fn previous(range: &str, window: &Window, _now: Time) -> Option<Window> {
    let cutoff = window.start?;
    let current = window.end;
    let tz = current.timezone();
    let (from, until) = match range {
        "today" => {
            let naive = current.naive_local() - Duration::days(1);
            let end = local(tz, naive);
            (midnight(tz, naive.date()), end)
        }
        "month" => {
            let (y, m) = if current.month() == 1 {
                (current.year() - 1, 12)
            } else {
                (current.year(), current.month() - 1)
            };
            let start = midnight(tz, NaiveDate::from_ymd_opt(y, m, 1)?);
            let end = if current.day() > last_day(y, m) {
                cutoff
            } else {
                local(
                    tz,
                    NaiveDate::from_ymd_opt(y, m, current.day())?.and_time(current.time()),
                )
            };
            (start, end)
        }
        _ => (cutoff - (current - cutoff), cutoff),
    };
    Some(Window {
        start: Some(from),
        end: until,
        inclusive: false,
    })
}

/// Capture interprets offset-free timestamps in the dashboard zone
/// and normalizes all instants to UTC for timing and replay.
pub(crate) fn capture_timestamp(value: &Value, zone: Tz) -> Option<Time> {
    parse_timestamp(value, zone).map(|time| time.with_timezone(&chrono_tz::UTC))
}

/// Parse epoch seconds, milliseconds and ISO timestamps in the requested zone.
pub fn parse_timestamp(value: &Value, tz: Tz) -> Option<Time> {
    match value {
        Value::String(s) => parse_timestamp_str(s, tz),
        Value::Number(n) => parse_timestamp_str(&n.to_string(), tz),
        _ => return None,
    }
}

/// Parse a stored or captured timestamp without allocating on the common ISO path.
pub(crate) fn parse_timestamp_str(raw: &str, tz: Tz) -> Option<Time> {
    let raw = raw.trim();
    if raw.is_empty() {
        return None;
    }
    if let Ok(parsed) = chrono::DateTime::parse_from_rfc3339(raw) {
        return Some(parsed.with_timezone(&tz));
    }
    if let Ok(mut seconds) = raw.parse::<f64>() {
        if !seconds.is_finite() {
            return None;
        }
        if seconds > 1e11 {
            seconds /= 1000.0
        }
        let micros = (seconds * 1_000_000.0).round_ties_even() as i64;
        return chrono::DateTime::from_timestamp_micros(micros).map(|v| v.with_timezone(&tz));
    }
    let normalized = raw.strip_suffix('z').map(|s| format!("{s}Z"));
    let raw = normalized.as_deref().unwrap_or(raw);
    if normalized.is_some()
        && let Ok(parsed) = chrono::DateTime::parse_from_rfc3339(raw)
    {
        return Some(parsed.with_timezone(&tz));
    }
    if let Some(utc_wall) = raw.strip_suffix('Z') {
        for fmt in ["%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M"] {
            if let Ok(parsed) = NaiveDateTime::parse_from_str(utc_wall, fmt) {
                return Some(tz.from_utc_datetime(&parsed));
            }
        }
    }
    for fmt in [
        "%Y-%m-%dT%H:%M:%S%.f%z",
        "%Y-%m-%d %H:%M:%S%.f%z",
        "%Y-%m-%dT%H:%M%z",
        "%Y-%m-%d %H:%M%z",
    ] {
        if let Ok(parsed) = chrono::DateTime::parse_from_str(raw, fmt) {
            return Some(parsed.with_timezone(&tz));
        }
    }
    for fmt in [
        "%Y-%m-%dT%H:%M:%S%.f",
        "%Y-%m-%d %H:%M:%S%.f",
        "%Y-%m-%dT%H:%M",
        "%Y-%m-%d %H:%M",
    ] {
        if let Ok(parsed) = NaiveDateTime::parse_from_str(raw, fmt) {
            return Some(local(tz, parsed));
        }
    }
    NaiveDate::parse_from_str(raw, "%Y-%m-%d")
        .ok()
        .map(|d| midnight(tz, d))
}

fn num(v: &Value) -> f64 {
    v.as_f64().unwrap_or(0.0)
}
fn integer(v: &Value) -> i64 {
    v.as_i64()
        .or_else(|| v.as_u64().and_then(|n| n.try_into().ok()))
        .unwrap_or(0)
}
fn text(v: &Value) -> &str {
    v.as_str().unwrap_or("")
}

/// Compute display projections and daily summaries before optional comparison
/// and group analytics are added.
pub fn analytics(
    range: &str,
    window: &Window,
    summary: &Value,
    timeline: &Value,
    sessions: &[Session],
) -> Value {
    let days = timeline.as_array().map(Vec::as_slice).unwrap_or(&[]);
    let active: Vec<&Value> = days
        .iter()
        .filter(|d| {
            integer(&d["total_tokens"]) > 0
                || integer(&d["call_count"]) > 0
                || num(&d["cost_cached_usd"]) > 0.0
        })
        .collect();
    // Python's max returns the first item when prices tie.
    let peak = active.iter().copied().reduce(|a, b| {
        if num(&b["cost_cached_usd"]) > num(&a["cost_cached_usd"]) {
            b
        } else {
            a
        }
    });
    let peak=peak.map(|d|json!({"date":text(&d["date"]),"cost_cached_usd":round_usd(num(&d["cost_cached_usd"])),"total_tokens":integer(&d["total_tokens"]),"call_count":integer(&d["call_count"])}));
    let calls: Vec<Value> = days
        .iter()
        .map(|d| json!({"date":text(&d["date"]),"call_count":integer(&d["call_count"])}))
        .collect();
    let first = window.start.or_else(|| {
        sessions
            .iter()
            .flat_map(|s| {
                ["created_at", "start_time", "activity_at", "end_time"]
                    .into_iter()
                    .filter_map(|key| parse_timestamp(&s.row[key], window.end.timezone()))
            })
            .filter(|t| {
                t.year() >= 2020
                    && *t <= window.end + Duration::days(1)
                    && (window.end - *t).num_days() <= 3650
            })
            .min()
    });
    let period = first
        .map(|start| (window.end - start).num_microseconds().unwrap_or(0) as f64 / 86_400_000_000.0)
        .unwrap_or(if sessions.is_empty() { 1.0 } else { 30.0 })
        .max(1.0);
    let cost = num(&summary["cost_cached_usd"]);
    let projection_days = if range == "month" {
        last_day(window.end.year(), window.end.month())
    } else {
        30
    };
    let basis = match range {
        "all" => "all_run_rate".to_owned(),
        "month" => "current_month_run_rate".to_owned(),
        "custom" => "custom_run_rate".to_owned(),
        other => format!("{other}_run_rate"),
    };
    json!({
        "window_start":window.start.map(iso), "window_end":iso(window.end),
        "active_days":active.len(), "daily_calls":calls,"peak_day":peak,
        "projected_30d_usd":round_usd(cost/period*30.0),
        "monthly_projection_usd":round_usd(cost/period*projection_days as f64),
        "projection_days":projection_days,"projection_basis":basis,"comparison":Value::Null,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use chrono::{TimeZone, Utc};
    fn ny(y: i32, m: u32, d: u32, h: u32) -> Time {
        chrono_tz::America::New_York
            .with_ymd_and_hms(y, m, d, h, 0, 0)
            .single()
            .unwrap()
    }
    #[test]
    fn rolling_windows_measure_real_elapsed_time_across_dst() {
        let now = ny(2026, 3, 9, 12);
        let today = window("today", None, None, now).unwrap();
        let past = window("24h", None, None, now).unwrap();
        assert_eq!(
            past.start.unwrap().with_timezone(&Utc),
            now.with_timezone(&Utc) - Duration::hours(24)
        );
        assert_eq!(past.start.unwrap().hour(), 12);
        assert_eq!(today.start.unwrap().hour(), 0);
        let day = window("today", None, None, ny(2026, 3, 8, 12)).unwrap();
        assert_eq!((day.end - day.start.unwrap()).num_hours(), 11);
        let prev = previous("today", &today, now).unwrap();
        assert_eq!(prev.end.hour(), 12);
        assert!(!prev.inclusive);
    }
    use chrono::Timelike;
    #[test]
    fn previous_month_caps_to_end_of_shorter_month() {
        let now = ny(2026, 3, 31, 12);
        let current = window("month", None, None, now).unwrap();
        let previous = previous("month", &current, now).unwrap();
        assert_eq!(
            previous.start.unwrap().date_naive(),
            NaiveDate::from_ymd_opt(2026, 2, 1).unwrap()
        );
        assert_eq!(previous.end, current.start.unwrap());
    }
    #[test]
    fn explicit_custom_end_includes_entire_day_and_validates_order() {
        let now = ny(2026, 3, 20, 12);
        let win = window("custom", Some("2026-03-08"), Some("2026-03-09"), now).unwrap();
        assert_eq!(win.end.to_rfc3339(), "2026-03-09T23:59:59.999999-04:00");
        assert!(win.contains(win.end));
        assert_eq!((win.end - win.start.unwrap()).num_hours(), 46);
        assert!(window("custom", None, None, now).is_err());
        assert!(window("custom", Some("2026-03-10"), Some("2026-03-09"), now).is_err());
        assert!(window("custom", Some("invalid"), None, now).is_err());
        assert_eq!(
            window(" MONTH ", None, None, now)
                .unwrap()
                .start
                .unwrap()
                .day(),
            1
        );
    }
    #[test]
    fn previous_today_keeps_local_wall_time_across_spring_transition() {
        let now = ny(2026, 3, 9, 12);
        let prev = previous("today", &window("today", None, None, now).unwrap(), now).unwrap();
        assert_eq!(prev.end.to_rfc3339(), "2026-03-08T12:00:00-04:00");
        assert_eq!(
            prev.start.unwrap().to_rfc3339(),
            "2026-03-08T00:00:00-05:00"
        );
    }
    #[test]
    fn parse_fall_back_timestamp_respects_explicit_offset() {
        let earlier = parse_timestamp(
            &json!("2026-11-01T01:30:00-04:00"),
            chrono_tz::America::New_York,
        )
        .unwrap();
        let later = parse_timestamp(
            &json!("2026-11-01T01:30:00-05:00"),
            chrono_tz::America::New_York,
        )
        .unwrap();
        assert_eq!(later - earlier, Duration::hours(1));
        assert_eq!(
            parse_timestamp(&json!("2026-11-01T01:30:00"), chrono_tz::America::New_York).unwrap(),
            earlier
        );
    }
    #[test]
    fn parse_compact_offsets_and_minute_precision() {
        let zone = chrono_tz::Asia::Kolkata;
        for raw in [
            "2024-09-30T22:00:00+0530",
            "2024-09-30 22:00:00+0530",
            "2024-09-30T22:00+0530",
            "2024-09-30 22:00+0530",
            "2024-09-30T22:00",
        ] {
            assert_eq!(
                parse_timestamp_str(raw, zone)
                    .unwrap()
                    .with_timezone(&Utc)
                    .to_rfc3339(),
                "2024-09-30T16:30:00+00:00",
                "{raw}"
            );
        }
        assert_eq!(
            parse_timestamp_str("2024-09-30T22:00:00z", zone)
                .unwrap()
                .with_timezone(&Utc)
                .to_rfc3339(),
            "2024-09-30T22:00:00+00:00"
        );
        assert_eq!(
            parse_timestamp_str("2024-09-30T16:30Z", zone)
                .unwrap()
                .with_timezone(&Utc)
                .to_rfc3339(),
            "2024-09-30T16:30:00+00:00"
        );
        assert_eq!(
            parse_timestamp_str("2026-03-08T02:30", chrono_tz::America::New_York)
                .unwrap()
                .with_timezone(&Utc)
                .to_rfc3339(),
            "2026-03-08T07:30:00+00:00"
        );
        assert!(parse_timestamp_str("2024-09-30T22:00:00+2560", zone).is_none());
    }
    #[test]
    fn projections_count_quiet_days_and_round_usd() {
        let now = ny(2026, 12, 11, 0);
        let win = window("month", None, None, now).unwrap();
        let output = analytics(
            "month",
            &win,
            &json!({"cost_cached_usd":10.0}),
            &json!([
                {"date":"2026-12-01","call_count":1,"total_tokens":10,"cost_cached_usd":10.0},
                {"date":"2026-12-02","call_count":0,"total_tokens":0,"cost_cached_usd":0.0}
            ]),
            &[],
        );
        assert_eq!(output["projection_days"], 31);
        assert_eq!(output["monthly_projection_usd"], 31.0);
        assert_eq!(output["active_days"], 1);
        assert_eq!(output["daily_calls"].as_array().unwrap().len(), 2);
    }
}
