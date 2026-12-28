use super::*;

fn fixture(id: &str, source: &str, rev: i64, n: i64) -> Snapshot {
    let event = Call {
        id: "response".into(),
        model: "test".into(),
        tokens: Tokens {
            output: n,
            ..Default::default()
        },
        at: Some(
            chrono::DateTime::from_timestamp(1730000000 + rev, 0)
                .unwrap()
                .with_timezone(&chrono_tz::UTC),
        ),
        metadata: json!({"response":"SECRET"}),
        ..Default::default()
    };
    Snapshot {
        id: id.into(),
        workspace: Some("SECRET".into()),
        metadata: json!({"capture_source_hash":source,"capture_mtime_ns":rev,"capture_ctime_ns":rev,"capture_size":n,"prompt":"SECRET"}),
        events: vec![event],
        ..Default::default()
    }
}

fn db() -> (tempfile::TempDir, std::path::PathBuf) {
    let t = tempfile::tempdir().unwrap();
    let p = t.path().join("history.db");
    (t, p)
}

#[test]
fn stale_and_metadata() {
    let (_t, p) = db();
    let mut s = fixture("x", "a", 3, 7);
    s.events[0].metadata["service_tier"] = json!("priority");
    write(&p, "codex", &[s], None).unwrap();
    assert!(
        write(&p, "codex", &[fixture("x", "a", 2, 9)], None)
            .unwrap()
            .is_empty()
    );
    write(&p, "codex", &[fixture("x", "a", 4, 7)], None).unwrap();
    let c = Connection::open(&p).unwrap();
    let (n, meta, emeta, ws): (i64, String, String, Option<String>) = c
        .query_row(
            "SELECT s.total_tokens,s.metadata_json,e.metadata_json,s.workspace
         FROM sessions s JOIN token_events e USING(session_id) WHERE s.session_id='codex:x'",
            [],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
        )
        .unwrap();
    assert_eq!(n, 7);
    assert!(emeta.contains("priority"));
    assert!(!meta.contains("SECRET") && !emeta.contains("SECRET") && ws.is_none());
}

#[test]
fn claude_copy_keeps_owner() {
    let (_t, p) = db();
    let accepted = write(
        &p,
        "claude-code",
        &[fixture("x", "a", 1, 4), fixture("y", "b", 2, 20)],
        None,
    )
    .unwrap();
    assert_eq!(accepted.len(), 1);
    let c = Connection::open(&p).unwrap();
    assert_eq!(
        c.query_row(
            "select total_tokens from sessions where session_id='claude-code:x'",
            [],
            |r| r.get::<_, i64>(0)
        )
        .unwrap(),
        20
    );
    assert_eq!(status(&p).unwrap()["providers"]["claude-code"]["events"], 1);
}

#[test]
fn agy_pruning() {
    let (_t, p) = db();
    let mut s = fixture("x", "a", 1, 13);
    s.metadata["token_origin"] = json!("agy-conversation-db");
    write(&p, "antigravity", &[s.clone()], None).unwrap();
    s.events[0].tokens.output = 5;
    assert!(write(&p, "antigravity", &[s], None).unwrap().is_empty());
}

#[test]
fn rollback_invalid_batch_and_deadline() {
    let (_t, p) = db();
    let s = fixture("x", "a", 1, 13);
    assert!(write(&p, "codex", &[s.clone(), Snapshot::default()], None).is_err());
    assert!(write(&p, "codex", &[s], Some(Instant::now())).is_err());
    assert!(!p.exists() || status(&p).unwrap()["providers"]["codex"].is_null());
}

