use super::*;
use std::io::Write;
use tempfile::tempdir;

fn write_jsonl(path: &Path, records: &[Value]) {
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    let mut f = fs::File::create(path).unwrap();
    for r in records {
        writeln!(f, "{r}").unwrap();
    }
}
fn assistant(id: &str, out: i64, ts: &str) -> Value {
    json!({"type":"assistant","sessionId":"sess-1","timestamp":ts,"parentUuid":"u1","message":{
        "id":id,"role":"assistant","model":"claude-sonnet-4-5","stop_reason":"end_turn",
        "content":[{"type":"text","text":"SECRET RESPONSE BODY"}],
        "usage":{"input_tokens":10,"cache_read_input_tokens":100,"cache_creation_input_tokens":20,"output_tokens":out}}})
}
#[test]
fn parsing_keeps_final_cumulative_response_and_correct_cache_totals() {
    let temp = tempdir().unwrap();
    let path = temp.path().join("sess-1.jsonl");
    write_jsonl(
        &path,
        &[
            json!({"type":"user","sessionId":"sess-1","uuid":"u1","timestamp":"2026-09-01T10:00:00Z","message":{"content":"<tag> First title "}}),
            assistant("m1", 5, "2026-09-01T10:00:05Z"),
            assistant("m1", 50, "2026-09-01T10:00:06Z"),
            assistant("m2", 70, "2026-09-01T10:01:00Z"),
        ],
    );
    let s = parse(&path).unwrap().unwrap();
    assert_eq!(s.title, "First title");
    assert_eq!(s.calls, 2);
    assert_eq!(s.tokens.total(), 380);
    assert_eq!(s.tokens.cached, 200);
    assert_eq!(s.tokens.w5, 40);
    assert_eq!(s.events[0].id, "m1");
    assert_eq!(s.events[0].tokens.output, 50);
    assert_eq!(s.events[0].metadata["tps_duration_seconds"], 6.0);
    assert!(!format!("{s:?}").contains("SECRET RESPONSE BODY"));
}
#[test]
fn empty_nested_usage_falls_back_to_the_record_and_nonempty_nested_usage_wins() {
    let temp = tempdir().unwrap();
    let path = temp.path().join("fallback.jsonl");
    let mut outer = assistant("m1", 5, "2024-09-30T10:00:00Z");
    outer["message"]["usage"] = json!({});
    outer["usage"] = json!({"input_tokens":100,"output_tokens":20});
    let mut both = assistant("m2", 5, "2024-09-30T10:00:01Z");
    both["usage"] = json!({"input_tokens":999});
    write_jsonl(&path, &[outer, both]);
    let snap = parse(&path).unwrap().unwrap();
    assert_eq!(snap.calls, 2);
    assert_eq!(snap.events[0].tokens.total(), 120);
    assert_eq!(snap.events[1].tokens.total(), 135);
}

#[test]
fn empty_final_observation_cannot_erase_usage_for_the_same_response() {
    let temp = tempdir().unwrap();
    let path = temp.path().join("last.jsonl");
    let first = assistant("m1", 5, "2024-09-30T10:00:00Z");
    let mut last = assistant("m1", 5, "2024-10-01T10:00:00Z");
    last["message"]["usage"] = json!({});
    let mut both_empty = last.clone();
    both_empty["usage"] = json!({});
    for update in [last, both_empty] {
        write_jsonl(&path, &[first.clone(), update]);
        let snap = parse(&path).unwrap().expect("earlier usage");
        assert_eq!(snap.calls, 1);
        assert_eq!(snap.tokens.total(), 135);
        assert_eq!(snap.events[0].at.unwrap().timestamp(), 1727690400);
    }
}

