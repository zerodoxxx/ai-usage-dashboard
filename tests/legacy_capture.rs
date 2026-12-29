use ai_usage_dashboard::{
    types::Tokens,
    writer::{self, Call, Snapshot},
};
use rusqlite::Connection;

const LEGACY_SCHEMA: &str = r#"
CREATE TABLE sessions (
    session_id TEXT PRIMARY KEY, timestamp TEXT NOT NULL, date TEXT NOT NULL,
    model TEXT NOT NULL, workspace TEXT, title TEXT,
    input_tokens INTEGER NOT NULL DEFAULT 0, cached_input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0, cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_output_tokens INTEGER NOT NULL DEFAULT 0, total_tokens INTEGER NOT NULL DEFAULT 0,
    call_count INTEGER NOT NULL DEFAULT 0, step_count INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0.0, last_step_index INTEGER NOT NULL DEFAULT -1,
    updated_at TEXT NOT NULL
);
CREATE TABLE token_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, step_index INTEGER NOT NULL,
    timestamp TEXT NOT NULL, model TEXT NOT NULL, input_tokens INTEGER NOT NULL DEFAULT 0,
    cached_input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0, reasoning_output_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0, cost_usd REAL NOT NULL DEFAULT 0.0,
    UNIQUE(session_id, step_index)
);
CREATE VIEW daily_summary AS SELECT 'custom' AS marker;
INSERT INTO sessions VALUES ('agy-old','2026-09-20T10:00:00+00:00','2026-09-20',
    'Gemini Flash','workspace-a','old session',100,40,20,15,2,120,1,5,0.0123,0,
    '2026-09-20T10:02:00+00:00');
INSERT INTO token_events VALUES (1,'agy-old',0,'2026-09-20T10:00:00+00:00',
    'Gemini Flash',100,40,20,15,2,120,0.0123);
"#;

fn snapshot() -> Snapshot {
    let tokens = Tokens {
        uncached: 100,
        output: 20,
        ..Default::default()
    };
    Snapshot {
        id: "new".into(),
        title: "new".into(),
        model: "model".into(),
        tokens,
        calls: 1,
        events: vec![Call {
            id: "new-event".into(),
            model: "model".into(),
            tokens,
            ..Default::default()
        }],
        ..Default::default()
    }
}

#[test]
fn legacy_capture_upgrades_transactionally_and_preserves_existing_records() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("legacy.db");
    let connection = Connection::open(&db).unwrap();
    connection.execute_batch(LEGACY_SCHEMA).unwrap();
    drop(connection);

    // Status is read-only even on a legacy file.
    assert_eq!(writer::status(&db).unwrap()["schema_version"], 0);
    let connection = Connection::open(&db).unwrap();
    assert_eq!(
        connection
            .pragma_query_value(None, "user_version", |r| r.get::<_, i64>(0))
            .unwrap(),
        0
    );
    drop(connection);

    let written = writer::write(&db, "codex", &[snapshot()], None).unwrap();
    assert_eq!(written.len(), 1);
    let connection = Connection::open(&db).unwrap();
    assert_eq!(
        connection
            .pragma_query_value(None, "user_version", |r| r.get::<_, i64>(0))
            .unwrap(),
        1
    );
    let old: (String, String, i64, i64, f64, String, i64, String) = connection.query_row(
        "SELECT timestamp,workspace,total_tokens,call_count,cost_usd,provider,usage_semantics_version,cache_write_mode FROM sessions WHERE session_id='agy-old'",
        [], |r| Ok((r.get(0)?,r.get(1)?,r.get(2)?,r.get(3)?,r.get(4)?,r.get(5)?,r.get(6)?,r.get(7)?))
    ).unwrap();
    assert_eq!(
        old,
        (
            "2026-09-20T10:00:00+00:00".into(),
            "workspace-a".into(),
            120,
            1,
            0.0123,
            "antigravity".into(),
            1,
            "embedded_in_input".into()
        )
    );
    let event: (i64, i64, f64, String) = connection
        .query_row(
            "SELECT id,total_tokens,cost_usd,provider FROM token_events WHERE session_id='agy-old'",
            [],
            |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)),
        )
        .unwrap();
    assert_eq!(event, (1, 120, 0.0123, "antigravity".into()));
    assert_eq!(
        connection
            .query_row(
                "SELECT total_tokens FROM sessions WHERE session_id='codex:new'",
                [],
                |r| r.get::<_, i64>(0)
            )
            .unwrap(),
        120
    );
    assert_eq!(
        connection
            .query_row("SELECT marker FROM daily_summary", [], |r| r
                .get::<_, String>(0))
            .unwrap(),
        "custom"
    );
    assert_eq!(
        connection
            .query_row("SELECT COUNT(*) FROM provider_daily_summary", [], |r| r
                .get::<_, i64>(0))
            .unwrap(),
        2
    );
}

