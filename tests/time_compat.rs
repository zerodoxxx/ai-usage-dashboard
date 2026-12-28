//! Historical transcript timestamps are interpreted in the configured dashboard zone.
mod common;

use common::Server;
use rusqlite::Connection;
use serde_json::json;
use std::{
    fs,
    io::Write,
    process::{Command, Stdio},
};

#[test]
fn historical_timestamp_variants_are_included_in_filtered_usage() {
    let server = Server::new();
    let db = server.seed();
    db.execute_batch("DELETE FROM token_events; DELETE FROM sessions;")
        .unwrap();
    for (id, timestamp) in [
        ("compact", "2024-09-30T22:00:00+0530"),
        ("minute_z", "2024-09-30T16:30Z"),
        ("minute_offset", "2024-09-30T22:00+0530"),
    ] {
        db.execute("INSERT INTO sessions(session_id,timestamp,date,model,provider,input_tokens,total_tokens,call_count,updated_at) VALUES(?1,?2,'2024-09-30','gpt-5.5','codex',100,100,1,?2)", [id, timestamp]).unwrap();
        db.execute("INSERT INTO token_events(session_id,step_index,timestamp,model,provider,input_tokens,total_tokens,event_id) VALUES(?1,0,?2,'gpt-5.5','codex',100,100,?1)", [id, timestamp]).unwrap();
    }
    let result =
        server.json("/api/usage?time_range=custom&start=2024-09-30&end=2024-09-30&view=summary");
    assert_eq!(result["summary"]["total_tokens"], 300);
    assert_eq!(result["timeline"][0]["total_tokens"], 300);
}

#[test]
fn codex_captures_compact_offsets() {
    let dir = tempfile::tempdir().unwrap();
    let transcript = dir.path().join("input.jsonl");
    let db = dir.path().join("usage.db");
    fs::write(&transcript, json!({"type":"token_usage_record","timestamp":"2024-09-30T22:00:00+0530","payload":{"thread_id":"unit","model":"gpt-5.5","response_id":"resp","usage":{"input_tokens":100,"output_tokens":20}}}).to_string()).unwrap();
    let mut child = Command::new(env!("CARGO_BIN_EXE_ai-usage-dashboard"))
        .args(["codex-hook", "--db"])
        .arg(&db)
        .env("AI_USAGE_TIMEZONE", "Asia/Kolkata")
        .env("AI_USAGE_OFFLINE", "1")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    write!(
        child.stdin.take().unwrap(),
        "{}",
        json!({"hook_event_name":"Stop","session_id":"unit","transcript_path":transcript})
    )
    .unwrap();
    let result = child.wait_with_output().unwrap();
    assert!(
        result.status.success(),
        "{}",
        String::from_utf8_lossy(&result.stderr)
    );
    let db = Connection::open(&db).unwrap();
    let result: (String, i64) = db
        .query_row(
            "SELECT timestamp,timestamp_missing FROM token_events",
            [],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .unwrap();
    assert_eq!(result, ("2024-09-30T16:30:00+00:00".to_string(), 0));
}

#[test]
fn agy_recorded_and_estimated_timestamps_use_dashboard_timezone() {
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path().join("agy");
    let db = dir.path().join("usage.db");
    for (id, record) in [
        (
            "recorded",
            json!({"type":"PLANNER_RESPONSE","created_at":"2024-12-31T23:45:00","input_tokens":10,"cache_read_tokens":2,"output_tokens":3}),
        ),
        (
            "estimated",
            json!({"type":"PLANNER_RESPONSE","created_at":"2024-12-31T23:45:00","content":"hello there"}),
        ),
        (
            "explicit",
            json!({"type":"PLANNER_RESPONSE","created_at":"2024-12-31T23:45:00Z","input_tokens":10,"cache_read_tokens":2,"output_tokens":3}),
        ),
    ] {
        let path = root.join("brain").join(id).join("transcript.jsonl");
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, record.to_string()).unwrap();
    }
    let result = Command::new(env!("CARGO_BIN_EXE_ai-usage-dashboard"))
        .args(["agy-hook", "--backfill", "--agy-dir"])
        .arg(&root)
        .arg("--db")
        .arg(&db)
        .env("AI_USAGE_TIMEZONE", "Asia/Kolkata")
        .env("AI_USAGE_OFFLINE", "1")
        .output()
        .unwrap();
    assert!(
        result.status.success(),
        "{}",
        String::from_utf8_lossy(&result.stderr)
    );
    let db = Connection::open(&db).unwrap();
    for (id, expected) in [
        ("recorded", "2024-12-31T18:15:00+00:00"),
        ("estimated", "2024-12-31T18:15:00+00:00"),
        ("explicit", "2024-12-31T23:45:00+00:00"),
    ] {
        let timestamp: String = db
            .query_row(
                "SELECT timestamp FROM token_events WHERE session_id=?",
                [id],
                |r| r.get(0),
            )
            .unwrap();
        assert_eq!(timestamp, expected, "{id}");
    }
}
