//! Historical SQLite rows exercised through the native HTTP server.
mod common;
use common::Server;
use serde_json::json;

#[test]
fn legacy_event_padding_is_priced_and_dated_from_the_session_breakdown() {
    for (tool, model, full_cost, first_cost, last_cost) in [
        ("codex", "gpt-5.5", 5.0, 3.0, 2.0),
        ("claude-code", "claude-opus-5-5", 4.0, 2.4, 1.6),
    ] {
        let server = Server::new();
        let db = server.seed();
        // The Python writer padded the last retained event's total to match
        // the session, without changing the event's input or output fields.
        db.execute(
            "UPDATE sessions SET session_id=?1 || ':partial',provider=?1,model=?2,
                created_at='2026-01-04T00:00:00Z',timestamp='2026-01-04T00:00:00Z',
                input_tokens=1000000,cached_input_tokens=0,output_tokens=0,
                total_tokens=1000000,call_count=2",
            [tool, model],
        )
        .unwrap();
        db.execute(
            "UPDATE token_events SET session_id=?1 || ':partial',provider=?1,model=?2,
                event_id='historical',timestamp='2026-02-05T00:00:00Z',
                input_tokens=400000,cached_input_tokens=0,output_tokens=0,total_tokens=1000000",
            [tool, model],
        )
        .unwrap();
        for (window, tokens, cost, calls) in [
            ("all", 1_000_000, full_cost, 2),
            (
                "custom&start=2026-01-04&end=2026-01-04",
                600_000,
                first_cost,
                1,
            ),
            (
                "custom&start=2026-02-05&end=2026-02-05",
                400_000,
                last_cost,
                1,
            ),
        ] {
            let data = server.json(&format!("/api/usage?time_range={window}"));
            let summary = &data["summary"];
            assert_eq!(summary["cost_cached_usd"], cost, "{tool} {window}");
            assert_eq!(summary["total_tokens"], tokens);
            assert_eq!(summary["total_input"], tokens);
            assert_eq!(summary["call_count"], calls);
            assert_eq!(data["models"][0]["total_tokens"], tokens);
            assert_eq!(data["sessions"][0]["total_tokens"], tokens);
        }
        let route = server.json(&format!(
            "/api/routing-simulation?time_range=all&source_model={model}&destination_model=gpt-6-sol"
        ));
        assert_eq!(route["routed"]["uncached_input"], 1_000_000);
        assert_eq!(route["routed"]["baseline_cost_usd"], full_cost);
        assert_eq!(route["routed"]["simulated_cost_usd"], 2.0);
    }
}

#[test]
fn only_the_excess_explained_by_a_legacy_header_moves_off_the_last_call() {
    let server = Server::new();
    let db = server.seed();
    db.execute_batch(
        "UPDATE sessions SET created_at='2026-01-04T00:00:00Z',input_tokens=900,
            cached_input_tokens=100,output_tokens=100,total_tokens=1050,call_count=2;
         UPDATE token_events SET timestamp='2026-01-05T00:00:00Z',input_tokens=400,
            cached_input_tokens=50,output_tokens=50,total_tokens=1050;",
    )
    .unwrap();
    let first = server.json("/api/usage?time_range=custom&start=2026-01-04&end=2026-01-04");
    assert_eq!(first["summary"]["total_tokens"], 550);
    assert_eq!(first["summary"]["cached_input"], 50);
    assert_eq!(first["summary"]["output"], 50);
    let last = server.json("/api/usage?time_range=custom&start=2026-01-05&end=2026-01-05");
    assert_eq!(last["summary"]["total_tokens"], 500);
    assert_eq!(last["summary"]["total_input"], 400);
    assert_eq!(last["summary"]["output"], 50);
}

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

fn agy_pair() -> (Server, rusqlite::Connection) {
    let server = Server::new();
    let db = server.seed();
    db.execute_batch(
        "DELETE FROM token_events;
         DELETE FROM sessions;
         INSERT INTO sessions(session_id,timestamp,date,model,title,updated_at,created_at,
             start_time,end_time,activity_at,input_tokens,total_tokens,call_count,metadata_json)
         SELECT id,stamp,substr(stamp,1,10),'gemini-2.5-pro',title,stamp,stamp,stamp,stamp,stamp,
                tokens,tokens,1,'{\"token_source\":\"reported\"}'
         FROM (
            SELECT 'abc' id, '2026-02-05T00:00:00+00:00' stamp, 'abc' title, 1000000 tokens
            UNION ALL SELECT 'antigravity:abc','2026-01-04T00:00:00Z','Historical project',2000000
         );
         INSERT INTO token_events(session_id,step_index,timestamp,model,input_tokens,total_tokens)
         SELECT session_id,0,timestamp,model,input_tokens,total_tokens FROM sessions;",
    )
    .unwrap();
    (server, db)
}