#[test]
fn mixed_backfill_preserves_newer_revision_but_adds_missing_sources() {
    let (_t, p) = db();
    write(&p, "codex", &[fixture("x", "a", 3, 15)], None).unwrap();
    let mut backfill = fixture("x", "a", 1, 7);
    backfill.metadata = json!({"capture_sources":{"a":{"mtime_ns":1,"ctime_ns":1,"size":7},"b":{"mtime_ns":2,"ctime_ns":2,"size":8}}});
    backfill.events[0].metadata["capture_source_hash"] = json!("a");
    let mut b = fixture("x", "b", 2, 8).events.pop().unwrap();
    b.id = "second".into();
    b.metadata["capture_source_hash"] = json!("b");
    backfill.events.push(b);
    write(&p, "codex", &[backfill], None).unwrap();
    assert_eq!(
        status(&p).unwrap()["providers"]["codex"]["total_tokens"],
        23
    );
}

#[test]
fn replacement_can_release_ownership_within_a_batch() {
    let (_t, p) = db();
    write(&p, "claude-code", &[fixture("x", "a", 1, 20)], None).unwrap();
    let mut changed = fixture("x", "a", 2, 5);
    changed.events[0].id = "other".into();
    let copy = fixture("y", "b", 3, 11);
    write(&p, "claude-code", &[changed, copy], None).unwrap();
    assert_eq!(
        status(&p).unwrap()["providers"]["claude-code"]["total_tokens"],
        16
    );
    assert_eq!(
        status(&p).unwrap()["providers"]["claude-code"]["sessions"],
        2
    );
}

#[test]
fn replacement_removes_stale_tail_and_preserves_other_fragment() {
    let (_t, p) = db();
    let a = fixture("x", "a", 1, 7);
    let mut b = fixture("x", "b", 1, 10);
    b.events[0].id = "other".into();
    write(&p, "codex", &[a, b.clone()], None).unwrap();
    b.events.clear();
    b.metadata["capture_mtime_ns"] = json!(2);
    write(&p, "codex", &[b], None).unwrap();
    assert_eq!(status(&p).unwrap()["providers"]["codex"]["total_tokens"], 7);
}

#[test]
fn backfill_marker_is_independent_of_writes() {
    let (_t, p) = db();
    write(&p, "codex", &[fixture("x", "a", 1, 7)], None).unwrap();
    assert_eq!(
        status(&p).unwrap()["providers"]["codex"]["capture_enabled"],
        false
    );
    mark_capture(&p, "codex").unwrap();
    let first = status(&p).unwrap();
    assert_eq!(first["providers"]["codex"]["capture_enabled"], true);
    mark_capture(&p, "codex").unwrap();
    assert_eq!(first, status(&p).unwrap());
}

#[test]
fn trigger_failure_rolls_back_entire_batch() {
    let (_t, p) = db();
    write(&p, "codex", &[fixture("x", "a", 1, 7)], None).unwrap();
    let before = status(&p).unwrap();
    let c = Connection::open(&p).unwrap();
    c.execute_batch("CREATE TRIGGER fail_write BEFORE INSERT ON token_events WHEN NEW.session_id='codex:y' BEGIN SELECT RAISE(ABORT,'rejected'); END;").unwrap();
    assert!(
        write(
            &p,
            "codex",
            &[fixture("x", "a", 2, 8), fixture("y", "b", 3, 6)],
            None
        )
        .is_err()
    );
    assert_eq!(before, status(&p).unwrap());
}

#[test]
fn request_size_survives_replay_but_explicit_clear_removes_tier() {
    let (_t, p) = db();
    let mut s = fixture("x", "a", 1, 5);
    s.events[0].metadata = json!({"service_tier":"priority","request_input_tokens":310000});
    write(&p, "codex", &[s], None).unwrap();
    let mut replay = fixture("x", "a", 2, 5);
    replay.events[0].metadata = json!({"_clear_service_tier":true});
    write(&p, "codex", &[replay], None).unwrap();
    let c = Connection::open(&p).unwrap();
    let result: String = c
        .query_row("SELECT metadata_json FROM token_events", [], |r| r.get(0))
        .unwrap();
    assert_eq!(
        serde_json::from_str::<Value>(&result).unwrap()["request_input_tokens"],
        310000
    );
    assert!(!result.contains("service_tier"));
}

