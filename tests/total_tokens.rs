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
fn simulation_preserves_total_only_calls_in_every_bucket() {
    let server = Server::new();
    let db = server.seed();
    db.execute_batch(
        "UPDATE sessions SET input_tokens=0,cached_input_tokens=0,output_tokens=0,total_tokens=214;
         UPDATE token_events SET input_tokens=0,cached_input_tokens=0,output_tokens=0,total_tokens=214;",
    )
    .unwrap();
    let base = "/api/routing-simulation?time_range=all";
    let options = server.json(base);
    assert_eq!(options["source_models"][0]["total_tokens"], 214);
    for (src, dest, bucket) in [
        ("gpt-5.5", "gpt-4o", "routed"),
        ("gpt-4o", "gpt-5.5", "untouched"),
        ("gpt-5.5", "unknown-destination", "excluded"),
    ] {
        let scenario = server.json(&format!(
            "{base}&source_model={src}&destination_model={dest}"
        ));
        let counts = &scenario[bucket];
        assert_eq!(counts["call_count"], 1, "{bucket}");
        assert_eq!(counts["total_tokens"], 214, "{bucket}");
        for field in ["uncached_input", "cached_input", "cache_write", "output"] {
            assert_eq!(counts[field], 0, "{bucket}.{field}");
        }
    }
}

#[test]
fn total_only_codex_capture_roundtrips_and_appears_on_its_event_date() {
    let server = Server::new();
    let existing = server.seed();
    existing.execute_batch("PRAGMA user_version=1; UPDATE sessions SET timestamp='2026-11-30T00:00:00Z', date='2026-11-30', activity_at='2026-11-30T00:00:00Z'; UPDATE token_events SET timestamp='2026-11-30T00:00:00Z';").unwrap();
    drop(existing);
    let path = server.root.path().join("rollout.jsonl");
    let transcript = [
        json!({"type":"session_meta","timestamp":"2026-12-02T00:00:00Z","payload":{"id":"unit"}}),
        json!({"type":"turn_context","timestamp":"2026-12-02T00:00:01Z","payload":{"turn_id":"t","model":"gpt-5.5"}}),
        json!({"type":"token_usage_record","timestamp":"2026-12-02T00:00:02Z","payload":{"thread_id":"unit","turn_id":"t","response_id":"resp_total","usage":{"total_tokens":214}}}),
    ];
    fs::write(
        &path,
        transcript
            .iter()
            .map(|v| format!("{v}\n"))
            .collect::<String>(),
    )
    .unwrap();
    let dbpath = server.root.path().join("usage.db");
    let mut hook = Command::new(env!("CARGO_BIN_EXE_ai-usage-dashboard"))
        .env_clear()
        .env("HOME", server.root.path())
        .env("AI_USAGE_OFFLINE", "1")
        .env("AI_USAGE_TIMEZONE", "UTC")
        .env("CODEX_HOME", server.root.path().join("codex"))
        .args(["codex-hook", "--db", dbpath.to_str().unwrap()])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    write!(
        hook.stdin.take().unwrap(),
        "{}",
        json!({"hook_event_name":"Stop","session_id":"unit","transcript_path":path})
    )
    .unwrap();
    assert!(hook.wait_with_output().unwrap().status.success());
    let db = Connection::open(&dbpath).unwrap();
    assert_eq!(
        db.query_row(
            "SELECT input_tokens,output_tokens,total_tokens FROM token_events WHERE event_id='resp_total'",
            [],
            |r| Ok((
                r.get::<_, i64>(0)?,
                r.get::<_, i64>(1)?,
                r.get::<_, i64>(2)?
            ))
        )
        .unwrap(),
        (0, 0, 214)
    );
    for query in [
        "/api/usage?time_range=all&view=summary",
        "/api/usage?time_range=custom&start=2026-12-02&end=2026-12-02&view=summary",
    ] {
        let result = server.json(query);
        let expected_total = if query.contains("time_range=all") {
            334
        } else {
            214
        };
        assert_eq!(result["summary"]["total_tokens"], expected_total, "{query}");
        assert_eq!(
            result["timeline"]
                .as_array()
                .unwrap()
                .iter()
                .find(|v| v["date"] == "2026-12-02")
                .unwrap()["total_tokens"],
            214,
            "{query}"
        );
        assert_eq!(
            result["models"][0]["total_tokens"], expected_total,
            "{query}"
        );
    }
}

