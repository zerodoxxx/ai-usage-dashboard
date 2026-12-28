use rusqlite::Connection;
use serde_json::{Value, json};
use std::{
    fs,
    io::Write,
    process::{Command, Stdio},
};

fn capture(records: &[Value]) -> (tempfile::TempDir, Connection) {
    let root = tempfile::tempdir().unwrap();
    let path = root.path().join("rollout.jsonl");
    fs::write(
        &path,
        records
            .iter()
            .map(|record| format!("{record}\n"))
            .collect::<String>(),
    )
    .unwrap();
    let dbpath = root.path().join("usage.db");
    let mut hook = Command::new(env!("CARGO_BIN_EXE_ai-usage-dashboard"))
        .env_clear()
        .env("HOME", root.path())
        .env("AI_USAGE_OFFLINE", "1")
        .env("AI_USAGE_TIMEZONE", "UTC")
        .env("CODEX_HOME", root.path().join("codex"))
        .args(["codex-hook", "--db", dbpath.to_str().unwrap()])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    write!(
        hook.stdin.take().unwrap(),
        "{}",
        json!({"hook_event_name":"Stop","session_id":"counts","transcript_path":path})
    )
    .unwrap();
    let result = hook.wait_with_output().unwrap();
    assert!(
        result.status.success(),
        "{}",
        String::from_utf8_lossy(&result.stdout)
    );
    let db = Connection::open(dbpath).unwrap();
    (root, db)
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
