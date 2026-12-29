use super::*;
use tempfile::tempdir;

fn fixture(path: &Path) -> Connection {
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    let db = Connection::open(path).unwrap();
    db.execute_batch(
        "CREATE TABLE steps(idx INTEGER, step_type INTEGER, metadata BLOB);
        INSERT INTO steps VALUES(5,15,X'0a02083c');
        CREATE TABLE gen_metadata(idx INTEGER, data BLOB);",
    )
    .unwrap();
    db
}

fn entry(db: &Connection, i: i64) {
    // Uncached 20, cached 6, output 40, reasoning clamped to 40. Durations 1s + 2s.
    db.execute("INSERT INTO gen_metadata VALUES (?1, X'0a19220810142806182848325a020801620208029a01046d6f646c120105')",[i]).unwrap();
}
#[test]
fn recorded_call_pairing_and_timing() {
    let d = tempdir().unwrap();
    let path = d.path().join("nested/?#test.db");
    let c = fixture(&path);
    entry(&c, 1);
    entry(&c, 2);
    drop(c);
    let calls = conversation::read(&path).unwrap();
    assert_eq!(calls.len(), 2);
    assert_eq!(calls[0].id, "5");
    assert_eq!(calls[1].id, "10000002");
    assert_eq!(calls[1].at.unwrap().timestamp(), 60);
    assert_eq!(calls[0].model, "modl");
    assert_eq!(calls[0].tokens.total(), 66);
    assert_eq!(calls[0].tokens.reasoning, 40);
    assert_eq!(calls[0].metadata["ttft_seconds"], 1.0);
    assert_eq!(calls[0].metadata["tps_duration_seconds"], 3.0);
}
#[test]
fn never_create_missing_shm() {
    let d = tempdir().unwrap();
    let path = d.path().join("a.db");
    drop(fixture(&path));
    fs::write(path.with_extension("db-wal"), [1]).unwrap();
    assert!(conversation::read(&path).is_none());
    assert!(!path.with_extension("db-shm").exists());
}
#[test]
fn reject_drift_above_five_percent() {
    let d = tempdir().unwrap();
    let path = d.path().join("a.db");
    let db = fixture(&path);
    db.execute("INSERT INTO gen_metadata VALUES (0,x'80')", [])
        .unwrap();
    for i in 1..19 {
        entry(&db, i);
    }
    assert!(conversation::read(&path).is_none());
    entry(&db, 19);
    assert_eq!(conversation::read(&path).unwrap().len(), 19);
}
#[test]
fn prefer_recorded_snapshot_and_reject_partial_transcript_counts() {
    let d = tempdir().unwrap();
    let path = d.path().join("brain/a/transcript.jsonl");
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    let text = r#"{"type":"USER_INPUT","content":"never persist this"}
{"type":"PLANNER_RESPONSE","content":"private","input_tokens":10,"cache_read_tokens":2,"output_tokens":3}"#;
    fs::write(&path, text).unwrap();
    let cat = Catalog::bundled();
    let snap = capture(d.path(), "a", None, &cat).unwrap();
    assert_eq!(snap.tokens.total(), 15);
    assert_eq!(snap.metadata["token_origin"], "agy-transcript-json");
    assert!(!format!("{snap:?}").contains("private"));
    fs::write(
        &path,
        format!("{text}\n{{\"type\":\"PLANNER_RESPONSE\",\"content\":\"other\"}}"),
    )
    .unwrap();
    let estimate = capture(d.path(), "a", None, &cat).unwrap();
    assert_eq!(estimate.metadata["estimated"], true);
    assert_eq!(estimate.calls, 2);
    assert_eq!(estimate.tokens.cached, 2);
    let db = fixture(&d.path().join("conversations/a.db"));
    entry(&db, 1);
    drop(db);
    let real = capture(d.path(), "a", None, &cat).unwrap();
    assert_eq!(real.metadata["token_origin"], "agy-conversation-db");
    assert_eq!(real.tokens.total(), 66);
    assert_eq!(real.events[0].id, "a:call:5");
}
#[test]
fn t3_wal_replay_and_restart() {
    let d = tempdir().unwrap();
    let path = d
        .path()
        .join("providers/antigravity/profile/antigravity-acp/conversations/example.db");
    let store = d.path().join("out.db");
    let cat = Catalog::bundled();
    let c = fixture(&path);
    c.execute_batch("PRAGMA journal_mode=WAL; PRAGMA wal_autocheckpoint=0;")
        .unwrap();
    entry(&c, 1);
    let mut sync = t3::Capture::default();
    assert_eq!(
        sync.import(d.path(), &store, false, || cat.clone())
            .unwrap(),
        1
    );
    assert_eq!(
        sync.import(d.path(), &store, false, || cat.clone())
            .unwrap(),
        0
    );
    assert_eq!(
        t3::Capture::default()
            .import(d.path(), &store, false, || cat.clone())
            .unwrap(),
        0
    );
    entry(&c, 2);
    assert_eq!(
        sync.import(d.path(), &store, false, || cat.clone())
            .unwrap(),
        1
    );
    let read = Connection::open(&store).unwrap();
    assert_eq!(
        read.query_row("SELECT total_tokens FROM sessions", [], |row| row
            .get::<_, i64>(0))
            .unwrap(),
        132
    );
}

