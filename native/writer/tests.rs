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
fn retained_legacy_event_survives_an_unrelated_fragment_and_can_be_corrected() {
    let (_dir, path) = db();
    let mut first = fixture("history", "a", 1, 100);
    first.events[0].at = Some(
        chrono::DateTime::parse_from_rfc3339("2026-12-01T12:00:00Z")
            .unwrap()
            .with_timezone(&chrono_tz::UTC),
    );
    write(&path, "claude-code", &[first], None).unwrap();
    let connection = Connection::open(&path).unwrap();
    connection.execute("UPDATE token_events SET total_tokens=150, cost_usd=5.0, cost_cached_estimate_usd=0.0, cost_source='estimated', cost_currency='EUR', timestamp='2026-12-01T12:00:00+0000' WHERE event_id='response'", []).unwrap();
    connection.execute_batch(
        "UPDATE token_events SET metadata_json=json_set(metadata_json, '$.token_source', 'estimated',
            '$.estimated', json('true'), '$.message_text', 'not a usage field');"
    ).unwrap();
    let retained_id: i64 = connection
        .query_row("SELECT id FROM token_events", [], |r| r.get(0))
        .unwrap();
    let mut second = fixture("history", "b", 2, 10);
    second.events[0].id = "second".into();
    second.events[0].at = Some(
        chrono::DateTime::parse_from_rfc3339("2026-12-02T12:00:00Z")
            .unwrap()
            .with_timezone(&chrono_tz::UTC),
    );
    write(&path, "claude-code", &[second], None).unwrap();
    let row = || {
        connection.query_row("SELECT total_tokens,cost_usd,cost_currency,timestamp FROM token_events WHERE event_id='response'", [], |r| Ok((r.get::<_,i64>(0)?,r.get::<_,f64>(1)?,r.get::<_,String>(2)?,r.get::<_,String>(3)?))).unwrap()
    };
    assert_eq!(
        row(),
        (150, 5.0, "EUR".into(), "2026-12-01T12:00:00+0000".into())
    );
    let summary: (i64,f64,String) = connection.query_row("SELECT total_tokens,cost_usd,date FROM sessions WHERE session_id='claude-code:history'", [], |r| Ok((r.get(0)?,r.get(1)?,r.get(2)?))).unwrap();
    assert_eq!(summary, (160, 5.0, "2026-12-01".into()));
    let (id, raw): (i64, String) = connection
        .query_row(
            "SELECT id,metadata_json FROM token_events WHERE event_id='response'",
            [],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .unwrap();
    let meta: Value = serde_json::from_str(&raw).unwrap();
    assert_eq!(meta["token_source"], "estimated");
    assert_eq!(meta["estimated"], true);
    assert!(meta.get("message_text").is_none());
    assert_eq!(id, retained_id);
    let mut corrected = fixture("history", "a", 3, 120);
    corrected.events[0].at = Some(
        chrono::DateTime::parse_from_rfc3339("2026-12-03T12:00:00Z")
            .unwrap()
            .with_timezone(&chrono_tz::UTC),
    );
    write(&path, "claude-code", &[corrected], None).unwrap();
    let updated = row();
    assert_eq!((updated.0, updated.1, updated.2), (120, 0.0, "USD".into()));
    assert!(updated.3.starts_with("2026-12-03"));
}