#[test]
fn unknown_and_newer_databases_are_not_upgraded() {
    let dir = tempfile::tempdir().unwrap();
    for (name, version) in [("unknown.db", 0), ("newer.db", 2)] {
        let db = dir.path().join(name);
        let connection = Connection::open(&db).unwrap();
        connection.execute_batch(&format!("CREATE TABLE sessions (session_id TEXT PRIMARY KEY, secret TEXT); INSERT INTO sessions VALUES ('id', 'keep'); PRAGMA user_version={version};")).unwrap();
        drop(connection);
        assert!(writer::write(&db, "codex", &[snapshot()], None).is_err());
        let connection = Connection::open(&db).unwrap();
        assert_eq!(
            connection
                .pragma_query_value(None, "user_version", |r| r.get::<_, i64>(0))
                .unwrap(),
            version
        );
        assert_eq!(
            connection
                .query_row("SELECT secret FROM sessions", [], |r| r.get::<_, String>(0))
                .unwrap(),
            "keep"
        );
        assert_eq!(
            connection
                .query_row(
                    "SELECT COUNT(*) FROM sqlite_schema WHERE name='token_events'",
                    [],
                    |r| r.get::<_, i64>(0)
                )
                .unwrap(),
            0
        );
    }
}

#[test]
fn partly_upgraded_legacy_store_keeps_existing_fields() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("partial.db");
    let connection = Connection::open(&db).unwrap();
    connection.execute_batch(LEGACY_SCHEMA).unwrap();
    connection.execute_batch("ALTER TABLE sessions ADD COLUMN provider TEXT NOT NULL DEFAULT 'antigravity'; UPDATE sessions SET provider='custom-provider';").unwrap();
    drop(connection);
    writer::write(&db, "codex", &[snapshot()], None).unwrap();
    let connection = Connection::open(&db).unwrap();
    assert_eq!(
        connection
            .query_row(
                "SELECT provider FROM sessions WHERE session_id='agy-old'",
                [],
                |r| r.get::<_, String>(0)
            )
            .unwrap(),
        "custom-provider"
    );
}

#[test]
fn failed_upgrade_rolls_back_added_columns_and_version() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("failed.db");
    let connection = Connection::open(&db).unwrap();
    connection.execute_batch(LEGACY_SCHEMA).unwrap();
    // An unrelated custom view occupies the index name needed by the upgrade.
    connection
        .execute_batch("CREATE VIEW idx_sessions_provider_date AS SELECT 1")
        .unwrap();
    drop(connection);
    assert!(writer::write(&db, "codex", &[snapshot()], None).is_err());
    let connection = Connection::open(&db).unwrap();
    assert_eq!(
        connection
            .pragma_query_value(None, "user_version", |r| r.get::<_, i64>(0))
            .unwrap(),
        0
    );
    assert_eq!(
        connection
            .query_row(
                "SELECT COUNT(*) FROM pragma_table_info('sessions') WHERE name='provider'",
                [],
                |r| r.get::<_, i64>(0)
            )
            .unwrap(),
        0
    );
    assert_eq!(
        connection
            .query_row(
                "SELECT total_tokens FROM sessions WHERE session_id='agy-old'",
                [],
                |r| r.get::<_, i64>(0)
            )
            .unwrap(),
        120
    );
    assert_eq!(
        connection
            .query_row(
                "SELECT COUNT(*) FROM sqlite_schema WHERE name='idx_sessions_provider_date'",
                [],
                |r| r.get::<_, i64>(0)
            )
            .unwrap(),
        1
    );
}