#[test]
fn total_only_and_component_calls_keep_both_counts() {
    let server = Server::new();
    let path = server.root.path().join("mixed.jsonl");
    let records = [
        json!({"type":"session_meta","timestamp":"2026-12-02T00:00:00Z","payload":{"id":"mixed"}}),
        json!({"type":"turn_context","timestamp":"2026-12-02T00:00:01Z","payload":{"turn_id":"t","model":"gpt-5.5"}}),
        json!({"type":"token_usage_record","timestamp":"2026-12-02T00:00:02Z","payload":{"thread_id":"mixed","turn_id":"t","response_id":"resp_one","usage":{"input_tokens":90,"output_tokens":10,"total_tokens":100}}}),
        json!({"type":"token_usage_record","timestamp":"2026-12-02T00:00:03Z","payload":{"thread_id":"mixed","turn_id":"t","response_id":"resp_two","usage":{"total_tokens":214}}}),
    ];
    fs::write(
        &path,
        records.iter().map(|v| format!("{v}\n")).collect::<String>(),
    )
    .unwrap();
    let dbpath = server.root.path().join("usage.db");
    for attempt in 0..2 {
        if attempt == 1 {
            fs::OpenOptions::new()
                .append(true)
                .open(&path)
                .unwrap()
                .write_all(b"\n")
                .unwrap();
        }
        let mut hook = Command::new(env!("CARGO_BIN_EXE_ai-usage-dashboard"))
            .env_clear()
            .env("HOME", server.root.path())
            .env("AI_USAGE_OFFLINE", "1")
            .env("AI_USAGE_TIMEZONE", "UTC")
            .env("CODEX_HOME", server.root.path().join("codex"))
            .args(["codex-hook", "--db", dbpath.to_str().unwrap()])
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .unwrap();
        write!(
            hook.stdin.take().unwrap(),
            "{}",
            json!({"hook_event_name":"Stop","session_id":"mixed","transcript_path":path})
        )
        .unwrap();
        assert!(hook.wait_with_output().unwrap().status.success());
    }
    let db = Connection::open(&dbpath).unwrap();
    let session: (i64, i64, i64) = db
        .query_row(
            "SELECT input_tokens,output_tokens,total_tokens FROM sessions",
            [],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)),
        )
        .unwrap();
    assert_eq!(session, (90, 10, 314));
    for query in [
        "/api/usage?time_range=all&view=summary",
        "/api/usage?time_range=custom&start=2026-12-02&end=2026-12-02&view=summary",
    ] {
        let result = server.json(query);
        assert_eq!(result["summary"]["total_tokens"], 314, "{query}");
        assert_eq!(result["summary"]["uncached_input"], 90, "{query}");
        assert_eq!(result["summary"]["output"], 10, "{query}");
        assert_eq!(
            result["timeline"]
                .as_array()
                .unwrap()
                .iter()
                .find(|v| v["date"] == "2026-12-02")
                .unwrap()["total_tokens"],
            314,
            "{query}"
        );
        assert_eq!(result["models"][0]["total_tokens"], 314, "{query}");
    }
}