#[test]
fn retained_row_with_underreported_total_keeps_row_and_nonnegative_session_usage() {
    let (_dir, path) = db();
    write(
        &path,
        "claude-code",
        &[fixture("history", "a", 1, 100)],
        None,
    )
    .unwrap();
    let connection = Connection::open(&path).unwrap();
    connection
        .execute(
            "UPDATE token_events SET total_tokens=50 WHERE event_id='response'",
            [],
        )
        .unwrap();
    let mut second = fixture("history", "b", 2, 10);
    second.events[0].id = "second".into();
    write(&path, "claude-code", &[second], None).unwrap();
    let row: i64 = connection
        .query_row(
            "SELECT total_tokens FROM token_events WHERE event_id='response'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    let total: i64 = connection
        .query_row(
            "SELECT total_tokens FROM sessions WHERE session_id='claude-code:history'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!((row, total), (50, 110));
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

#[test]
fn legacy_status_reads_providerless_history_without_writing() {
    let (_t, path) = db();
    let db = Connection::open(&path).unwrap();
    db.execute_batch(
        "CREATE TABLE sessions (session_id TEXT PRIMARY KEY,total_tokens INTEGER,updated_at TEXT);
        CREATE TABLE token_events(session_id TEXT,total_tokens INTEGER);
        INSERT INTO sessions VALUES('old',13,'2026-01-01T00:00:00Z');
        INSERT INTO token_events VALUES ('old',8),('old',5);",
    )
    .unwrap();
    let before: Vec<(String, String)> = db
        .prepare("SELECT name,sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY name")
        .unwrap()
        .query_map([], |r| Ok((r.get(0)?, r.get(1)?)))
        .unwrap()
        .collect::<Result<_, _>>()
        .unwrap();
    let result = status(&path).unwrap();
    assert_eq!(result["schema_version"], 0);
    assert!(result.get("read_error").is_none());
    assert_eq!(
        result["providers"]["antigravity"],
        json!({"sessions":1,"events":2,"total_tokens":13,"last_write_at":"2026-01-01T00:00:00Z","capture_enabled":false,"backfill_completed_at":null})
    );
    assert_eq!(
        db.pragma_query_value(None, "user_version", |r| r.get::<_, i64>(0))
            .unwrap(),
        0
    );
    let after: Vec<(String, String)> = db
        .prepare("SELECT name,sql FROM sqlite_schema WHERE sql IS NOT NULL ORDER BY name")
        .unwrap()
        .query_map([], |r| Ok((r.get(0)?, r.get(1)?)))
        .unwrap()
        .collect::<Result<_, _>>()
        .unwrap();
    assert_eq!(before, after);
    assert!(write(&path, "antigravity", &[fixture("x", "a", 1, 7)], None).is_err());
}

#[test]
fn v1_writes_repair_summary_views_without_rewriting_history() {
    let (_t, path) = db();
    ensure_schema(&path).unwrap();
    let c = Connection::open(&path).unwrap();
    let legacy = legacy_view("provider_model_summary");
    c.execute_batch(&format!("DROP VIEW provider_model_summary; {legacy};"))
        .unwrap();
    c.execute_batch("CREATE VIEW unrelated_summary AS SELECT count(*) AS n FROM sessions;
      INSERT INTO sessions(session_id,timestamp,date,model,provider,updated_at,input_tokens,cached_input_tokens,cache_write_tokens,cache_write_mode) VALUES('claude-code:existing','2026-01-01','2026-01-01','m','claude-code','2026-01-01',100,90,10,'additive');").unwrap();
    let original: (i64,i64,i64) = c.query_row("SELECT input_tokens,cached_input_tokens,cache_write_tokens FROM sessions WHERE session_id='claude-code:existing'",[],|r|Ok((r.get(0)?,r.get(1)?,r.get(2)?))).unwrap();
    write(&path, "codex", &[fixture("new", "source", 1, 7)], None).unwrap();
    assert_eq!(
        c.query_row(
            "SELECT cache_hit_rate FROM provider_model_summary WHERE provider='claude-code'",
            [],
            |r| r.get::<_, f64>(0)
        )
        .unwrap(),
        81.82
    );
    assert_eq!(original,c.query_row("SELECT input_tokens,cached_input_tokens,cache_write_tokens FROM sessions WHERE session_id='claude-code:existing'",[],|r|Ok((r.get(0)?,r.get(1)?,r.get(2)?))).unwrap());
    assert_eq!(
        c.query_row("SELECT n FROM unrelated_summary", [], |r| r
            .get::<_, i64>(0))
            .unwrap(),
        2
    );
    assert_eq!(
        c.pragma_query_value(None, "user_version", |r| r.get::<_, i64>(0))
            .unwrap(),
        1
    );
    let version: i64 = c
        .pragma_query_value(None, "schema_version", |r| r.get(0))
        .unwrap();
    write(&path, "codex", &[fixture("next", "source", 2, 7)], None).unwrap();
    assert_eq!(
        version,
        c.pragma_query_value(None, "schema_version", |r| r.get::<_, i64>(0))
            .unwrap()
    );
}

#[test]
fn stale_view_repairs_roll_back_with_failed_batch() {
    let (_t, path) = db();
    ensure_schema(&path).unwrap();
    let db = Connection::open(&path).unwrap();
    let legacy = legacy_view("daily_summary");
    db.execute_batch(&format!("DROP VIEW daily_summary; {legacy};
      CREATE TRIGGER reject_event BEFORE INSERT ON token_events BEGIN SELECT RAISE(ABORT,'rejected'); END;")).unwrap();
    let before: String = db
        .query_row(
            "SELECT sql FROM sqlite_schema WHERE name='daily_summary'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert!(write(&path, "codex", &[fixture("x", "a", 1, 7)], None).is_err());
    let after: String = db
        .query_row(
            "SELECT sql FROM sqlite_schema WHERE name='daily_summary'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(before, after);
    assert_eq!(
        db.query_row("SELECT COUNT(*) FROM sessions", [], |r| r.get::<_, i64>(0))
            .unwrap(),
        0
    );
}

#[test]
fn status_handles_missing_tables_and_providerless_events() {
    let (_t, path) = db();
    let db = Connection::open(&path).unwrap();
    db.execute_batch(
        "PRAGMA user_version=4; CREATE TABLE sessions(session_id TEXT,provider TEXT);
      CREATE TABLE token_events(session_id TEXT);
      INSERT INTO sessions VALUES('a','codex'),('b','claude-code');
      INSERT INTO token_events VALUES('a'),('a'),('b'),('missing');",
    )
    .unwrap();
    let result = status(&path).unwrap();
    assert_eq!(result["schema_version"], 4);
    assert_eq!(result["providers"]["codex"]["sessions"], 1);
    assert_eq!(result["providers"]["codex"]["events"], 2);
    assert_eq!(result["providers"]["claude-code"]["events"], 1);
    assert_eq!(result["providers"]["None"]["events"], 1);
    assert_eq!(result["providers"]["codex"]["total_tokens"], 0);
    assert!(result.get("read_error").is_none());
    db.execute_batch("DROP TABLE sessions; DROP TABLE token_events; CREATE TABLE usage_capture_state(provider TEXT,enabled INTEGER); INSERT INTO usage_capture_state VALUES('codex',1)").unwrap();
    let result = status(&path).unwrap();
    assert_eq!(result["schema_version"], 4);
    assert_eq!(result["providers"]["codex"]["capture_enabled"], true);
    assert_eq!(
        result["providers"]["codex"]["backfill_completed_at"],
        Value::Null
    );
}

#[test]
fn empty_providerless_events_do_not_add_a_provider() {
    let (_t, path) = db();
    let db = Connection::open(&path).unwrap();
    db.execute_batch("CREATE TABLE token_events(session_id TEXT)")
        .unwrap();
    let result = status(&path).unwrap();
    assert!(result["providers"].as_object().unwrap().is_empty());
}

#[test]
fn repair_never_drops_conflicting_tables() {
    let (_t, path) = db();
    ensure_schema(&path).unwrap();
    let db = Connection::open(&path).unwrap();
    db.execute_batch("DROP VIEW daily_summary; CREATE TABLE daily_summary(value TEXT); INSERT INTO daily_summary VALUES ('keep')").unwrap();
    ensure_schema(&path).unwrap();
    write(&path, "codex", &[fixture("x", "a", 1, 1)], None).unwrap();
    assert_eq!(
        db.query_row("SELECT value FROM daily_summary", [], |r| r
            .get::<_, String>(0))
            .unwrap(),
        "keep"
    );
    assert_eq!(
        db.query_row("SELECT COUNT(*) FROM sessions", [], |r| r.get::<_, i64>(0))
            .unwrap(),
        1
    );
    assert_eq!(
        db.pragma_query_value(None, "user_version", |r| r.get::<_, i64>(0))
            .unwrap(),
        1
    );
}

#[test]
fn status_retains_version_when_optional_content_is_unreadable() {
    let (_t, path) = db();
    let db = Connection::open(&path).unwrap();
    db.execute_batch("PRAGMA user_version=1; CREATE TABLE usage_capture_state(provider TEXT,enabled TEXT); INSERT INTO usage_capture_state VALUES ('codex','invalid');").unwrap();
    let result = status(&path).unwrap();
    assert_eq!(result["schema_version"], 1);
    assert_eq!(result["read_error"], true);
    assert!(result["providers"].as_object().unwrap().is_empty());
}

fn legacy_view(name: &str) -> String {
    let create = format!("CREATE VIEW {name} AS");
    include_str!("schema.sql")
        .split(';')
        .map(str::trim)
        .find(|s| s.starts_with(&create))
        .unwrap()
        .replace("SUM((input_tokens + CASE WHEN cache_write_mode = 'additive' THEN cache_write_tokens ELSE 0 END))", "SUM(input_tokens)")
}

#[test]
fn summary_view_preserves_custom_sql() {
    let (_t, path) = db();
    ensure_schema(&path).unwrap();
    let db = Connection::open(&path).unwrap();
    db.execute_batch("DROP VIEW daily_summary; CREATE VIEW daily_summary AS SELECT 42 AS value;")
        .unwrap();
    let before: String = db
        .query_row(
            "SELECT sql FROM sqlite_schema WHERE name='daily_summary'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    write(&path, "codex", &[fixture("x", "a", 1, 1)], None).unwrap();
    let after: String = db
        .query_row(
            "SELECT sql FROM sqlite_schema WHERE name='daily_summary'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(before, after);
    assert_eq!(
        db.query_row("SELECT value FROM daily_summary", [], |r| r
            .get::<_, i64>(0))
            .unwrap(),
        42
    );
}

#[test]
fn concurrent_writes_repair_legacy_view_once_and_keep_both_sessions() {
    let (_t, path) = db();
    ensure_schema(&path).unwrap();
    let db = Connection::open(&path).unwrap();
    db.execute_batch(&format!(
        "DROP VIEW daily_summary; {};",
        legacy_view("daily_summary")
    ))
    .unwrap();
    let barrier = std::sync::Arc::new(std::sync::Barrier::new(3));
    let mut writers = Vec::new();
    for name in ["first", "second"] {
        let path = path.clone();
        let barrier = barrier.clone();
        writers.push(std::thread::spawn(move || {
            barrier.wait();
            write(&path, "codex", &[fixture(name, "source", 1, 7)], None)
        }));
    }
    barrier.wait();
    for writer in writers {
        writer.join().unwrap().unwrap();
    }
    assert_eq!(
        db.query_row("SELECT COUNT(*) FROM sessions", [], |r| r.get::<_, i64>(0))
            .unwrap(),
        2
    );
    let sql: String = db
        .query_row(
            "SELECT sql FROM sqlite_schema WHERE name='daily_summary'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert!(sql.contains("CASE WHEN cache_write_mode = 'additive'"));
    assert_eq!(
        db.pragma_query_value(None, "user_version", |r| r.get::<_, i64>(0))
            .unwrap(),
        1
    );
}

#[test]
fn ensure_schema_restores_missing_view_without_repeated_schema_writes() {
    let (_t, path) = db();
    ensure_schema(&path).unwrap();
    let db = Connection::open(&path).unwrap();
    db.execute_batch("DROP VIEW daily_summary").unwrap();
    ensure_schema(&path).unwrap();
    assert_eq!(
        db.query_row("SELECT COUNT(*) FROM daily_summary", [], |r| r
            .get::<_, i64>(0))
            .unwrap(),
        0
    );
    let version: i64 = db
        .pragma_query_value(None, "schema_version", |r| r.get(0))
        .unwrap();
    ensure_schema(&path).unwrap();
    assert_eq!(
        version,
        db.pragma_query_value(None, "schema_version", |r| r.get::<_, i64>(0))
            .unwrap()
    );
}

#[test]
fn capture_preserves_a_case_insensitive_table_collision() {
    let (_t, path) = db();
    ensure_schema(&path).unwrap();
    let db = Connection::open(&path).unwrap();
    db.execute_batch(
        "DROP VIEW daily_summary;
        CREATE TABLE Daily_Summary (marker TEXT);
        INSERT INTO Daily_Summary VALUES ('custom');",
    )
    .unwrap();
    write(&path, "codex", &[fixture("x", "a", 1, 1)], None).unwrap();
    assert_eq!(
        db.query_row("SELECT marker FROM Daily_Summary", [], |r| r
            .get::<_, String>(0))
            .unwrap(),
        "custom"
    );
    assert_eq!(
        db.query_row("SELECT count(*) FROM sessions", [], |r| r.get::<_, i64>(0))
            .unwrap(),
        1
    );
}