#[test]
fn malformed_existing_capture_state_is_not_marked_migrated() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("malformed-state.db");
    let connection = Connection::open(&db).unwrap();
    connection.execute_batch(LEGACY_SCHEMA).unwrap();
    connection.execute_batch("CREATE TABLE usage_capture_state (provider TEXT PRIMARY KEY, other TEXT); INSERT INTO usage_capture_state VALUES ('custom','keep')").unwrap();
    drop(connection);
    assert!(writer::write(&db, "codex", &[snapshot()], None).is_err());
    let connection = Connection::open(&db).unwrap();
    assert_eq!(
        connection
            .pragma_query_value(None, "user_version", |r| r.get::<_, i64>(0))
            .unwrap(),
        0
    );
    assert_eq!(
        connection
            .query_row("SELECT other FROM usage_capture_state", [], |r| r
                .get::<_, String>(0))
            .unwrap(),
        "keep"
    );
}

#[test]
fn concurrent_first_captures_upgrade_only_once() {
    use std::sync::{Arc, Barrier};
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("parallel.db");
    let connection = Connection::open(&db).unwrap();
    connection.execute_batch(LEGACY_SCHEMA).unwrap();
    drop(connection);
    let barrier = Arc::new(Barrier::new(4));
    let handles: Vec<_> = (0..4)
        .map(|index| {
            let db = db.clone();
            let barrier = barrier.clone();
            std::thread::spawn(move || {
                let mut item = snapshot();
                item.id = format!("parallel-{index}");
                barrier.wait();
                writer::write(&db, "codex", &[item], None)
            })
        })
        .collect();
    for handle in handles {
        assert_eq!(handle.join().unwrap().unwrap().len(), 1);
    }
    let connection = Connection::open(&db).unwrap();
    assert_eq!(
        connection
            .pragma_query_value(None, "user_version", |r| r.get::<_, i64>(0))
            .unwrap(),
        1
    );
    assert_eq!(
        connection
            .query_row(
                "SELECT COUNT(*) FROM sessions WHERE provider='codex'",
                [],
                |r| r.get::<_, i64>(0)
            )
            .unwrap(),
        4
    );
    assert_eq!(
        connection
            .query_row(
                "SELECT total_tokens FROM sessions WHERE session_id='agy-old'",
                [],
                |r| r.get::<_, i64>(0)
            )
            .unwrap(),
        120
    );
}

#[test]
fn upgrading_keeps_aggregate_only_legacy_usage_on_its_original_day() {
    use ai_usage_dashboard::{period, pricing::Catalog, store};
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("legacy.db");
    let connection = Connection::open(&db).unwrap();
    connection.execute_batch(LEGACY_SCHEMA).unwrap();
    connection.execute_batch(
        "INSERT INTO sessions(session_id,timestamp,date,updated_at,model,input_tokens,total_tokens,call_count)
         VALUES ('summary','2026-09-19T23:12:00+00:00','2026-09-19','2026-09-20T01:00:00Z','Gemini Flash',40,40,1)",
    ).unwrap();
    drop(connection);
    let window = period::window(
        "custom",
        Some("2026-09-19"),
        Some("2026-09-19"),
        chrono::Utc::now().with_timezone(&chrono_tz::UTC),
    )
    .unwrap();
    let catalog = Catalog::bundled();
    let read = || store::load_rows(&db, "antigravity", &window, &catalog).unwrap();
    let before = read();
    assert_eq!(before[0]["total_tokens"], 40);
    writer::write(&db, "codex", &[snapshot()], None).unwrap();
    let after = read();
    assert_eq!(after.len(), 1);
    assert_eq!(after[0]["total_tokens"], 40);
    assert_eq!(before[0]["activity_at"], after[0]["activity_at"]);
}