#[test]
fn cumulative_total_remainder_does_not_invent_a_call() {
    let server = Server::new();
    let path = server.root.path().join("cumulative.jsonl");
    let records = [
        json!({"type":"session_meta","timestamp":"2026-12-02T00:00:00Z","payload":{"id":"cumulative"}}),
        json!({"type":"turn_context","timestamp":"2026-12-02T00:00:01Z","payload":{"turn_id":"t","model":"gpt-5.5"}}),
        json!({"type":"token_usage_record","timestamp":"2026-12-02T00:00:02Z","payload":{"thread_id":"cumulative","turn_id":"t","response_id":"resp_one","usage":{"input_tokens":90,"output_tokens":10,"total_tokens":100}}}),
        json!({"type":"event_msg","timestamp":"2026-12-02T00:00:03Z","payload":{"type":"token_count","info":{"total_token_usage":{"total_tokens":120}}}}),
    ];
    fs::write(
        &path,
        records.iter().map(|v| format!("{v}\n")).collect::<String>(),
    )
    .unwrap();
    let dbpath = server.root.path().join("usage.db");
    let mut hook = Command::new(env!("CARGO_BIN_EXE_ai-usage-dashboard"))
        .env_clear()
        .env("HOME", server.root.path())
        .env("AI_USAGE_OFFLINE", "1")
        .env("AI_USAGE_TIMEZONE", "UTC")
        .env("CODEX_HOME", server.root.path().join("codex"))
        .args(["codex-hook", "--db", dbpath.to_str().unwrap()])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    write!(
        hook.stdin.take().unwrap(),
        "{}",
        json!({"hook_event_name":"Stop","session_id":"cumulative","transcript_path":path})
    )
    .unwrap();
    assert!(hook.wait_with_output().unwrap().status.success());
    let db = Connection::open(&dbpath).unwrap();
    let session: (i64, i64) = db
        .query_row("SELECT total_tokens,call_count FROM sessions", [], |r| {
            Ok((r.get(0)?, r.get(1)?))
        })
        .unwrap();
    assert_eq!(session, (120, 1));
}

#[test]
fn empty_codex_home_falls_back_to_default_metadata() {
    let home = tempfile::tempdir().unwrap();
    let root = home.path().join(".codex");
    fs::create_dir(&root).unwrap();
    let state = Connection::open(root.join("state_5.sqlite")).unwrap();
    state.execute_batch("CREATE TABLE threads(id TEXT, title TEXT, model TEXT, reasoning_effort TEXT, tokens_used INTEGER, created_at INTEGER, rollout_path TEXT); INSERT INTO threads VALUES ('empty-home','Metadata title','gpt-5.5',NULL,0,NULL,NULL);").unwrap();
    let path = home.path().join("rollout.jsonl");
    let records = [
        json!({"type":"session_meta","timestamp":"2026-12-02T00:00:00Z","payload":{"id":"empty-home"}}),
        json!({"type":"token_usage_record","timestamp":"2026-12-02T00:00:02Z","payload":{"thread_id":"empty-home","response_id":"resp_total","usage":{"total_tokens":214}}}),
    ];
    fs::write(
        &path,
        records.iter().map(|v| format!("{v}\n")).collect::<String>(),
    )
    .unwrap();
    let dbpath = home.path().join("usage.db");
    let mut hook = Command::new(env!("CARGO_BIN_EXE_ai-usage-dashboard"))
        .env_clear()
        .env("HOME", home.path())
        .env("CODEX_HOME", "")
        .env("AI_USAGE_OFFLINE", "1")
        .env("AI_USAGE_TIMEZONE", "UTC")
        .current_dir(home.path())
        .args(["codex-hook", "--db", dbpath.to_str().unwrap()])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .unwrap();
    write!(
        hook.stdin.take().unwrap(),
        "{}",
        json!({"hook_event_name":"Stop","session_id":"empty-home","transcript_path":path})
    )
    .unwrap();
    assert!(hook.wait_with_output().unwrap().status.success());
    let db = Connection::open(&dbpath).unwrap();
    let (title, model): (String, String) = db
        .query_row("SELECT title,model FROM sessions", [], |r| {
            Ok((r.get(0)?, r.get(1)?))
        })
        .unwrap();
    assert_eq!(
        (title.as_str(), model.as_str()),
        ("Metadata title", "gpt-5.5")
    );
}