#[test]
fn invalid_manifest_does_not_persist_nested_private_text() {
    let (_t, p) = db();
    let mut s = fixture("x", "a", 1, 5);
    s.metadata = json!({"capture_sources":{"bogus":{"prompt":"SECRET"}}});
    write(&p, "codex", &[s], None).unwrap();
    let c = Connection::open(&p).unwrap();
    let m: String = c
        .query_row("SELECT metadata_json FROM sessions", [], |r| r.get(0))
        .unwrap();
    assert!(!m.contains("SECRET"));
}

#[test]
fn event_reported_amount_is_aggregated_when_header_has_only_usage() {
    let (_t, p) = db();
    let mut s = fixture("x", "a", 1, 5);
    s.tokens = s.events[0].tokens;
    s.events[0].cost = Some(Cost {
        usd: 0.125,
        ..Default::default()
    });
    s.events[0].reported = Some(0.25);
    write(&p, "claude-code", &[s], None).unwrap();
    let c = Connection::open(&p).unwrap();
    let (amount, kind): (f64, String) = c
        .query_row("SELECT cost_usd,cost_source FROM sessions", [], |r| {
            Ok((r.get(0)?, r.get(1)?))
        })
        .unwrap();
    assert_eq!((amount, kind), (0.25, "reported".to_owned()));
}

#[test]
fn reject_newer_schema_without_writing() {
    let (_t, p) = db();
    let c = Connection::open(&p).unwrap();
    c.pragma_update(None, "user_version", 2).unwrap();
    assert!(write(&p, "codex", &[fixture("x", "a", 1, 7)], None).is_err());
    assert_eq!(
        c.query_row("select count(*) from sqlite_schema", [], |r| r
            .get::<_, i64>(0))
            .unwrap(),
        0
    );
}

#[test]
fn protects_real_legacy_agy_ids_and_folds_the_prefixed_version() {
    let (_t, p) = db();
    let mut s = fixture("x", "a", 1, 5);
    s.metadata = json!({"token_origin":"agy-conversation-db"});
    write(&p, "antigravity", &[s], None).unwrap();
    let c = Connection::open(&p).unwrap();
    c.execute_batch("UPDATE sessions SET session_id='antigravity:x'; UPDATE token_events SET session_id='antigravity:x';").unwrap();
    let fallback = fixture("x", "b", 2, 14);
    assert!(write(&p, "agy", &[fallback], None).unwrap().is_empty());
    let key:String=c.query_row("SELECT s.session_id FROM sessions s JOIN token_events e USING (session_id) WHERE s.total_tokens=5",[],|r|r.get(0)).unwrap();
    assert_eq!(key, "x");
}

#[test]
fn unpriced_retained_calls_prevent_pricing_the_whole_session_as_one_fragment() {
    let (_t, path) = db();
    let mut first = fixture("x", "a", 1, 15);
    first.cost = Some(Cost {
        usd: 0.1,
        ..Default::default()
    });
    write(&path, "codex", &[first], None).unwrap();
    let connection = Connection::open(&path).unwrap();
    let header = || {
        connection
            .query_row("SELECT cost_usd, cost_source FROM sessions", [], |r| {
                Ok((r.get::<_, f64>(0)?, r.get::<_, String>(1)?))
            })
            .unwrap()
    };
    assert_eq!(header(), (0.1, "estimated".into()));
    let mut revision = fixture("x", "a", 2, 10);
    revision.cost = Some(Cost {
        usd: 0.2,
        ..Default::default()
    });
    write(&path, "codex", &[revision], None).unwrap();
    assert_eq!(header(), (0.2, "estimated".into()));
    let mut second = fixture("x", "b", 3, 20);
    second.events[0].id = "new".into();
    second.cost = Some(Cost {
        usd: 0.3,
        ..Default::default()
    });
    write(&path, "codex", &[second], None).unwrap();
    assert_eq!(header(), (0.0, "unpriced".into()));
}