#[test]
fn setup_upgrades_legacy_only_after_private_verified_backup() {
    #[cfg(unix)]
    use std::os::unix::fs::PermissionsExt;
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("legacy.db");
    let c = Connection::open(&db).unwrap();
    c.execute_batch(LEGACY_SCHEMA).unwrap();
    c.execute_batch("PRAGMA journal_mode=WAL; UPDATE sessions SET total_tokens=321")
        .unwrap();
    writer::prepare_setup_database(&db, None).unwrap();
    let backups: Vec<_> = std::fs::read_dir(dir.path())
        .unwrap()
        .map(|e| e.unwrap().path())
        .filter(|p| p.file_name().unwrap().to_string_lossy().contains("backup"))
        .collect();
    assert_eq!(backups.len(), 1);
    #[cfg(unix)]
    assert_eq!(
        std::fs::metadata(&backups[0]).unwrap().permissions().mode() & 0o777,
        0o600
    );
    let saved = Connection::open(&backups[0]).unwrap();
    assert_eq!(
        saved
            .pragma_query_value(None, "user_version", |r| r.get::<_, i64>(0))
            .unwrap(),
        0
    );
    assert_eq!(
        saved
            .query_row("SELECT total_tokens FROM sessions", [], |r| r
                .get::<_, i64>(0))
            .unwrap(),
        321
    );
    assert_eq!(
        c.pragma_query_value(None, "user_version", |r| r.get::<_, i64>(0))
            .unwrap(),
        1
    );
}

#[test]
fn setup_copies_wal_source_without_changing_it_or_overwriting_target() {
    let dir = tempfile::tempdir().unwrap();
    let source = dir.path().join("source.db");
    let target = dir.path().join("shared.db");
    let c = Connection::open(&source).unwrap();
    c.execute_batch(LEGACY_SCHEMA).unwrap();
    c.execute_batch("PRAGMA journal_mode=WAL; UPDATE sessions SET total_tokens=456")
        .unwrap();
    writer::prepare_setup_database(&target, Some(&source)).unwrap();
    let copied = Connection::open(&target).unwrap();
    assert_eq!(
        copied
            .pragma_query_value(None, "journal_mode", |r| r.get::<_, String>(0))
            .unwrap(),
        "wal"
    );
    assert_eq!(
        copied
            .query_row("SELECT total_tokens FROM sessions", [], |r| r
                .get::<_, i64>(0))
            .unwrap(),
        456
    );
    assert_eq!(
        copied
            .pragma_query_value(None, "user_version", |r| r.get::<_, i64>(0))
            .unwrap(),
        1
    );
    assert_eq!(
        c.pragma_query_value(None, "user_version", |r| r.get::<_, i64>(0))
            .unwrap(),
        0
    );
    assert!(writer::prepare_setup_database(&target, Some(&source)).is_err());
}

#[test]
fn setup_rejects_unrecognized_v1_and_preserves_capture_state() {
    let dir = tempfile::tempdir().unwrap();
    let bad = dir.path().join("bad.db");
    let c = Connection::open(&bad).unwrap();
    c.execute_batch("CREATE TABLE unrelated(secret TEXT); INSERT INTO unrelated VALUES ('keep'); PRAGMA user_version=1").unwrap();
    assert!(writer::prepare_setup_database(&bad, None).is_err());
    assert_eq!(
        c.query_row("SELECT secret FROM unrelated", [], |r| r
            .get::<_, String>(0))
            .unwrap(),
        "keep"
    );
    let good = dir.path().join("good.db");
    writer::ensure_schema(&good).unwrap();
    let c = Connection::open(&good).unwrap();
    c.execute_batch("INSERT INTO usage_capture_state VALUES ('codex',1,'done','now')")
        .unwrap();
    writer::prepare_setup_database(&good, None).unwrap();
    assert_eq!(
        c.query_row(
            "SELECT backfill_completed_at FROM usage_capture_state",
            [],
            |r| r.get::<_, String>(0)
        )
        .unwrap(),
        "done"
    );
}

