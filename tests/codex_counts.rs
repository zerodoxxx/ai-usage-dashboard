use ai_usage_dashboard::{aggregate, period, pricing::Catalog, store};
use rusqlite::Connection;
use serde_json::{Value, json};
use std::{
    fs,
    io::Write,
    path::Path,
    process::{Command, Stdio},
};

fn capture(records: &[Value]) -> (tempfile::TempDir, Connection) {
    let root = tempfile::tempdir().unwrap();
    publish(root.path(), "rollout.jsonl", records);
    let db = Connection::open(root.path().join("usage.db")).unwrap();
    (root, db)
}

fn publish(root: &Path, name: &str, records: &[Value]) {
    let path = root.join(name);
    fs::write(
        &path,
        records
            .iter()
            .map(|record| format!("{record}\n"))
            .collect::<String>(),
    )
    .unwrap();
    let dbpath = root.join("usage.db");
    let mut hook = Command::new(env!("CARGO_BIN_EXE_ai-usage-dashboard"))
        .env_clear()
        .env("HOME", root)
        .env("AI_USAGE_OFFLINE", "1")
        .env("AI_USAGE_TIMEZONE", "UTC")
        .env("CODEX_HOME", root.join("codex"))
        .args(["codex-hook", "--db", dbpath.to_str().unwrap()])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    write!(
        hook.stdin.take().unwrap(),
        "{}",
        json!({"hook_event_name":"Stop","session_id":"counts","transcript_path":path,
               "model":records[0]["payload"]["model"]})
    )
    .unwrap();
    let result = hook.wait_with_output().unwrap();
    assert!(
        result.status.success(),
        "{}",
        String::from_utf8_lossy(&result.stdout)
    );
}

fn event(usage: Value) -> Value {
    json!({
        "type":"token_usage_record",
        "timestamp":"2026-12-02T00:00:02Z",
        "payload":{"thread_id":"counts","response_id":"response","model":"gpt-5.5","usage":usage}
    })
}

#[test]
fn provider_total_above_reported_components_is_saved_on_session_and_event() {
    let (_root, db) = capture(&[event(json!({
        "input_tokens":100,"cached_input_tokens":20,"output_tokens":10,"total_tokens":160
    }))]);
    for table in ["sessions", "token_events"] {
        let values: (i64, i64, i64, i64) = db.query_row(
            &format!("SELECT input_tokens,cached_input_tokens,output_tokens,total_tokens FROM {table}"),
            [], |row| Ok((row.get(0)?,row.get(1)?,row.get(2)?,row.get(3)?)),
        ).unwrap();
        assert_eq!(values, (100, 20, 10, 160), "{table}");
    }
}

#[test]
fn integral_float_counters_are_captured_with_request_size() {
    let (_root, db) = capture(&[event(json!({
        "input_tokens":100.0,"cached_input_tokens":20.0,"output_tokens":10.0,"total_tokens":110.0
    }))]);
    let values: (i64, i64, i64, i64, String) = db.query_row(
        "SELECT input_tokens,cached_input_tokens,output_tokens,total_tokens,metadata_json FROM token_events",
        [], |row| Ok((row.get(0)?,row.get(1)?,row.get(2)?,row.get(3)?,row.get(4)?)),
    ).unwrap();
    assert_eq!((values.0, values.1, values.2, values.3), (100, 20, 10, 110));
    assert_eq!(
        serde_json::from_str::<Value>(&values.4).unwrap()["request_input_tokens"],
        100
    );
}