#[test]
fn rejected_tier_cannot_replace_recorded_calls_or_capture_content() {
    let dir = tempdir().unwrap();
    let base = dir.path();
    let store = base.join("usage.db");
    let cat = Catalog::bundled();
    let path = base.join("brain/id/transcript.jsonl");
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    fs::write(&path,r#"{"type":"PLANNER_RESPONSE","thinking":"do not store","input_tokens":10,"cache_read_tokens":2,"output_tokens":3}"#).unwrap();
    let capture = || {
        hook(
            json!({"tool_input":{"conversationId":"id"}}),
            vec![base.to_owned()],
            &store,
            &cat,
        )
        .unwrap()
    };
    assert_eq!(capture(), Some(15));
    fs::write(
        &path,
        r#"{"type":"PLANNER_RESPONSE","content":"do not store"}"#,
    )
    .unwrap();
    assert_eq!(capture(), None);
    let db = Connection::open(&store).unwrap();
    let tokens = db
        .query_row(
            "SELECT total_tokens FROM sessions WHERE session_id='id'",
            [],
            |r| r.get::<_, i64>(0),
        )
        .unwrap();
    assert_eq!(tokens, 15);
    drop(db);
    assert!(!String::from_utf8_lossy(&fs::read(store).unwrap()).contains("do not store"));
}

#[test]
fn malformed_timing_drops_only_timing() {
    let d = tempdir().unwrap();
    let path = d.path().join("a.db");
    let c = fixture(&path);
    c.execute("INSERT INTO gen_metadata VALUES (1,X'0a19220810142806182848325a028080620208029a01046d6f646c120105')",[]).unwrap();
    drop(c);
    let calls = conversation::read(&path).unwrap();
    assert_eq!(calls[0].tokens.total(), 66);
    assert_eq!(calls[0].metadata, json!({}));
}

#[test]
fn t3_no_changes_does_not_load_catalog() {
    let d = tempdir().unwrap();
    let db = d.path().join("usage.db");
    let mut c = t3::Capture::default();
    assert_eq!(
        c.import(d.path(), &db, false, || panic!(
            "pricing fetched while idle"
        ))
        .unwrap(),
        0
    );
    assert!(!db.exists());
    let path = d
        .path()
        .join("providers/antigravity/p/antigravity-acp/conversations/s.db");
    entry(&fixture(&path), 1);
    assert_eq!(c.import(d.path(), &db, false, Catalog::bundled).unwrap(), 1);
    assert_eq!(
        c.import(d.path(), &db, false, || panic!(
            "unchanged calls were repriced"
        ))
        .unwrap(),
        0
    );
}

#[test]
fn t3_title_change_and_replaced_store_invalidate_capture() {
    let d = tempdir().unwrap();
    let db = d.path().join("usage.db");
    let root = d.path().join("providers/antigravity/p/antigravity-acp");
    let path = root.join("conversations/s.db");
    entry(&fixture(&path), 1);
    let titles = Connection::open(root.join("conversation_summaries.db")).unwrap();
    titles.execute_batch("CREATE TABLE conversation_summaries(conversation_id TEXT,title TEXT,preview TEXT); INSERT INTO conversation_summaries VALUES('s','first',NULL)").unwrap();
    let mut c = t3::Capture::default();
    let mut sync = || c.import(d.path(), &db, false, Catalog::bundled).unwrap();
    assert_eq!(sync(), 1);
    titles
        .execute_batch("UPDATE conversation_summaries SET title='renamed'")
        .unwrap();
    assert_eq!(sync(), 1);
    assert_eq!(
        Connection::open(&db)
            .unwrap()
            .query_row("SELECT title FROM sessions", [], |r| r.get::<_, String>(0))
            .unwrap(),
        "renamed"
    );
    fs::rename(&db, d.path().join("prior.db")).unwrap();
    assert_eq!(sync(), 1);
    assert!(db.is_file());
}