#[test]
fn setup_refuses_invalid_copy_and_keeps_failed_upgrade_backup() {
    let dir = tempfile::tempdir().unwrap();
    let bad = dir.path().join("unrelated.db");
    let target = dir.path().join("target.db");
    Connection::open(&bad)
        .unwrap()
        .execute_batch("CREATE TABLE unrelated(id INTEGER)")
        .unwrap();
    assert!(writer::prepare_setup_database(&target, Some(&bad)).is_err());
    assert!(!target.exists());
    let legacy = dir.path().join("legacy.db");
    let c = Connection::open(&legacy).unwrap();
    c.execute_batch(LEGACY_SCHEMA).unwrap();
    c.execute_batch("CREATE VIEW idx_sessions_provider_date AS SELECT 1")
        .unwrap();
    assert!(writer::prepare_setup_database(&legacy, None).is_err());
    assert_eq!(
        c.pragma_query_value(None, "user_version", |r| r.get::<_, i64>(0))
            .unwrap(),
        0
    );
    let backups: Vec<_> = std::fs::read_dir(dir.path())
        .unwrap()
        .map(|e| e.unwrap().path())
        .filter(|p| p.file_name().unwrap().to_string_lossy().contains("backup"))
        .collect();
    assert_eq!(backups.len(), 1);
    let saved = Connection::open(&backups[0]).unwrap();
    assert_eq!(
        saved
            .query_row("SELECT total_tokens FROM sessions", [], |r| r
                .get::<_, i64>(0))
            .unwrap(),
        120
    );
}

#[test]
fn setup_initializes_missing_and_empty_databases() {
    let dir = tempfile::tempdir().unwrap();
    for name in ["missing.db", "empty.db"] {
        let db = dir.path().join(name);
        if name == "empty.db" {
            Connection::open(&db).unwrap();
        }
        writer::prepare_setup_database(&db, None).unwrap();
        let c = Connection::open(&db).unwrap();
        assert_eq!(
            c.pragma_query_value(None, "journal_mode", |r| r.get::<_, String>(0))
                .unwrap(),
            "wal"
        );
        assert_eq!(
            c.pragma_query_value(None, "user_version", |r| r.get::<_, i64>(0))
                .unwrap(),
            1
        );
    }
}

#[test]
fn setup_rejects_v1_missing_a_required_key() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("missing-key.db");
    let c = Connection::open(&db).unwrap();
    let schema = include_str!("../native/writer/schema.sql").replace(
        "UNIQUE(session_id, step_index)",
        "UNIQUE(session_id, model, step_index)",
    );
    c.execute_batch(&schema).unwrap();
    c.execute_batch("PRAGMA user_version=1").unwrap();
    assert!(writer::prepare_setup_database(&db, None).is_err());
    assert_eq!(
        c.pragma_query_value(None, "user_version", |r| r.get::<_, i64>(0))
            .unwrap(),
        1
    );
}