#[test]
fn cumulative_reconciliation_keeps_reported_unclassified_remainder() {
    let (_root, db) = capture(&[
        event(json!({"input_tokens":100,"output_tokens":10,"total_tokens":160})),
        json!({
            "type":"event_msg",
            "timestamp":"2026-12-02T00:00:03Z",
            "payload":{"type":"token_count","info":{"total_token_usage":{
                "input_tokens":120,"output_tokens":15,"total_tokens":200
            }}}
        }),
    ]);
    let session: (i64, i64, i64) = db
        .query_row(
            "SELECT input_tokens,output_tokens,total_tokens FROM sessions",
            [],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .unwrap();
    let event: (i64, i64, i64) = db
        .query_row(
            "SELECT input_tokens,output_tokens,total_tokens FROM token_events",
            [],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .unwrap();
    assert_eq!(session, (120, 15, 200));
    assert_eq!(event, session);
}

fn dashboard(root: &Path, range: &str) -> Value {
    let now = period::parse_timestamp(&json!("2026-12-03T12:00:00Z"), chrono_tz::UTC).unwrap();
    let window = period::window(range, None, None, now).unwrap();
    let sessions = store::load(
        &root.join("usage.db"),
        "codex",
        &window,
        &Catalog::bundled(),
    )
    .unwrap();
    let mut view = aggregate::aggregate(&sessions, "codex", &window);
    view["session"] = sessions[0].row.clone();
    view
}

#[test]
fn codex_write_detail_preserves_both_provider_total_conventions_on_replay() {
    // Codex's parses_cache_write_token_usage fixture has 40 reads and 60
    // writes within a response reporting 100 input and 110 total tokens.
    for (writes, reported) in [(60, 110), (20, 110), (20, 130)] {
        let usage = json!({"input_tokens":100,"cached_input_tokens":40,"cache_write_input_tokens":writes,
            "output_tokens":10,"reasoning_output_tokens":5,"total_tokens":reported});
        let mut response = event(usage.clone());
        response["payload"]["thread_token_usage"] = usage.clone();
        response["payload"]["turn_token_usage"] = usage;
        let records = [response];
        let (root, db) = capture(&records);
        for pass in 0..2 {
            if pass == 1 {
                publish(root.path(), "rollout.jsonl", &records);
            }
            for table in ["sessions", "token_events"] {
                let counters: (i64,i64,i64,i64,i64) = db.query_row(
                    &format!("SELECT input_tokens,cached_input_tokens,cache_write_tokens,output_tokens,total_tokens FROM {table}"),
                    [], |r| Ok((r.get(0)?,r.get(1)?,r.get(2)?,r.get(3)?,r.get(4)?)),
                ).unwrap();
                assert_eq!(
                    counters,
                    (100, 40, writes, 10, reported),
                    "{table} pass {pass}"
                );
            }
        }
        let all = dashboard(root.path(), "all");
        let normalized = 110 + writes;
        assert_eq!(all["session"]["total_tokens"], normalized);
        assert_eq!(all["summary"]["total_tokens"], normalized);
        assert_eq!(all["models"][0]["total_tokens"], normalized);
        assert_eq!(all["timeline"][0]["total_tokens"], normalized);
        assert_eq!(
            all["session"]
                .get("reported_total_tokens")
                .and_then(Value::as_i64),
            (normalized != reported).then_some(reported)
        );
        let month = dashboard(root.path(), "month");
        assert_eq!(month["summary"]["total_tokens"], normalized);
        let expected = (60.0 * 5.0 + 40.0 * 0.5 + writes as f64 * 5.0 + 10.0 * 30.0) / 1e6;
        assert_eq!(month["summary"]["cost_cached_usd"], expected);
    }
}

#[test]
fn a_write_detail_cannot_consume_another_responses_unclassified_tokens() {
    let first = event(json!({"input_tokens":100,"output_tokens":10,
        "cache_write_input_tokens":20,"total_tokens":110}));
    let mut second = event(json!({"total_tokens":30}));
    second["payload"]["response_id"] = json!("second");
    second["timestamp"] = json!("2026-12-02T00:01:00Z");
    let (root, db) = capture(&[first, second]);
    let stored: (i64, i64) = db
        .query_row(
            "SELECT total_tokens, (SELECT sum(total_tokens) FROM token_events) FROM sessions",
            [],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .unwrap();
    assert_eq!(stored, (140, 140));
    for range in ["all", "month"] {
        let data = dashboard(root.path(), range);
        assert_eq!(data["summary"]["total_tokens"], 160, "{range}");
        assert_eq!(data["models"][0]["total_tokens"], 160, "{range}");
        assert_eq!(data["summary"]["cost_cached_usd"], 0.0009, "{range}");
        assert_eq!(data["session"]["reported_total_tokens"], 140, "{range}");
    }
}

#[test]
fn retained_and_new_codex_fragments_keep_their_own_write_conventions() {
    let (root, db) = capture(&[event(json!({"input_tokens":100,"output_tokens":10,
        "cache_write_input_tokens":20,"total_tokens":110}))]);
    let mut second = event(
        json!({"input_tokens":50,"output_tokens":5,"cache_write_input_tokens":10,"total_tokens":65}),
    );
    second["payload"]["response_id"] = json!("second");
    second["timestamp"] = json!("2026-12-02T00:01:00Z");
    publish(root.path(), "part-two.jsonl", &[second]);
    let stored: (i64,i64,i64) = db.query_row("SELECT total_tokens, (SELECT sum(total_tokens) FROM token_events), call_count FROM sessions",
        [], |r| Ok((r.get(0)?,r.get(1)?,r.get(2)?))).unwrap();
    assert_eq!(stored, (175, 175, 2));
    let all = dashboard(root.path(), "all");
    assert_eq!(all["session"]["reported_total_tokens"], 175);
    assert_eq!(all["summary"]["total_tokens"], 195);
}

#[test]
fn total_only_status_cannot_erase_a_classified_cumulative_gap_or_price_capacity() {
    for status in [100_000, 120_000] {
        let mut response =
            event(json!({"input_tokens":60_000,"output_tokens":0,"total_tokens":60_000}));
        response["payload"]["model"] = json!("gpt-6.3-astra");
        response["payload"]["thread_token_usage"] =
            json!({"input_tokens":100_000,"output_tokens":0,"total_tokens":100_000});
        let (root, db) = capture(&[
            response,
            json!({
                "type":"event_msg","timestamp":"2026-12-02T00:00:03Z",
                "payload":{"type":"token_count","info":{"total_token_usage":{"total_tokens":status}}}
            }),
        ]);
        let counts: (i64,i64,i64) = db.query_row(
            "SELECT SUM(input_tokens),SUM(total_tokens),SUM(CASE WHEN event_id='response' THEN input_tokens END) FROM token_events",
            [], |r| Ok((r.get(0)?,r.get(1)?,r.get(2)?)),
        ).unwrap();
        assert_eq!(counts, (100_000, status, 60_000));
        for range in ["month", "all"] {
            let data = dashboard(root.path(), range);
            assert_eq!(data["summary"]["call_count"], 1);
            assert_eq!(data["summary"]["total_input"], 100_000);
            assert_eq!(data["summary"]["total_tokens"], status);
            assert_eq!(data["summary"]["cost_cached_usd"], 0.80);
        }
    }
}
