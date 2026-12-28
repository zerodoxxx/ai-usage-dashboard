//! Historical SQLite rows exercised through the native HTTP server.
mod common;
use common::Server;
use serde_json::json;

#[test]
fn reported_header_contributes_only_the_unrepresented_balance_to_all_time() {
    let server = Server::new();
    let db = server.seed();
    db.execute_batch(
        "UPDATE sessions SET timestamp='2026-01-04T00:00:00Z',created_at='2026-01-04T00:00:00Z',
            input_tokens=1000000,cached_input_tokens=0,output_tokens=0,total_tokens=1000000,
            cost_source='reported',reported_cost_usd=10,cost_uncached_usd=12,savings_usd=2;
         UPDATE token_events SET timestamp='2026-01-05T00:00:00Z',
            input_tokens=400000,cached_input_tokens=0,output_tokens=0,total_tokens=400000,
            cost_source='reported',reported_cost_usd=4,cost_uncached_usd=5,savings_usd=1;",
    )
    .unwrap();
    let data = server.json("/api/usage?time_range=all&view=summary");
    let model = &data["models"][0];
    assert_eq!(model["total_tokens"], data["summary"]["total_tokens"]);
    assert_eq!(model["total_tokens"], 1_000_000);
    assert_eq!(model["call_count"], 1);
    assert_eq!(model["est_cost_cached_usd"], 10.0);
    assert_eq!(model["est_cost_uncached_usd"], 12.0);
    assert_eq!(model["est_savings_usd"], 2.0);
    let days = &data["timeline"];
    assert_eq!(days[0]["date"], "2026-01-04");
    assert_eq!(days[0]["total_tokens"], 600_000);
    assert_eq!(days[0]["cost_cached_usd"], 6.0);
    assert_eq!(days[0]["call_count"], 0);
    assert_eq!(days[1]["cost_cached_usd"], 4.0);
    assert_eq!(days[1]["call_count"], 1);
    // The unplaced part of a lifetime total is not a dated provider call.
    let filtered = server.json("/api/usage?time_range=custom&start=2026-01-04&end=2026-01-05");
    assert_eq!(filtered["summary"]["total_tokens"], 400_000);
    assert_eq!(filtered["summary"]["cost_cached_usd"], 4.0);
}

#[test]
fn partially_classified_codex_total_keeps_its_date_without_inventing_cost() {
    let server = Server::new();
    let db = server.seed();
    db.execute_batch(
        "UPDATE sessions SET output_tokens=10,total_tokens=160,created_at='2026-01-04T00:00:00Z';
         UPDATE token_events SET output_tokens=10,total_tokens=160,timestamp='2026-01-05T00:00:00Z';",
    ).unwrap();
    for range in ["all", "custom&start=2026-01-05&end=2026-01-05"] {
        let d = server.json(&format!("/api/usage?time_range={range}"));
        assert_eq!(d["summary"]["total_tokens"], 160);
        assert_eq!(d["sessions"][0]["total_tokens"], 160);
        assert_eq!(d["models"][0]["total_tokens"], 160);
        assert_eq!(d["summary"]["total_input"], 100);
        assert_eq!(d["summary"]["output"], 10);
        assert_eq!(d["timeline"][0]["date"], "2026-01-05");
        assert_eq!(d["timeline"][0]["total_tokens"], 160);
        assert_eq!(d["summary"]["cost_cached_usd"], 0.000575);
    }
    let route = server.json("/api/routing-simulation?time_range=all");
    assert_eq!(route["source_models"][0]["total_tokens"], 160);
}

#[test]
fn explicit_false_allows_measured_context_and_timing_but_synthetic_calls_do_not() {
    let server = Server::new();
    let db = server.seed();
    db.execute_batch(
        "UPDATE sessions SET input_tokens=300000,cached_input_tokens=0,output_tokens=64,
            total_tokens=300064,model='gpt-6.1-terra';
         UPDATE token_events SET input_tokens=300000,cached_input_tokens=0,output_tokens=64,
            total_tokens=300064,model='gpt-6.1-terra';",
    )
    .unwrap();
    for (flag, price, rate, ttft) in [
        (json!(false), 0.60048, json!(32.0), json!(1.0)),
        (json!(true), 0.30032, json!(null), json!(null)),
        (json!("session-residual"), 0.30032, json!(null), json!(null)),
    ] {
        let meta = json!({"synthetic":flag,"request_input_tokens":300000,"tps_trustworthy":true,
            "tps_output_tokens":64,"tps_duration_seconds":2,"ttft_seconds":1,"ttft_kind":"turn"});
        db.execute(
            "UPDATE token_events SET metadata_json=?1",
            [meta.to_string()],
        )
        .unwrap();
        let data = server.json("/api/usage?time_range=all");
        let model = &data["models"][0];
        assert_eq!(model["est_cost_cached_usd"], price);
        assert_eq!(model["tps"], rate);
        assert_eq!(model["ttft_median_seconds"], ttft);
    }
}

