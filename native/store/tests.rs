use super::*;
use tempfile::tempdir;

fn all() -> Window {
    Window {
        start: None,
        end: parse("2026-02-01T00:00:00Z", chrono_tz::UTC).unwrap(),
        inclusive: true,
    }
}
fn fixture(path: &Path) -> Connection {
    let db = Connection::open(path).unwrap();
    db.execute_batch("CREATE TABLE sessions(session_id TEXT PRIMARY KEY, provider TEXT, timestamp TEXT, model TEXT, input_tokens INTEGER, cached_input_tokens INTEGER, output_tokens INTEGER, call_count INTEGER, metadata_json TEXT, cache_write_mode TEXT, activity_at TEXT, created_at TEXT);
    CREATE TABLE token_events(session_id TEXT, provider TEXT, timestamp TEXT, step_index INTEGER, model TEXT,input_tokens INTEGER,cached_input_tokens INTEGER,output_tokens INTEGER,metadata_json TEXT,event_id TEXT,reported_cost_usd REAL,timestamp_missing INTEGER);
    INSERT INTO sessions VALUES('codex:abc','codex','2026-01-04T00:00:00Z','gpt-6-luna',110,10,20,3,'{}','additive','2026-01-06T00:00:00Z','2026-01-04T00:00:00Z');
    INSERT INTO token_events VALUES('codex:abc','codex','2026-01-05T00:00:00Z',1,'gpt-6-luna',100,10,18,'{\"tps_trustworthy\":true,\"tps_duration_seconds\":10,\"tps_output_tokens\":50,\"ttft_seconds\":2.1,\"ttft_kind\":\"turn\"}','resp_test',0.50,0);").unwrap();
    db
}

#[test]
fn missing_and_corrupt_do_not_initialize() {
    let dir = tempdir().unwrap();
    let p = dir.path().join("db");
    assert_eq!(health(&p)["database_exists"], false);
    assert!(
        load(&p, "all", &all(), &Catalog::bundled())
            .unwrap()
            .is_empty()
    );
    assert!(!p.exists());
    std::fs::write(&p, b"not a DB").unwrap();
    let h = health(&p);
    assert_eq!(h["readable"], false);
    assert!(h["error"].is_string());
}

#[test]
fn residuals_and_request_metadata_follow_the_selected_time() {
    let dir = tempdir().unwrap();
    let p = dir.path().join("db");
    let _db = fixture(&p);
    assert_eq!(health(&p)["providers"]["codex"]["sessions"], 1);
    let cat = Catalog::bundled();
    let rows = load(&p, "all", &all(), &cat).unwrap();
    let s = &rows[0];
    assert_eq!(s.row["id"], "abc");
    assert_eq!(s.row["total_tokens"], 130);
    assert_eq!(s.events[0].timing, Some((50, 10.)));
    assert_eq!(s.events[0].ttft.as_ref().unwrap().0, 2.1);
    assert_eq!(s.events[0].request_size, Some(100));
    let w = Window {
        start: parse("2026-01-05T00:00:00Z", chrono_tz::UTC),
        ..all()
    };
    let later = slice(&rows, &w);
    assert_eq!(later[0].row["total_tokens"], 118);
    assert_eq!(later[0].row["cost_cached_usd"], 0.5);
    let earlier = Window {
        start: parse("2026-01-01T00:00:00Z", chrono_tz::UTC),
        end: w.start.unwrap(),
        inclusive: false,
    };
    let old = load(&p, "codex", &earlier, &cat).unwrap();
    assert_eq!(old[0].row["call_count"], 2);
    assert_eq!(old[0].row["total_tokens"], 12);
    assert!(load(&p, "claude-code", &all(), &cat).unwrap().is_empty());
}

#[test]
fn legacy_embedded_writes_are_not_billed_twice() {
    let dir = tempdir().unwrap();
    let p = dir.path().join("db");
    let db = Connection::open(&p).unwrap();
    db.execute_batch("CREATE TABLE sessions(session_id text, timestamp text,model text,input_tokens integer,cache_write_tokens integer,call_count integer);
        INSERT INTO sessions VALUES ('s','2026-01-01','gemini-2.5-pro',200,80,9);").unwrap();
    let rows = load(&p, "all", &all(), &Catalog::bundled()).unwrap();
    assert_eq!(rows[0].row["tool"], "antigravity");
    assert_eq!(rows[0].row["total_tokens"], 200);
    assert_eq!(rows[0].row["cache_write"], 0);
    assert_eq!(rows[0].events[0].calls, 9);
    assert_eq!(rows[0].row["token_source"], "estimated");
}

#[test]
fn old_session_headers_cannot_hide_new_calls_or_residuals() {
    let dir = tempdir().unwrap();
    let path = dir.path().join("db");
    let db = fixture(&path);
    db.execute_batch("UPDATE token_events SET timestamp='2026-01-28T19:30:00+00:00';
    INSERT INTO token_events VALUES ('codex:abc','codex','1769628600',2,'gpt-6-luna',2,0,0,'{}',NULL,0.25,0)").unwrap();
    let zone = chrono_tz::Asia::Kolkata;
    let w = Window {
        start: parse("2026-01-29T00:00:00", zone),
        end: parse("2026-01-29T23:00:00", zone).unwrap(),
        inclusive: true,
    };
    let cat = Catalog::bundled();
    let rows = load(&path, "codex", &w, &cat).unwrap();
    assert_eq!(rows[0].row["cost_cached_usd"], 0.75);
    let early = Window {
        start: parse("2026-01-04T00:00:00Z", zone),
        end: parse("2026-01-05T00:00:00Z", zone).unwrap(),
        inclusive: false,
    };
    assert_eq!(
        load(&path, "codex", &early, &cat).unwrap()[0].row["call_count"],
        1
    );
}

#[test]
fn estimated_events_under_reported_header_are_repriced() {
    let dir = tempdir().unwrap();
    let path = dir.path().join("db");
    let db = fixture(&path);
    db.execute_batch("ALTER TABLE sessions ADD COLUMN reported_cost_usd REAL;
        ALTER TABLE token_events ADD COLUMN cost_usd REAL DEFAULT 0;
        UPDATE sessions SET reported_cost_usd=3.30, model='gpt-6.1-terra',input_tokens=100,output_tokens=18,call_count=1;
        UPDATE token_events SET reported_cost_usd=NULL,model='gpt-6.1-terra';").unwrap();
    let s = load(&path, "all", &all(), &Catalog::bundled())
        .unwrap()
        .remove(0);
    assert_eq!(s.row["cost_source"], "estimated");
    assert!(!s.events[0].reported);
    assert_eq!(s.events[0].cost.usd, 0.0001805);

    // Missing tariff falls back to the authoritative reported total.
    db.execute_batch(
        "UPDATE sessions SET model='unknown-model';UPDATE token_events SET model='unknown-model'",
    )
    .unwrap();
    let raw = load(&path, "all", &all(), &Catalog::bundled())
        .unwrap()
        .remove(0);
    assert_eq!(raw.row["cost_source"], "reported");
    assert_eq!(raw.events[0].cost.usd, 3.3);
}

#[test]
fn inactive_catalog_discovery_tracks_wal_edits_without_learning_orphans() {
    let dir = tempdir().unwrap();
    let path = dir.path().join("db");
    let db = fixture(&path);
    db.execute_batch("PRAGMA journal_mode=WAL;
        UPDATE sessions SET model='custom-0';
        UPDATE token_events SET model='custom-3';
        INSERT INTO token_events(session_id,provider,model) VALUES ('codex:orphan','codex','custom-6');").unwrap();
    let mut index = json!({});
    for i in 0..21 {
        index[format!("custom-{i}")] = json!({"litellm_provider":(["openai","anthropic","gemini"][i%3]),"uncached_input":1.0,"cached_input":0.5,"output":2.0});
    }
    let rates = dir.path().join("feed.json");
    let feed = json!({"source":"litellm","schema_version":1,"fetched_at":"2026-01-01T00:00:00Z","source_url":"https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json","index":index});
    std::fs::write(&rates, feed.to_string()).unwrap();
    let w = Window {
        start: parse("2026-01-28T00:00:00Z", chrono_tz::UTC),
        ..all()
    };
    let inspect = || {
        let cat = Catalog::from_path(&rates);
        assert!(cat.has_feed());
        assert!(load(&path, "all", &w, &cat).unwrap().is_empty());
        cat.payload()
    };
    for _ in 0..2 {
        let payload = inspect();
        assert!(payload.get("custom-0").is_some());
        assert!(payload.get("custom-3").is_some());
        assert!(payload.get("custom-6").is_none());
    }
    db.execute_batch("UPDATE token_events SET model='custom-9' WHERE session_id='codex:abc';")
        .unwrap();
    let updated = inspect();
    assert!(updated.get("custom-3").is_none());
    assert!(updated.get("custom-9").is_some());
}

#[test]
fn stripped_rows_follow_the_same_bounded_read_as_full_sessions() {
    let dir = tempdir().unwrap();
    let path = dir.path().join("db");
    let db = fixture(&path);
    db.execute_batch("INSERT INTO sessions SELECT 'codex:other', provider,timestamp,model,input_tokens,cached_input_tokens,output_tokens,call_count,metadata_json,cache_write_mode,activity_at,created_at FROM sessions").unwrap();
    let cat = Catalog::bundled();
    for range in [
        all(),
        Window {
            start: parse("2026-01-05T00:00:00Z", chrono_tz::UTC),
            ..all()
        },
    ] {
        let rows = load_rows(&path, "all", &range, &cat).unwrap();
        let full: Vec<Value> = load(&path, "all", &range, &cat)
            .unwrap()
            .into_iter()
            .map(|s| s.row)
            .collect();
        assert!(!rows.is_empty());
        assert_eq!(rows, full);
    }
}

#[test]
fn comparison_moves_exclusive_sessions_and_slices_crossing_sessions() {
    let dir = tempdir().unwrap();
    let path = dir.path().join("db");
    let db = fixture(&path);
    db.execute_batch("INSERT INTO sessions SELECT 'codex:other', provider,timestamp,model,input_tokens,cached_input_tokens,output_tokens,call_count,metadata_json,cache_write_mode,activity_at,created_at FROM sessions").unwrap();
    let mut sessions = load(&path, "all", &all(), &Catalog::bundled()).unwrap();
    let original_buffer = sessions
        .iter()
        .find(|s| s.row["id"] == "other")
        .unwrap()
        .events
        .as_ptr();
    let current = Window {
        start: parse("2026-01-05T00:00:00Z", chrono_tz::UTC),
        ..all()
    };
    let prior = Window {
        start: parse("2026-01-01T00:00:00Z", chrono_tz::UTC),
        end: current.start.unwrap(),
        inclusive: false,
    };
    let prior_rows = partition(&mut sessions, &current, &prior);
    assert_eq!(sessions.len(), 1);
    assert_eq!(sessions[0].row["total_tokens"], 118);
    assert_eq!(prior_rows.len(), 2);
    assert_eq!(
        prior_rows
            .iter()
            .find(|s| s.row["id"] == "other")
            .unwrap()
            .events
            .as_ptr(),
        original_buffer
    );
    assert_eq!(
        prior_rows
            .iter()
            .find(|s| s.row["id"] == "abc")
            .unwrap()
            .row["total_tokens"],
        12
    );
}

#[test]
fn corrected_event_does_not_change_authoritative_all_time_session_counts() {
    let dir = tempdir().unwrap();
    let path = dir.path().join("db");
    let db = fixture(&path);
    db.execute_batch(
        "ALTER TABLE sessions ADD COLUMN total_tokens INTEGER;
         UPDATE sessions SET input_tokens=100,output_tokens=18,total_tokens=118,call_count=1;
         UPDATE token_events SET input_tokens=input_tokens+1",
    )
    .unwrap();
    let cat = Catalog::bundled();
    let rows = load(&path, "all", &all(), &cat).unwrap();
    assert_eq!(rows[0].row["total_tokens"], 118);
    assert_eq!(rows[0].events[0].tokens.total(), 119);
    assert!(rows[0].row.get("reported_total_tokens").is_none());
    let limited = Window {
        start: parse("2026-01-01T00:00:00Z", chrono_tz::UTC),
        ..all()
    };
    let scoped = load(&path, "all", &limited, &cat).unwrap();
    assert_eq!(scoped[0].row["total_tokens"], 119);
    assert!(scoped[0].row.get("reported_total_tokens").is_none());
}

#[test]
fn malformed_request_size_cannot_hide_an_unknown_tier() {
    let dir = tempdir().unwrap();
    let path = dir.path().join("db");
    let db = fixture(&path);
    db.execute_batch(r#"UPDATE token_events SET metadata_json='{"request_input_tokens":"oops","service_tier":"unknown"}',reported_cost_usd=NULL, event_id='external';"#).unwrap();
    let rows = load(&path, "all", &all(), &Catalog::bundled()).unwrap();
    let event = &rows[0].events[0];
    assert_eq!(event.tier.as_deref(), Some("unknown"));
    assert_eq!(event.request_size, None);
    assert_eq!(event.cost.usd, 0.0);
}

#[test]
fn numeric_real_and_text_counters_keep_the_event_date() {
    let dir = tempdir().unwrap();
    let p = dir.path().join("db");
    let db = fixture(&p);
    db.execute_batch("UPDATE sessions SET input_tokens=1000000,cached_input_tokens=0,output_tokens=0,call_count=1,model='gpt-5.5'; UPDATE token_events SET input_tokens=1000000.25,cached_input_tokens='0',output_tokens='0',model='gpt-5.5',reported_cost_usd=NULL;").unwrap();
    let later = Window {
        start: parse("2026-01-05T00:00:00Z", chrono_tz::UTC),
        ..all()
    };
    let result = load(&p, "codex", &later, &Catalog::bundled()).unwrap();
    assert_eq!(result[0].row["total_tokens"], 1_000_000);
    assert_eq!(result[0].row["cost_cached_usd"], 10.0);
}

#[test]
fn reported_header_residual_does_not_add_estimated_cost() {
    let dir = tempdir().unwrap();
    let p = dir.path().join("db");
    let db = fixture(&p);
    db.execute_batch("ALTER TABLE sessions ADD COLUMN reported_cost_usd REAL; UPDATE sessions SET input_tokens=1000000,cached_input_tokens=0,output_tokens=0,call_count=1,model='gpt-5.5',reported_cost_usd=10; UPDATE token_events SET input_tokens=400000,cached_input_tokens=0,output_tokens=0,model='gpt-5.5',reported_cost_usd=10;").unwrap();
    let result = load(&p, "codex", &all(), &Catalog::bundled()).unwrap();
    assert_eq!(result[0].row["cost_cached_usd"], 10.0);
    let later = Window {
        start: parse("2026-01-05T00:00:00Z", chrono_tz::UTC),
        ..all()
    };
    assert_eq!(
        load(&p, "codex", &later, &Catalog::bundled()).unwrap()[0].row["cost_cached_usd"],
        10.0
    );
}

#[test]
fn duplicate_antigravity_ids_do_not_double_count() {
    let dir = tempdir().unwrap();
    let p = dir.path().join("db");
    let db = Connection::open(&p).unwrap();
    db.execute_batch("CREATE TABLE sessions(session_id TEXT PRIMARY KEY,provider TEXT,timestamp TEXT,model TEXT,input_tokens INTEGER,output_tokens INTEGER,call_count INTEGER,metadata_json TEXT,cache_write_mode TEXT); CREATE TABLE token_events(session_id TEXT,provider TEXT,timestamp TEXT,step_index INTEGER,model TEXT,input_tokens INTEGER,output_tokens INTEGER,event_id TEXT); INSERT INTO sessions VALUES ('abc','antigravity','2026-01-05T00:00:00Z','gemini-2.5-pro',200,40,1,'{}','additive'),('antigravity:abc','antigravity','2026-01-05T00:00:00Z','gemini-2.5-pro',200,40,1,'{}','additive'); INSERT INTO token_events VALUES ('abc','antigravity','2026-01-05T00:00:00Z',0,'gemini-2.5-pro',200,40,'call-1'),('antigravity:abc','antigravity','2026-01-05T00:00:00Z',0,'gemini-2.5-pro',200,40,'call-1');").unwrap();
    let sessions = load(&p, "all", &all(), &Catalog::bundled()).unwrap();
    assert_eq!(sessions.len(), 1);
    assert_eq!(sessions[0].row["total_tokens"], 240);
    assert_eq!(sessions[0].events.len(), 1);
    assert_eq!(
        load_rows(&p, "all", &all(), &Catalog::bundled())
            .unwrap()
            .len(),
        1
    );
}

#[test]
fn total_only_events_remain_on_the_event_date() {
    let dir = tempdir().unwrap();
    let p = dir.path().join("db");
    let db = fixture(&p);
    db.execute_batch("ALTER TABLE sessions ADD COLUMN total_tokens INTEGER; ALTER TABLE token_events ADD COLUMN total_tokens INTEGER; UPDATE sessions SET input_tokens=0, cached_input_tokens=0,output_tokens=0,total_tokens=214,call_count=1; UPDATE token_events SET input_tokens=0,cached_input_tokens=0,output_tokens=0,total_tokens=214,reported_cost_usd=NULL;").unwrap();
    let later = Window {
        start: parse("2026-01-05T00:00:00Z", chrono_tz::UTC),
        ..all()
    };
    let rows = load(&p, "codex", &later, &Catalog::bundled()).unwrap();
    assert_eq!(rows[0].row["total_tokens"], 214);
    assert_eq!(rows[0].events[0].tokens.total(), 214);
    assert_eq!(rows[0].events[0].tokens.input(), 0);
}

#[test]
fn total_only_overlap_does_not_double_count_a_mixed_breakdown() {
    let dir = tempdir().unwrap();
    let p = dir.path().join("db");
    let db = fixture(&p);
    db.execute_batch("ALTER TABLE sessions ADD COLUMN total_tokens INTEGER; ALTER TABLE token_events ADD COLUMN total_tokens INTEGER; UPDATE sessions SET input_tokens=100,cached_input_tokens=0,output_tokens=0,total_tokens=100,call_count=1; UPDATE token_events SET input_tokens=0,cached_input_tokens=0,output_tokens=0,total_tokens=100;").unwrap();
    let rows = load(&p, "codex", &all(), &Catalog::bundled()).unwrap();
    assert_eq!(rows[0].row["total_tokens"], 100);
    assert_eq!(
        rows[0].events.iter().map(|e| e.tokens.total()).sum::<i64>(),
        100
    );
    db.execute_batch("UPDATE sessions SET input_tokens=0,total_tokens=100; UPDATE token_events SET input_tokens=100,total_tokens=100;").unwrap();
    let rows = load(&p, "codex", &all(), &Catalog::bundled()).unwrap();
    assert_eq!(rows[0].row["total_tokens"], 100);
    assert_eq!(
        rows[0].events.iter().map(|e| e.tokens.total()).sum::<i64>(),
        100
    );
}

#[test]
fn duplicate_antigravity_ids_merge_disjoint_and_overlapping_events_in_each_window() {
    let dir = tempdir().unwrap();
    let p = dir.path().join("db");
    let db = Connection::open(&p).unwrap();
    db.execute_batch("CREATE TABLE sessions(session_id TEXT PRIMARY KEY,provider TEXT,timestamp TEXT,model TEXT,input_tokens INTEGER,output_tokens INTEGER,call_count INTEGER,metadata_json TEXT,cache_write_mode TEXT); CREATE TABLE token_events(session_id TEXT,provider TEXT,timestamp TEXT,step_index INTEGER,model TEXT,input_tokens INTEGER,output_tokens INTEGER,event_id TEXT); INSERT INTO sessions VALUES ('abc','antigravity','2026-01-01T00:00:00Z','gemini-2.5-pro',100,10,1,'{}','additive'),('antigravity:abc','antigravity','2026-01-10T00:00:00Z','gemini-2.5-pro',300,30,2,'{}','additive'); INSERT INTO token_events VALUES ('abc','antigravity','2026-01-01T00:00:00Z',0,'gemini-2.5-pro',100,10,'same'),('antigravity:abc','antigravity','2026-01-01T00:00:00Z',0,'gemini-2.5-pro',100,10,'same'),('antigravity:abc','antigravity','2026-01-10T00:00:00Z',1,'gemini-2.5-pro',200,20,'new');").unwrap();
    let cat = Catalog::bundled();
    let rows = load(&p, "all", &all(), &cat).unwrap();
    assert_eq!(rows.len(), 1);
    assert_eq!(rows[0].row["total_tokens"], 330);
    assert_eq!(rows[0].row["call_count"], 2);
    assert_eq!(rows[0].events.len(), 2);
    let jan10 = Window {
        start: parse("2026-01-10T00:00:00Z", chrono_tz::UTC),
        ..all()
    };
    let rows = load(&p, "all", &jan10, &cat).unwrap();
    assert_eq!(rows.len(), 1);
    assert_eq!(rows[0].row["total_tokens"], 220);
    assert_eq!(rows[0].row["call_count"], 1);
    assert_eq!(
        load_rows(&p, "all", &jan10, &cat).unwrap()[0]["total_tokens"],
        220
    );
}

#[test]
fn reported_header_with_lower_event_charge_and_missing_calls() {
    let dir = tempdir().unwrap();
    let p = dir.path().join("db");
    let db = fixture(&p);
    db.execute_batch("ALTER TABLE sessions ADD COLUMN reported_cost_usd REAL; UPDATE sessions SET input_tokens=1000000,cached_input_tokens=0,output_tokens=0,call_count=3,model='gpt-5.5',reported_cost_usd=10; UPDATE token_events SET input_tokens=400000,cached_input_tokens=0,output_tokens=0,model='gpt-5.5',reported_cost_usd=4;").unwrap();
    let cat = Catalog::bundled();
    let current = load(&p, "codex", &all(), &cat).unwrap();
    assert_eq!(current[0].row["total_tokens"], 1000000);
    assert_eq!(current[0].row["cost_cached_usd"], 10.0);
    let later = Window {
        start: parse("2026-01-05T00:00:00Z", chrono_tz::UTC),
        ..all()
    };
    let selected = load(&p, "codex", &later, &cat).unwrap();
    assert_eq!(selected[0].row["total_tokens"], 400000);
    assert_eq!(selected[0].row["cost_cached_usd"], 4.0);
    let earlier = Window {
        start: parse("2026-01-04T00:00:00Z", chrono_tz::UTC),
        end: later.start.unwrap(),
        inclusive: false,
    };
    let selected = load(&p, "codex", &earlier, &cat).unwrap();
    assert_eq!(selected[0].row["total_tokens"], 0);
    assert_eq!(selected[0].row["call_count"], 2);
    assert_eq!(selected[0].row["cost_cached_usd"], 0.0);
}

#[test]
fn duplicate_antigravity_reported_headers_charge_only_unique_overlap() {
    let dir = tempdir().unwrap();
    let p = dir.path().join("db");
    let db = Connection::open(&p).unwrap();
    db.execute_batch("CREATE TABLE sessions(session_id TEXT PRIMARY KEY,provider TEXT,timestamp TEXT,model TEXT,input_tokens INTEGER,call_count INTEGER,metadata_json TEXT,reported_cost_usd REAL); CREATE TABLE token_events(session_id TEXT,provider TEXT,timestamp TEXT,step_index INTEGER,model TEXT,input_tokens INTEGER,event_id TEXT,reported_cost_usd REAL); INSERT INTO sessions VALUES ('abc','antigravity','2026-01-01T00:00:00Z','gemini-2.5-pro',200,2,'{}',10),('antigravity:abc','antigravity','2026-01-01T00:00:00Z','gemini-2.5-pro',200,2,'{}',30); INSERT INTO token_events VALUES ('abc','antigravity','2026-01-01T00:00:00Z',0,'gemini-2.5-pro',100,'a',5),('abc','antigravity','2026-01-02T00:00:00Z',1,'gemini-2.5-pro',100,'shared',5),('antigravity:abc','antigravity','2026-01-02T00:00:00Z',0,'gemini-2.5-pro',100,'shared',10),('antigravity:abc','antigravity','2026-01-03T00:00:00Z',1,'gemini-2.5-pro',100,'c',10);").unwrap();
    let rows = load(&p, "all", &all(), &Catalog::bundled()).unwrap();
    assert_eq!(rows.len(), 1);
    assert_eq!(rows[0].row["total_tokens"], 300);
    assert_eq!(rows[0].row["cost_cached_usd"], 25.0);
    let selected = Window {
        start: parse("2026-01-03T00:00:00Z", chrono_tz::UTC),
        ..all()
    };
    let later = load(&p, "all", &selected, &Catalog::bundled()).unwrap();
    assert!((later[0].row["cost_cached_usd"].as_f64().unwrap() - 25.0 / 3.0).abs() < 0.000001);
    // No-ID entries with different totals are distinct in both the event
    // selection and the calculation of the accepted charge.
    db.execute_batch("ALTER TABLE token_events ADD COLUMN total_tokens INTEGER; UPDATE token_events SET event_id=NULL,total_tokens=CASE WHEN session_id='abc' THEN 100 ELSE 200 END WHERE event_id='shared';").unwrap();
    let rows = load(&p, "all", &all(), &Catalog::bundled()).unwrap();
    assert_eq!(rows[0].row["total_tokens"], 400);
    assert_eq!(rows[0].row["cost_cached_usd"], 40.0);
}

#[test]
fn duplicate_antigravity_headers_merge_without_event_table_or_provider() {
    let dir = tempdir().unwrap();
    let p = dir.path().join("db");
    let db = Connection::open(&p).unwrap();
    db.execute_batch("CREATE TABLE sessions(session_id TEXT PRIMARY KEY,timestamp TEXT,model TEXT,input_tokens INTEGER,call_count INTEGER); INSERT INTO sessions VALUES ('abc','2026-01-01T00:00:00Z','gemini-2.5-pro',100,1),('antigravity:abc','2026-01-01T00:00:00Z','gemini-2.5-pro',100,1);").unwrap();
    let rows = load(&p, "all", &all(), &Catalog::bundled()).unwrap();
    assert_eq!(rows.len(), 1);
    assert_eq!(rows[0].row["total_tokens"], 100);
}

#[test]
fn duplicate_antigravity_providerless_events_reconcile_before_slicing() {
    let dir = tempdir().unwrap();
    let p = dir.path().join("db");
    let db = Connection::open(&p).unwrap();
    db.execute_batch("CREATE TABLE sessions(session_id TEXT PRIMARY KEY,timestamp TEXT,model TEXT,input_tokens INTEGER,call_count INTEGER); CREATE TABLE token_events(session_id TEXT,timestamp TEXT,model TEXT,input_tokens INTEGER,event_id TEXT); INSERT INTO sessions VALUES ('abc','2026-01-01T00:00:00Z','gemini-2.5-pro',100,1),('antigravity:abc','2026-01-01T00:00:00Z','gemini-2.5-pro',200,2); INSERT INTO token_events VALUES ('abc','2026-01-01T00:00:00Z','gemini-2.5-pro',100,'a'),('antigravity:abc','2026-01-01T00:00:00Z','gemini-2.5-pro',100,'a'),('antigravity:abc','2026-01-03T00:00:00Z','gemini-2.5-pro',100,'b');").unwrap();
    let window = Window {
        start: parse("2026-01-03T00:00:00Z", chrono_tz::UTC),
        ..all()
    };
    let rows = load(&p, "all", &window, &Catalog::bundled()).unwrap();
    assert_eq!(rows.len(), 1);
    assert_eq!(rows[0].row["total_tokens"], 100);
    assert_eq!(rows[0].row["call_count"], 1);
}