#[test]
fn setup_copies_v1_source_and_preserves_capture_state() {
    let dir = tempfile::tempdir().unwrap();
    let source = dir.path().join("old-python.db");
    let target = dir.path().join("shared.db");
    writer::ensure_schema(&source).unwrap();
    let c = Connection::open(&source).unwrap();
    c.execute_batch("PRAGMA journal_mode=WAL; INSERT INTO sessions(session_id,timestamp,date,model,updated_at,total_tokens) VALUES ('old','time','day','model','time',789); INSERT INTO usage_capture_state VALUES ('codex',1,'done','now')").unwrap();
    writer::prepare_setup_database(&target, Some(&source)).unwrap();
    let copied = Connection::open(&target).unwrap();
    assert_eq!(
        copied
            .pragma_query_value(None, "journal_mode", |r| r.get::<_, String>(0))
            .unwrap(),
        "wal"
    );
    assert_eq!(
        copied
            .query_row("SELECT total_tokens FROM sessions", [], |r| r
                .get::<_, i64>(0))
            .unwrap(),
        789
    );
    assert_eq!(
        copied
            .query_row(
                "SELECT backfill_completed_at FROM usage_capture_state",
                [],
                |r| r.get::<_, String>(0)
            )
            .unwrap(),
        "done"
    );
    assert_eq!(
        c.query_row("SELECT total_tokens FROM sessions", [], |r| r
            .get::<_, i64>(0))
            .unwrap(),
        789
    );
}

#[test]
fn setup_enables_wal_after_in_place_legacy_upgrade() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("legacy.db");
    let c = Connection::open(&db).unwrap();
    c.execute_batch(LEGACY_SCHEMA).unwrap();
    drop(c);
    writer::prepare_setup_database(&db, None).unwrap();
    let c = Connection::open(&db).unwrap();
    assert_eq!(
        c.pragma_query_value(None, "journal_mode", |r| r.get::<_, String>(0))
            .unwrap(),
        "wal"
    );
}

#[test]
fn setup_never_reuses_or_deletes_orphaned_database_sidecars() {
    let dir = tempfile::tempdir().unwrap();
    let source = dir.path().join("legacy.db");
    Connection::open(&source)
        .unwrap()
        .execute_batch(LEGACY_SCHEMA)
        .unwrap();
    for suffix in ["-wal", "-shm", "-journal"] {
        let target = dir.path().join(format!("shared{suffix}.db"));
        let sidecar = dir.path().join(format!("shared{suffix}.db{suffix}"));
        std::fs::write(&sidecar, "keep").unwrap();
        for copy_from in [None, Some(source.as_path())] {
            assert!(writer::prepare_setup_database(&target, copy_from).is_err());
            assert!(!target.exists());
            assert_eq!(std::fs::read(&sidecar).unwrap(), b"keep");
        }
    }
}

#[test]
fn setup_rejects_a_legacy_layout_that_cannot_supply_event_ids() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("legacy.db");
    let c = Connection::open(&db).unwrap();
    c.execute_batch(&LEGACY_SCHEMA.replace("id INTEGER PRIMARY KEY AUTOINCREMENT", "id TEXT"))
        .unwrap();
    assert!(writer::prepare_setup_database(&db, None).is_err());
    assert_eq!(
        c.query_row("PRAGMA user_version", [], |r| r.get::<_, i64>(0))
            .unwrap(),
        0
    );
}

#[test]
fn setup_backs_up_a_v1_store_before_repairing_missing_views_only_once() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("usage.db");
    writer::ensure_schema(&db).unwrap();
    let c = Connection::open(&db).unwrap();
    c.execute_batch("DROP VIEW provider_daily_summary").unwrap();
    for _ in 0..2 {
        writer::prepare_setup_database(&db, None).unwrap();
    }
    let backups: Vec<_> = std::fs::read_dir(dir.path())
        .unwrap()
        .map(|e| e.unwrap().path())
        .filter(|p| p.file_name().unwrap().to_string_lossy().contains("backup"))
        .collect();
    assert_eq!(backups.len(), 1);
    let sql = "SELECT count(*) FROM sqlite_schema WHERE name = 'provider_daily_summary'";
    assert_eq!(c.query_row(sql, [], |r| r.get::<_, i64>(0)).unwrap(), 1);
    let backup = Connection::open(&backups[0]).unwrap();
    assert_eq!(
        backup.query_row(sql, [], |r| r.get::<_, i64>(0)).unwrap(),
        0
    );
}
