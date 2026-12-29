use super::*;

fn sample(records: &[(&str, Value)]) -> Snapshot {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("rollout.jsonl");
    let mut text = String::new();
    for (i, (kind, payload)) in records.iter().enumerate() {
        text.push_str(
            &json!({"timestamp":format!("2026-12-01T00:00:{i:02}Z"),"type":kind,"payload":payload})
                .to_string(),
        );
        text.push('\n');
    }
    fs::write(&path, text).unwrap();
    capture(
        &path,
        "child",
        &Thread::default(),
        None,
        &Catalog::from_path(&dir.path().join("no-pricing-cache")),
        None,
    )
    .unwrap()
    .unwrap()
}
#[test]
fn desktop_setting_only_changes_following_turn() {
    let settings = |tier| {
        (
            "event_msg",
            json!({"type":"thread_settings_applied","thread_id":"child","thread_settings":{"service_tier":tier}}),
        )
    };
    let start = |turn| ("event_msg", json!({"type":"task_started","turn_id":turn}));
    let context = |turn| {
        (
            "turn_context",
            json!({"turn_id":turn,"model":"gpt-6.3-astra"}),
        )
    };
    let response = |turn, id| {
        (
            "token_usage_record",
            json!({"thread_id":"child","turn_id":turn,"response_id":id,"usage":{"input_tokens":1000,"cached_input_tokens":100,"output_tokens":10}}),
        )
    };
    let s = sample(&[
        ("session_meta", json!({"id":"child"})),
        start("a"),
        context("a"),
        settings("priority"),
        response("a", 1),
        settings("default"),
        response("a", 2),
        response("a", 2),
        start("b"),
        context("b"),
        response("b", 3),
    ]);
    assert_eq!(s.tokens.total(), 3030);
    assert!((s.cost.unwrap().usd - 0.0382).abs() < 1e-12);
    assert_eq!(
        s.events
            .iter()
            .map(|e| e.metadata["service_tier"].as_str().unwrap())
            .collect::<Vec<_>>(),
        ["priority", "priority", "default"]
    );
}

#[test]
fn cumulative_total_without_components_preserves_observed_calls() {
    let s = sample(&[
        ("session_meta", json!({"id":"child"})),
        ("turn_context", json!({"turn_id":"a","model":"gpt-5.5"})),
        (
            "token_usage_record",
            json!({"thread_id":"child","turn_id":"a","response_id":"resp_a","usage":{"input_tokens":90,"output_tokens":10,"total_tokens":100}}),
        ),
        (
            "event_msg",
            json!({"type":"token_count","info":{"total_token_usage":{"total_tokens":120}}}),
        ),
    ]);
    assert_eq!(s.tokens.total(), 120);
    assert_eq!(s.events.iter().map(|e| e.tokens.total()).sum::<i64>(), 120);
    assert_eq!(s.events[0].tokens.uncached, 90);
    assert_eq!(s.events[0].tokens.output, 10);
    assert_eq!(
        s.events.iter().map(|e| e.tokens.unclassified).sum::<i64>(),
        20
    );
}