#[test]
fn derives_ttft_only_for_unique_unambiguous_requests() {
    let temp = tempdir().unwrap();
    let path = temp.path().join("s.jsonl");
    let request = json!({"type":"api-request","id":"r1","timestamp":"2026-09-01T10:00:00Z"});
    let mut first = assistant("m1", 1, "2026-09-01T10:00:03Z");
    first["requestRef"] = json!("r1");
    first["thinkingDurationMs"] = json!(1000);
    first["message"]["content"] = json!([{"type":"thinking"}]);
    let mut last = assistant("m1", 50, "2026-09-01T10:00:05Z");
    last["requestRef"] = json!("r1");
    write_jsonl(&path, &[request.clone(), first.clone(), last.clone()]);
    assert_eq!(
        parse(&path).unwrap().unwrap().events[0].metadata["ttft_seconds"],
        2.0
    );
    write_jsonl(&path, &[request.clone(), first.clone(), request, last]);
    assert!(
        parse(&path).unwrap().unwrap().events[0]
            .metadata
            .get("ttft_seconds")
            .is_none()
    );
    let mut other = first.clone();
    other["message"]["id"] = json!("m2");
    write_jsonl(
        &path,
        &[
            json!({"type":"api-request","id":"r1","timestamp":"2026-09-01T10:00:00Z"}),
            first,
            other,
        ],
    );
    assert!(
        parse(&path).unwrap().unwrap().events[0]
            .metadata
            .get("ttft_seconds")
            .is_none()
    );
}
#[test]
fn targets_ignore_unrelated_and_capture_subagent_and_session_sweep() {
    let temp = tempdir().unwrap();
    let main = temp.path().join("s.jsonl");
    write_jsonl(&main, &[]);
    let sub = temp.path().join("s/subagents/agent-a.jsonl");
    write_jsonl(&sub, &[]);
    assert!(
        capture_targets(&json!({"hook_event_name":"PreToolUse","transcript_path":main}))
            .unwrap()
            .is_empty()
    );
    assert_eq!(capture_targets(&json!({"hook_event_name":"SubagentStop","transcript_path":main,"agent_transcript_path":sub})).unwrap(),vec![sub.clone()]);
    assert_eq!(
        capture_targets(&json!({"hook_event_name":"SessionEnd","transcript_path":main})).unwrap(),
        vec![main, sub]
    );
}
#[test]
fn subagent_session_uses_transcript_filename_and_sidechain() {
    let temp = tempdir().unwrap();
    let path = temp.path().join("s/subagents/agent-abc.jsonl");
    let mut r = assistant("m1", 5, "2026-09-01T10:00:05Z");
    r["isSidechain"] = json!(true);
    write_jsonl(&path, &[r]);
    let s = parse(&path).unwrap().unwrap();
    assert_eq!(s.id, "agent-abc");
    assert_eq!(s.title, "Claude Code Subagent agent-ab");
}
#[test]
fn revisions_preserve_source_hashes_and_fragments() {
    let temp = tempdir().unwrap();
    let a = temp.path().join("a.jsonl");
    let b = temp.path().join("b.jsonl");
    write_jsonl(&a, &[assistant("m1", 5, "2026-09-01T10:00:05Z")]);
    write_jsonl(&b, &[assistant("m2", 7, "2026-09-01T10:00:06Z")]);
    let first = stable(&a).unwrap().unwrap();
    let second = stable(&b).unwrap().unwrap();
    let source_a = first.metadata["capture_source_hash"]
        .as_str()
        .unwrap()
        .to_string();
    assert_eq!(first.events[0].metadata["capture_source_hash"], source_a);
    let result = merge_by_id(vec![first, second]);
    assert_eq!(result.len(), 1);
    assert_eq!(result[0].calls, 2);
    assert_eq!(result[0].metadata["capture_quality"], "merged-fragments");
    assert_eq!(
        result[0].metadata["capture_sources"]
            .as_object()
            .unwrap()
            .len(),
        2
    );
}
#[test]
fn hook_replay_and_subagent_write_to_sqlite_without_transcript_text() {
    let temp = tempdir().unwrap();
    let main = temp.path().join("project/sess-1.jsonl");
    let first = assistant("m1", 5, "2026-09-01T10:00:05Z");
    let final_r = assistant("m1", 50, "2026-09-01T10:00:06Z");
    let second = assistant("m2", 70, "2026-09-01T10:01:00Z");
    write_jsonl(&main, &[first, final_r, second]);
    let child = temp.path().join("project/sess-1/subagents/agent-a.jsonl");
    let mut child_event = assistant("m3", 30, "2026-09-01T10:00:30Z");
    child_event["isSidechain"] = json!(true);
    write_jsonl(&child, &[child_event]);
    let db = temp.path().join("usage.db");
    let payload = json!({"hook_event_name":"Stop","transcript_path":main});
    let catalog = crate::pricing::Catalog::bundled();
    assert_eq!(
        process_hook_with_catalog(&payload, &db, &catalog).unwrap(),
        Some(380)
    );
    assert_eq!(
        process_hook_with_catalog(&payload, &db, &catalog).unwrap(),
        Some(380)
    );
    assert_eq!(
        process_hook_with_catalog(
            &json!({"hook_event_name":"SubagentStop","agent_transcript_path":child}),
            &db,
            &catalog
        )
        .unwrap(),
        Some(160)
    );
    let conn = rusqlite::Connection::open(&db).unwrap();
    let counts: (i64, i64) = conn
        .query_row(
            "SELECT COUNT(*),SUM(total_tokens) FROM token_events",
            [],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .unwrap();
    assert_eq!(counts, (3, 540));
    let leaked: i64 = conn
        .query_row(
            "SELECT COUNT(*) FROM token_events WHERE instr(metadata_json,'SECRET RESPONSE BODY')>0",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(leaked, 0);
    let source_count:i64=conn.query_row("SELECT count(*) FROM sessions WHERE json_extract(metadata_json,'$.capture_sources') IS NOT NULL",[],|r|r.get(0)).unwrap();
    assert_eq!(source_count, 2);
}
#[test]
fn updated_transcript_replaces_tail_and_late_correction() {
    let temp = tempdir().unwrap();
    let file = temp.path().join("project/s.jsonl");
    let first = assistant("m1", 5, "2026-09-01T10:00:05Z");
    let last = assistant("m1", 50, "2026-09-01T10:00:06Z");
    let more = assistant("m2", 70, "2026-09-01T10:01:00Z");
    let db = temp.path().join("usage.db");
    let payload = json!({"hook_event_name":"Stop","transcript_path":file});
    let catalog = crate::pricing::Catalog::bundled();
    write_jsonl(&file, &[first, last.clone(), more]);
    assert_eq!(
        process_hook_with_catalog(&payload, &db, &catalog).unwrap(),
        Some(380)
    );
    let conn = rusqlite::Connection::open(&db).unwrap();
    let q = || {
        conn.query_row(
            "SELECT COUNT(*),sum(total_tokens) FROM token_events",
            [],
            |r| Ok((r.get::<_, i64>(0)?, r.get::<_, i64>(1)?)),
        )
        .unwrap()
    };
    assert_eq!(q(), (2, 380));
    write_jsonl(&file, &[last]);
    assert_eq!(
        process_hook_with_catalog(&payload, &db, &catalog).unwrap(),
        Some(180)
    );
    assert_eq!(q(), (1, 180));
}
#[test]
fn backfill_discovers_fragments_and_does_not_enable_capture_when_disabled() {
    let temp = tempdir().unwrap();
    let root = temp.path().join("config");
    let a = root.join("projects/project/a.jsonl");
    let b = root.join("sessions/b.jsonl");
    let history = root.join("history.jsonl");
    write_jsonl(&a, &[assistant("m1", 5, "2026-09-01T10:00:05Z")]);
    write_jsonl(&b, &[assistant("m2", 50, "2026-09-01T10:00:06Z")]);
    write_jsonl(&history, &[assistant("m3", 100, "2026-09-01T10:01:00Z")]);
    let db = temp.path().join("db");
    let catalog = crate::pricing::Catalog::bundled();
    assert_eq!(
        backfill_with_catalog(&db, &root, false, &catalog).unwrap(),
        (1, 2)
    );
    let c = rusqlite::Connection::open(&db).unwrap();
    let result: (i64, i64) = c
        .query_row(
            "select count(*),sum(total_tokens) from token_events",
            [],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .unwrap();
    assert_eq!(result, (2, 315));
    assert_eq!(
        c.query_row("select count(*) from usage_capture_state", [], |r| r
            .get::<_, i64>(0))
            .unwrap(),
        0
    );
    assert_eq!(
        backfill_with_catalog(&db, &root, true, &catalog).unwrap(),
        (1, 2)
    );
    assert_eq!(
        c.query_row(
            "select enabled from usage_capture_state where provider='claude-code'",
            [],
            |r| r.get::<_, i64>(0)
        )
        .unwrap(),
        1
    );
}

#[test]
fn timestamp_formats_survive_capture_and_persistence() {
    let temp = tempdir().unwrap();
    let path = temp.path().join("formats.jsonl");
    let db = temp.path().join("usage.db");
    let cases = [
        (json!(1727690400), "2024-09-30T10:00:00+00:00"),
        (json!(1727690400000_i64), "2024-09-30T10:00:00+00:00"),
        (json!("1727690400"), "2024-09-30T10:00:00+00:00"),
        (json!("2024-09-30T10:00:00"), "2024-09-30T10:00:00+00:00"),
    ];
    for (i, (value, expected)) in cases.into_iter().enumerate() {
        let mut row = assistant(&format!("m{i}"), 5, "2024-09-30T10:00:00Z");
        row["timestamp"] = value;
        write_jsonl(&path, &[row]);
        let mut snap = parse_in_zone(&path, chrono_tz::UTC).unwrap().unwrap();
        snap.id = format!("case-{i}");
        assert_eq!(snap.events[0].at.unwrap().to_rfc3339(), expected);
        writer::write(&db, "claude-code", &[snap], None).unwrap();
    }
    let conn = rusqlite::Connection::open(db).unwrap();
    let count: i64 = conn.query_row("SELECT count(*) FROM token_events WHERE timestamp_missing=0 AND timestamp='2024-09-30T10:00:00+00:00'", [], |r| r.get(0)).unwrap();
    assert_eq!(count, 4);
}

#[test]
fn numeric_request_timestamps_produce_ttft() {
    let temp = tempdir().unwrap();
    let path = temp.path().join("s.jsonl");
    let request = json!({"type":"api-request","id":"r1","timestamp":1727690400000_i64});
    let mut first = assistant("m1", 1, "2024-09-30T10:00:03Z");
    first["requestRef"] = json!("r1");
    first["thinkingDurationMs"] = json!(1000);
    first["message"]["content"] = json!([{"type":"thinking"}]);
    let mut last = assistant("m1", 50, "2024-09-30T10:00:05Z");
    last["requestRef"] = json!("r1");
    write_jsonl(&path, &[request, first, last]);
    assert_eq!(
        parse(&path).unwrap().unwrap().events[0].metadata["ttft_seconds"],
        2.0
    );
}
