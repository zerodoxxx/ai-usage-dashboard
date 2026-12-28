use super::*;
use chrono::TimeZone;
use chrono_tz::Asia::Kolkata;
fn instant(day: u32, hour: u32) -> Time {
    Kolkata.with_ymd_and_hms(2026, 12, day, hour, 0, 0).unwrap()
}
fn month() -> Window {
    Window {
        start: Some(instant(1, 0)),
        end: instant(3, 18),
        inclusive: true,
    }
}
fn event(day: u32) -> Event {
    Event {
        at: Some(instant(day, 10)),
        model: "model".into(),
        canonical: "canonical".into(),
        provider: "codex".into(),
        tier: None,
        request_size: None,
        tokens: Tokens {
            uncached: 80,
            cached: 20,
            writes: 25,
            output: 6,
            reasoning: 3,
            ..Default::default()
        },
        calls: 1,
        cost: Cost {
            usd: 0.0000004,
            baseline: 0.000001,
            savings: 0.0000006,
            split: [0., 0., 0., 0.0000004],
        },
        status: "known".into(),
        reported: false,
        source: "reported".into(),
        timing: None,
        ttft: None,
    }
}
fn session(id: &str, tool: &str, events: Vec<Event>) -> Session {
    let n = events.len();
    Session {
        row: json!({"id":id,"tool":tool,"token_source":"reported","uncached_input":80*n,"cached_input":20*n,"cache_write":25*n,"output":6*n,"reasoning_output":3*n,"call_count":n,"total_tokens":131*n,"cost_cached_usd":events.iter().map(|e|e.cost.usd).sum::<f64>()}),
        split: [0., 0., 0., 0.0000004 * n as f64],
        events,
    }
}
#[test]
fn calendar_fills_gaps_and_counts_sessions_once() {
    let output = aggregate(
        &[session("1", "codex", vec![event(1), event(3), event(1)])],
        "all",
        &month(),
    );
    assert_eq!(output["timeline"][0]["session_count"], 1);
    assert_eq!(output["timeline"][0]["cost_cached_usd"], 0.000001);
    assert_eq!(output["timeline"][1]["date"], "2026-12-02");
    assert_eq!(
        output["timeline_by_model"]["codex|canonical"][1]["call_count"],
        0
    );
    assert_eq!(output["timeline_by_tool"]["codex"][2]["total_tokens"], 131);
    assert_eq!(output["hourly_timeline"][10]["session_count"], 1);
    assert_eq!(output["weekday_hour"][34]["call_count"], 2);
    assert_eq!(output["summary"]["cache_hit_rate"], 16.0);
    assert_eq!(output["summary"]["cost_split_usd"]["output"], 1.2e-6);
    assert_eq!(output["summary"]["total_tokens"], 393);
}
#[test]
fn pricing_and_coverage_are_independent() {
    let mut e = event(1);
    e.status = "ambiguous".into();
    e.cost = Cost::default();
    e.source = "estimated".into();
    let output = aggregate(
        &[session("one", "codex", vec![event(1), e])],
        "all",
        &month(),
    );
    assert_eq!(output["models"][0]["pricing_status"], "mixed");
    assert_eq!(output["models"][0]["est_cost_cached_usd"], 0.0000004);
    assert_eq!(output["summary"]["unpriced_models"], json!(["canonical"]));
    assert_eq!(
        output["summary"]["estimate_coverage"]["estimated_pct"],
        50.0
    );
    assert_eq!(output["summary"]["cost_complete"], false);
}
#[test]
fn interpolates_per_call_timings_and_rounds_tool_shares_cumulatively() {
    let mut a = event(1);
    a.timing = Some((90, 3.));
    a.ttft = Some((0.9, "derived".into()));
    let mut b = event(3);
    b.timing = Some((40, 2.));
    b.ttft = Some((0.3, "recorded".into()));
    let result = aggregate(
        &[
            session("1", "codex", vec![a]),
            session("2", "antigravity", vec![b]),
        ],
        "all",
        &month(),
    );
    let model = &result["models"][0];
    assert_eq!(model["tps"], 26.0);
    assert_eq!(model["tps_median"], 25.0);
    assert_eq!(model["tps_p10"], 21.0);
    assert_eq!(model["ttft_p90_seconds"], 0.84);
    assert_eq!(model["ttft_status"], "approximate");
    assert_eq!(model["tool"], "all");
    assert_eq!(model["tools"][0]["cost_cached_usd"], 0.0);
    assert_eq!(model["tools"][1]["cost_cached_usd"], 0.000001);
}

#[test]
fn calendar_reuses_complete_days_and_fills_tail_from_wider_snapshot() {
    let window = Window {
        start: Some(instant(2, 0)),
        ..month()
    };
    let mut older = event(1);
    older.canonical = "old".into();
    let extended = [session("a", "codex", vec![older, event(2), event(3)])];
    let selected = [session("a", "codex", vec![event(2), event(3)])];
    let mut data = aggregate(&selected, "all", &window);
    let extra = calendar_extra(&extended, "all", &window, &month());
    assert_eq!(extra["heatmap_daily"][1]["total_tokens"], 0);
    merge_calendar(&mut data, extra, &window, &month());
    let full = heatmap(&extended, "all", &month());
    for field in [
        "heatmap_daily",
        "heatmap_by_model",
        "heatmap_by_tool",
        "model_index",
    ] {
        assert_eq!(data[field], full[field]);
    }
}

#[test]
fn partial_first_day_uses_the_whole_calendar_day() {
    let window = Window {
        start: Some(instant(2, 11)),
        ..month()
    };
    let extended = [session("a", "codex", vec![event(2), event(3)])];
    let mut data = aggregate(&[session("a", "codex", vec![event(3)])], "all", &window);
    merge_calendar(
        &mut data,
        calendar_extra(&extended, "all", &window, &month()),
        &window,
        &month(),
    );
    assert_eq!(data["heatmap_daily"][1]["call_count"], 1);
    assert_eq!(data["timeline"][0]["call_count"], 0);
}

#[test]
fn all_time_padding_does_not_shift_a_short_history() {
    let window = Window {
        start: None,
        ..month()
    };
    let selected = [session("a", "codex", vec![event(3)])];
    let mut data = aggregate(&selected, "all", &window);
    let extra = calendar_extra(&selected, "all", &window, &month());
    merge_calendar(&mut data, extra, &window, &month());
    assert_eq!(data["heatmap_daily"][0]["call_count"], 0);
    assert_eq!(data["heatmap_daily"][2]["call_count"], 1);
    assert_eq!(
        data["heatmap_by_model"]["codex|canonical"][2]["total_tokens"],
        131
    );
}