#[test]
fn reconciliation_keeps_unknown_calls_unclassified() {
    let s = sample(&[
        ("session_meta", json!({"id":"child"})),
        ("turn_context", json!({"turn_id":"a","model":"gpt-5.5"})),
        (
            "token_usage_record",
            json!({"thread_id":"child","turn_id":"a","response_id":"known","usage":{"input_tokens":90,"output_tokens":10,"total_tokens":100}}),
        ),
        (
            "token_usage_record",
            json!({"thread_id":"child","turn_id":"a","response_id":"unknown","usage":{"total_tokens":214},"thread_token_usage":{"input_tokens":120,"output_tokens":10,"total_tokens":344}}),
        ),
    ]);
    assert_eq!(s.tokens.total(), 344);
    assert_eq!(s.events.iter().map(|e| e.tokens.total()).sum::<i64>(), 344);
    let unknown = s.events.iter().find(|e| e.id == "unknown").unwrap();
    assert_eq!(unknown.tokens.unclassified, 214);
    assert_eq!(unknown.tokens.input(), 0);
}
#[test]
fn fork_ignores_parent_cumulative_and_attaches_ttft() {
    let s = sample(&[
        (
            "session_meta",
            json!({"id":"child","forked_from_id":"parent"}),
        ),
        (
            "event_msg",
            json!({"type":"thread_settings_applied","thread_id":"child","thread_settings":{"service_tier":"fast","model":"gpt-5-codex"}}),
        ),
        ("event_msg", json!({"type":"task_started","turn_id":"a"})),
        (
            "response_item",
            json!({"type":"message","role":"user","content":"do not store"}),
        ),
        ("response_item", json!({"type":"reasoning"})),
        (
            "token_usage_record",
            json!({"thread_id":"child","turn_id":"a","usage":{"input_tokens":23,"output_tokens":5},"thread_token_usage":{"input_tokens":999}}),
        ),
        (
            "event_msg",
            json!({"type":"task_complete","turn_id":"a","time_to_first_token_ms":500}),
        ),
    ]);
    assert_eq!(s.tokens.total(), 28);
    assert_eq!(s.events[0].metadata["ttft_seconds"], 0.5);
    assert_eq!(s.events[0].metadata["tps_duration_seconds"], 2.);
    assert!(!format!("{s:?}").contains("do not store"));
}
#[test]
fn legacy_and_modern_streams_do_not_double_count() {
    let s = sample(&[
        ("token_usage_record", json!({"usage":{"input_tokens":8}})),
        (
            "event_msg",
            json!({"type":"token_count","info":{"total_token_usage":{"input_tokens":8}}}),
        ),
        (
            "event_msg",
            json!({"type":"token_count","info":{"total_token_usage":{"input_tokens":13},"last_token_usage":{"input_tokens":5}}}),
        ),
    ]);
    assert_eq!(s.tokens.total(), 13);
    assert_eq!(s.events.len(), 2);
    assert_eq!(s.events[1].metadata["request_input_tokens"], 5);
}
#[test]
fn truncated_record_aborts_even_if_followed_by_usage() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("rollout.jsonl");
    fs::write(
        &path,
        "{\n{\"type\":\"token_usage_record\",\"payload\":{\"usage\":{\"input_tokens\":5}}}\n",
    )
    .unwrap();
    assert!(capture(&path, "x", &Thread::default(), None, &Catalog::load(), None).is_err());
}
#[test]
fn subagent_uses_its_own_metadata_only() {
    let temp = tempfile::tempdir().unwrap();
    let path = temp.path().join("child.jsonl");
    fs::write(
        &path,
        json!({"type":"token_usage_record","payload":{"usage":{"input_tokens":4}}}).to_string(),
    )
    .unwrap();
    let s=from_payload(&json!({"hook_event_name":"SubagentStop","agent_id":"c","agent_transcript_path":path,"session_id":"p","model":"parent-model"}),temp.path(),None).unwrap().unwrap();
    assert_eq!(s.id, "c");
    assert_ne!(s.events[0].model, "parent-model");
}

#[test]
fn backfill_rejects_overlapping_sources_then_imports_disjoint_history_atomically() {
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path();
    let id = "01a0fcd9-a16d-7db2-88f0-b31464da79ff";
    let first = root.join(format!("rollout-a-{id}.jsonl"));
    let second = root.join(format!("rollout-b-{id}.jsonl"));
    let db = root.join("usage.db");
    let event = |n: u32, sec: u32| {
        json!({"type":"token_usage_record","timestamp":format!("2026-12-20T00:00:{sec:02}Z"),"payload":{"thread_id":id,"model":"gpt-6.1-terra","response_id":format!("resp_{n}"),"usage":{"input_tokens":n}}}).to_string()
    };
    fs::write(&first, event(10, 0)).unwrap();
    fs::write(&second, event(20, 0)).unwrap();
    let cli = |mode: &str| {
        run(&[
            mode.to_owned(),
            "--db".into(),
            db.to_string_lossy().into(),
            "--codex-dir".into(),
            root.to_string_lossy().into(),
        ])
    };
    assert!(cli("--backfill").is_err());
    assert!(!db.exists());
    fs::write(&second, event(20, 2)).unwrap();
    cli("--backfill").unwrap();
    let stats = || writer::status(&db).unwrap()["providers"]["codex"].clone();
    let snapshot = stats();
    assert_eq!(snapshot["capture_enabled"], true);
    assert_eq!(snapshot["total_tokens"], 30);
    assert_eq!(snapshot["events"], 2);
    fs::write(&second, event(25, 2)).unwrap();
    cli("--backfill").unwrap();
    assert_eq!(stats()["total_tokens"], 30);
    cli("--refresh-history").unwrap();
    assert_eq!(stats()["total_tokens"], 35);
}