#[test]
fn event_provenance_is_case_insensitive_and_blank_values_fall_back() {
    let server = Server::new();
    let db = server.seed();
    for (header, event, estimated, unknown) in [
        (json!({}), json!({"token_source":" ESTIMATED "}), 120, 0),
        (
            json!({"token_source":"ESTIMATED"}),
            json!({"token_source":" "}),
            120,
            0,
        ),
        (
            json!({"estimated":true,"token_source":""}),
            json!({}),
            120,
            0,
        ),
        (
            json!({}),
            json!({"token_source":"","estimated":true}),
            120,
            0,
        ),
        (
            json!({"estimated":true}),
            json!({"token_source":"REPORTED"}),
            0,
            0,
        ),
        (
            json!({}),
            json!({"token_source":"ambiguous","estimated":true}),
            0,
            120,
        ),
    ] {
        db.execute("UPDATE sessions SET metadata_json=?1", [header.to_string()])
            .unwrap();
        db.execute(
            "UPDATE token_events SET metadata_json=?1",
            [event.to_string()],
        )
        .unwrap();
        let view = server.json("/api/usage?time_range=all&view=summary");
        let coverage = &view["summary"]["estimate_coverage"];
        assert_eq!(
            coverage["estimated_tokens"], estimated,
            "{header} / {event}"
        );
        assert_eq!(coverage["unknown_tokens"], unknown, "{header} / {event}");
    }
}

#[test]
fn a_partial_breakdown_without_events_keeps_its_classified_cost() {
    let server = Server::new();
    let db = server.seed();
    db.execute_batch(
        "DELETE FROM token_events; UPDATE sessions SET output_tokens=10,total_tokens=160;",
    )
    .unwrap();
    let data = server.json("/api/usage?time_range=month&view=bill");
    assert_eq!(data["summary"]["total_tokens"], 160);
    assert_eq!(data["summary"]["total_input"], 100);
    assert_eq!(data["summary"]["output"], 10);
    assert_eq!(data["summary"]["cost_cached_usd"], 0.000575);
}

#[test]
fn a_reported_balance_cannot_duplicate_cache_reads_missing_from_the_header() {
    let server = Server::new();
    let db = server.seed();
    db.execute_batch(
        "UPDATE sessions SET input_tokens=1000000,cached_input_tokens=0,output_tokens=0,
             total_tokens=1000000,cost_source='reported',reported_cost_usd=10;
         UPDATE token_events SET input_tokens=400000,cached_input_tokens=100000,output_tokens=0,
             total_tokens=400000,cost_source='reported',reported_cost_usd=4;",
    )
    .unwrap();
    let data = server.json("/api/usage?time_range=all&view=summary");
    assert_eq!(data["models"][0]["total_tokens"], 1_000_000);
    assert_eq!(data["timeline"][0]["total_tokens"], 1_000_000);
    assert_eq!(
        data["summary"]["estimate_coverage"]["total_tokens"],
        1_000_000
    );
    assert_eq!(data["models"][0]["est_cost_cached_usd"], 10.0);
}

#[test]
fn writes_classified_by_a_call_do_not_add_to_a_total_that_already_includes_them() {
    let server = Server::new();
    let db = server.seed();
    db.execute_batch(
        "UPDATE sessions SET total_tokens=150;
         UPDATE token_events SET total_tokens=150,cache_write_tokens=30;",
    )
    .unwrap();
    let data = server.json("/api/usage?time_range=all");
    assert_eq!(data["summary"]["cache_write"], 30);
    assert_eq!(data["summary"]["total_tokens"], 150);
    assert_eq!(data["models"][0]["total_tokens"], 150);
}