#[test]
fn idless_agy_copies_match_by_instant_and_normalized_usage() {
    let (server, db) = agy_pair();
    db.execute_batch(
        "UPDATE sessions SET input_tokens=1000000,total_tokens=1000000;
         UPDATE token_events SET timestamp='2026-02-05T00:00:00Z',
             input_tokens=1000000,total_tokens=1000000 WHERE session_id='antigravity:abc';",
    )
    .unwrap();
    for (stamp, writes) in [
        ("2026-02-05T00:00:00Z", 0),
        ("2026-02-05T05:30:00+05:30", 0),
        ("2026-02-05T00:00:00+00:00", 10000),
    ] {
        db.execute(
            "UPDATE token_events SET timestamp=?1,cache_write_tokens=?2
                    WHERE session_id='antigravity:abc'",
            rusqlite::params![stamp, writes],
        )
        .unwrap();
        let data = server.json("/api/usage?time_range=all");
        assert_eq!(data["summary"]["call_count"], 1, "{stamp} {writes}");
        assert_eq!(data["summary"]["total_tokens"], 1_000_000);
        assert_eq!(data["summary"]["cost_cached_usd"], 1.25);
        let page = server.json("/api/usage/sessions?time_range=all&grouped=true");
        assert_eq!(page["sessions"][0]["call_count"], 1);
        let options = server.json("/api/routing-simulation?time_range=all");
        assert_eq!(options["source_models"][0]["total_tokens"], 1_000_000);
    }
    // A different instant or a different response ID is a distinct call.
    db.execute_batch(
        "UPDATE token_events SET timestamp='2026-02-05T00:00:00.000001Z'
         WHERE session_id='antigravity:abc';",
    )
    .unwrap();
    assert_eq!(
        server.json("/api/usage?time_range=all")["summary"]["call_count"],
        2
    );
    db.execute_batch(
        "UPDATE token_events SET timestamp='2026-02-05T00:00:00Z',event_id=session_id;",
    )
    .unwrap();
    assert_eq!(
        server.json("/api/usage?time_range=all")["summary"]["call_count"],
        2
    );
}

#[test]
fn idless_agy_copies_use_the_same_identity_for_reported_charges() {
    let (server, db) = agy_pair();
    db.execute_batch(
        "UPDATE sessions SET input_tokens=1000000,total_tokens=1000000,
             cost_source='reported',reported_cost_usd=8;
         UPDATE token_events SET input_tokens=1000000,total_tokens=1000000,
             cost_source='reported',reported_cost_usd=8;
         UPDATE token_events SET timestamp='2026-02-05T00:00:00Z'
             WHERE session_id='antigravity:abc';",
    )
    .unwrap();
    let data = server.json("/api/usage?time_range=all");
    assert_eq!(data["summary"]["cost_cached_usd"], 8.0);
    assert_eq!(data["models"][0]["est_cost_cached_usd"], 8.0);
}

#[test]
fn paired_agy_calls_keep_their_own_session_dates_and_searchable_title() {
    let (server, db) = agy_pair();
    db.execute_batch(
        "UPDATE token_events SET event_id=session_id,timestamp_missing=1;
         UPDATE token_events SET timestamp='2026-03-01T00:00:00Z';",
    )
    .unwrap();
    for (day, tokens, cost) in [
        ("2026-01-04", 2_000_000, 2.5),
        ("2026-02-05", 1_000_000, 1.25),
    ] {
        let filter = format!("time_range=custom&start={day}&end={day}");
        let data = server.json(&format!("/api/usage?{filter}"));
        assert_eq!(data["summary"]["total_tokens"], tokens, "{day}");
        assert_eq!(data["summary"]["cost_cached_usd"], cost);
        assert_eq!(data["summary"]["call_count"], 1);
        let page = server.json(&format!("/api/usage/sessions?{filter}&q=historical"));
        assert_eq!(page["total"], 1);
        assert_eq!(page["sessions"][0]["total_tokens"], tokens);
    }
    let all = server.json("/api/usage?time_range=all");
    let row = &all["sessions"][0];
    assert_eq!(row["created_at"], "2026-01-04T00:00:00+00:00");
    assert_eq!(row["activity_at"], "2026-02-05T00:00:00+00:00");
    assert_eq!(row["total_tokens"], 3_000_000);
    assert!(row.get("reported_total_tokens").is_none());
}

#[test]
fn prefixed_agy_calls_keep_their_original_token_provenance() {
    let (server, db) = agy_pair();
    db.execute_batch(
        "UPDATE sessions SET metadata_json='{\"estimated\":true,\"token_source\":\"estimated\"}'
         WHERE session_id='antigravity:abc';",
    )
    .unwrap();
    let all = server.json("/api/usage?time_range=all");
    assert_eq!(
        all["summary"]["estimate_coverage"]["estimated_tokens"],
        2_000_000
    );
    assert_eq!(all["sessions"][0]["token_source"], "mixed");
    let old = server.json("/api/usage?time_range=custom&start=2026-01-04&end=2026-01-04");
    assert_eq!(old["summary"]["estimate_coverage"]["estimated_pct"], 100.0);
    assert_eq!(old["sessions"][0]["token_source"], "estimated");
    let current = server.json("/api/usage?time_range=custom&start=2026-02-05&end=2026-02-05");
    assert_eq!(
        current["summary"]["estimate_coverage"]["estimated_pct"],
        0.0
    );
    assert_eq!(current["sessions"][0]["token_source"], "reported");
}