#[test]
fn unknown_tier_and_request_size_survive_reconciliation() {
    let s = sample(&[
        (
            "token_usage_record",
            json!({"response_id":"a","usage":{"input_tokens":272000},"service_tier":"priority"}),
        ),
        (
            "token_usage_record",
            json!({"response_id":"b","usage":{"input_tokens":272001},"thread_token_usage":{"input_tokens":600000},"service_tier":"not_public"}),
        ),
    ]);
    assert_eq!(s.tokens.total(), 600000);
    assert_eq!(
        s.events.iter().map(|e| e.tokens.total()).sum::<i64>(),
        600000
    );
    assert_eq!(s.events[0].metadata["request_input_tokens"], 272000);
    assert_eq!(s.events[1].metadata["request_input_tokens"], 272001);
    assert_eq!(s.events[0].metadata["_clear_service_tier"], true);
    assert_eq!(s.events[1].metadata["service_tier"], "unknown");
}

#[test]
fn state_estimate_is_only_for_backfill() {
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path();
    let db = root.join("usage.db");
    let path = root.join("empty.jsonl");
    fs::write(&path, "").unwrap();
    let meta = Connection::open(root.join("state_5.sqlite")).unwrap();
    meta.execute_batch("CREATE TABLE threads(id,title,model,reasoning_effort,tokens_used,created_at,rollout_path); INSERT INTO threads VALUES('current','My title','gpt-6.1-terra','high',1010,1797746400,NULL);").unwrap();
    let payload = json!({"hook_event_name":"Stop","session_id":"current","transcript_path":path});
    assert!(from_payload(&payload, root, None).unwrap().is_none());
    backfill(root, &db, false).unwrap();
    let conn = Connection::open(db).unwrap();
    let (total, model, metadata) = conn
        .query_row(
            "SELECT total_tokens,model,metadata_json FROM sessions",
            [],
            |r| {
                Ok((
                    r.get::<_, i64>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                ))
            },
        )
        .unwrap();
    assert_eq!((total, model), (1010, "gpt-6.1-terra".to_owned()));
    assert_eq!(
        serde_json::from_str::<Value>(&metadata).unwrap()["capture_quality"],
        "state-summary"
    );
}

#[test]
fn hook_prices_session_but_keeps_codex_event_columns_unpriced() {
    let s = sample(&[(
        "token_usage_record",
        json!({"model":"gpt-6.1-terra","usage":{"input_tokens":23,"output_tokens":5}}),
    )]);
    assert!(s.cost.unwrap().usd > 0.0);
    assert!(s.events[0].cost.is_none());
    assert_eq!(s.activity_at, None);
}
#[test]
fn continuation_total_does_not_include_pre_file_history() {
    let s = sample(&[
        ("session_meta", json!({"id":"child","history_base":1})),
        (
            "token_usage_record",
            json!({"thread_id":"child","usage":{"input_tokens":10},"thread_token_usage":{"input_tokens":999}}),
        ),
    ]);
    assert_eq!(s.tokens.total(), 10);
}

/// Synthetic legacy and modern transcripts, including forked children, late
/// usage, ambiguous settings and per-response overrides from the capture suite.
#[test]
fn turn_records_preserve_model_tier_and_timing() {
    let scenarios: Vec<Value> = serde_json::from_str(include_str!("turns.json")).unwrap();
    assert_eq!(scenarios.len(), 38);
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("rollout.jsonl");
    for scenario in scenarios {
        let case = scenario["case"].as_str().unwrap();
        let mut input = Vec::new();
        for record in scenario["records"].as_array().unwrap() {
            serde_json::to_writer(&mut input, record).unwrap();
            input.push(b'\n');
        }
        fs::write(&path, input).unwrap();
        let session = capture(
            &path,
            "child",
            &Thread::default(),
            scenario["model"].as_str(),
            &Catalog::bundled(),
            None,
        )
        .unwrap()
        .unwrap();
        let expected = scenario["expected"].as_array().unwrap();
        assert_eq!(session.events.len(), expected.len(), "{case}");
        for (idx, (event, row)) in session.events.iter().zip(expected).enumerate() {
            assert_eq!(event.model, row["model"], "{case} event {idx} model");
            for key in [
                "service_tier",
                "_clear_service_tier",
                "ttft_seconds",
                "tps_duration_seconds",
                "tps_trustworthy",
            ] {
                assert_eq!(event.metadata[key], row[key], "{case} event {idx} {key}");
            }
        }
    }
}
