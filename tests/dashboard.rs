mod common;
use common::Server;
use rusqlite::Connection;
use serde_json::Value;

#[test]
fn embedded_dashboard_preserves_every_asset() {
    let server = Server::new();
    let (status, headers, html) = server.fetch("/", "");
    assert_eq!(status, 200);
    assert!(headers.contains("no-store"));
    let re = regex::Regex::new(r#"\?v=[A-Za-z0-9]+"#).unwrap();
    assert_eq!(
        re.replace_all(&html, ""),
        include_str!("../src/templates/index.html")
    );
    for kind in ["css", "js"] {
        for entry in std::fs::read_dir(format!("src/static/{kind}")).unwrap() {
            let path = entry.unwrap().path();
            if path.extension().and_then(|s| s.to_str()) != Some(kind) {
                continue;
            }
            let url = format!(
                "/static/{kind}/{}?v=1",
                path.file_name().unwrap().to_str().unwrap()
            );
            let (code, _, body) = server.fetch(&url, "");
            assert_eq!(code, 200, "{url}");
            assert_eq!(body, std::fs::read_to_string(&path).unwrap());
        }
    }
    assert_eq!(server.fetch("/static/../Cargo.toml", "").0, 404);
}
#[test]
fn usage_refreshes_after_in_place_wal_correction() {
    let server = Server::new();
    let db = server.seed();
    let path = "/api/usage?tool=all&time_range=month&view=bill";
    let (status, h, body) = server.fetch(path, "");
    assert_eq!(status, 200, "{body}");
    let bill: Value = serde_json::from_str(&body).unwrap();
    assert_eq!(bill["summary"]["total_tokens"], 120);
    assert_eq!(bill["summary"]["total_cost_usd"], 0.000875);
    let detail=server.json("/api/usage?time_range=month&view=summary&include_cost_breakdown=true&defer=comparison,session_groups");
    assert_eq!(detail["summary"], bill["summary"]);
    assert_eq!(detail["heatmap_daily"].as_array().unwrap().len(), 30);
    assert_eq!(
        detail["models"][0]["key"],
        bill["landing"]["models"][0]["key"]
    );
    let etag = h.lines().find_map(|s| s.strip_prefix("etag: ")).unwrap();
    let validator = format!("If-None-Match: W/{etag}\r\n");
    assert_eq!(server.fetch(path, &validator).0, 304);
    db.execute_batch("BEGIN; UPDATE token_events SET output_tokens=21,total_tokens=121; UPDATE sessions SET output_tokens=21,total_tokens=121; COMMIT;").unwrap();
    let (status, _, body) = server.fetch(path, &validator);
    assert_eq!(status, 200);
    let corrected: Value = serde_json::from_str(&body).unwrap();
    assert_eq!(corrected["summary"]["total_tokens"], 121);
    assert_eq!(
        server.json("/api/usage/sessions?time_range=month&q=my+test")["total"],
        1
    );
}
#[test]
fn empty_store_and_invalid_filters() {
    let server = Server::new();
    assert_eq!(server.json("/api/health")["status"], "ok");
    let empty = server.json("/api/usage?time_range=all");
    assert_eq!(empty["store"]["readable"], false);
    assert_eq!(empty["summary"]["total_tokens"], 0);
    assert!(!server.root.path().join("usage.db").exists());
    for (query, status) in [
        ("usage?time_range=invalid", 400),
        ("usage?view=bill", 400),
        ("usage?view=no", 422),
        ("usage?defer=no", 400),
        ("usage/sessions?limit=0", 422),
        ("usage/sessions?offset=-1", 422),
        ("routing-simulation?capability=true&bad=1", 400),
        ("routing-simulation?role=no", 422),
    ] {
        assert_eq!(
            server.fetch(&format!("/api/{query}"), "").0,
            status,
            "{query}"
        );
    }
}

#[test]
fn unknown_offline_model_is_explicitly_unpriced() {
    let server = Server::new();
    let db = server.seed();
    db.execute_batch(
        "UPDATE sessions SET model='gpt-5.4'; UPDATE token_events SET model='gpt-5.4';",
    )
    .unwrap();
    let bill = server.json("/api/usage?tool=all&time_range=month&view=bill");
    assert_eq!(bill["summary"]["total_tokens"], 120);
    assert_eq!(bill["summary"]["cost_complete"], false);
    assert_eq!(bill["landing"]["models"][0]["unpriced"], true);
}

#[test]
fn session_pages_follow_the_same_snapshot_as_summaries() {
    let server = Server::new();
    let db = server.seed();
    let summary = "/api/usage?time_range=month&view=summary";
    let page = "/api/usage/sessions?time_range=month&limit=1&q=my";
    assert_eq!(server.json(summary)["summary"]["total_tokens"], 120);
    assert_eq!(server.json(page)["sessions"][0]["total_tokens"], 120);
    assert_eq!(
        server.json("/api/usage/sessions?time_range=month&tool=claude")["total"],
        0
    );
    assert_eq!(
        server.json("/api/usage/sessions?time_range=month&offset=1")["sessions"],
        serde_json::json!([])
    );
    db.execute_batch("BEGIN; UPDATE token_events SET output_tokens=22,total_tokens=122; UPDATE sessions SET output_tokens=22,total_tokens=122; COMMIT;").unwrap();
    assert_eq!(server.json(page)["sessions"][0]["total_tokens"], 122);
    assert_eq!(server.json(summary)["summary"]["total_tokens"], 122);
    assert_eq!(
        server.json("/api/usage?time_range=month&view=full")["sessions"][0]["total_tokens"],
        122
    );
}

#[test]
fn a_clean_database_replacement_invalidates_both_caches() {
    let server = Server::new();
    let db = server.seed();
    db.execute_batch("PRAGMA journal_mode=DELETE;").unwrap();
    drop(db);
    let bill = "/api/usage?time_range=month&view=bill";
    let page = "/api/usage/sessions?time_range=month";
    assert_eq!(server.json(bill)["summary"]["total_tokens"], 120);
    assert_eq!(server.json(page)["sessions"][0]["total_tokens"], 120);

    // Both databases are closed, without any WAL sidecars. A live store must
    // never be replaced by copying over just its main file.
    let path = server.root.path().join("usage.db");
    let replacement = server.root.path().join("new.db");
    std::fs::copy(&path, &replacement).unwrap();
    let db = Connection::open(&replacement).unwrap();
    db.execute_batch(
        "BEGIN;
        UPDATE token_events SET output_tokens=30,total_tokens=130;
        UPDATE sessions SET output_tokens=30,total_tokens=130;
        COMMIT;",
    )
    .unwrap();
    drop(db);
    std::fs::rename(&replacement, &path).unwrap();
    let bytes = std::fs::read(&path).unwrap();
    assert_eq!(server.json(page)["sessions"][0]["total_tokens"], 130);
    assert_eq!(server.json(bill)["summary"]["total_tokens"], 130);
    assert_eq!(std::fs::read(&path).unwrap(), bytes);
}

#[cfg(feature = "benchmark-clock")]
#[test]
fn bill_is_independent_of_the_deferred_calendar_and_revalidates_before_details() {
    let server = Server::with_env(&[("AI_USAGE_BENCHMARK_NOW", "2026-12-03T15:00:00Z")]);
    let db = server.seed();
    db.execute_batch(
        "UPDATE sessions SET timestamp='2026-12-02T12:00:00Z', activity_at='2026-12-02T12:00:00Z';
         UPDATE token_events SET timestamp='2026-12-02T12:00:00Z';
         INSERT INTO sessions (session_id,timestamp,date,model,title,provider,input_tokens,total_tokens,call_count,updated_at,activity_at)
         VALUES ('codex:old','2026-11-20T12:00:00Z','2026-11-20','gpt-5.5',x'fe','codex',40,40,1,
                 '2026-11-20T12:00:00Z','2026-11-20T12:00:00Z');",
    ).unwrap();
    let bill = server.json("/api/usage?time_range=month&view=bill");
    assert_eq!(bill["summary"]["total_tokens"], 120);
    assert!(bill.get("heatmap_daily").is_none());
    db.execute_batch(
        "UPDATE sessions SET title='Old' WHERE session_id='codex:old';
         UPDATE sessions SET output_tokens=21,total_tokens=121 WHERE session_id='codex:thread';
         UPDATE token_events SET output_tokens=21,total_tokens=121;",
    )
    .unwrap();
    let detail = server.json("/api/usage?time_range=month&view=summary&include_window_bounds=false&include_cost_breakdown=true&defer=comparison,session_groups");
    assert_eq!(detail["summary"]["total_tokens"], 121);
    let cells = detail["heatmap_daily"].as_array().unwrap();
    assert_eq!(cells.len(), 30);
    assert_eq!(
        cells
            .iter()
            .map(|d| d["total_tokens"].as_i64().unwrap())
            .sum::<i64>(),
        161
    );
}

#[cfg(any(target_os = "linux", target_os = "macos"))]
#[test]
fn restart_reuses_only_a_private_unchanged_monthly_bill() {
    use std::os::unix::fs::{MetadataExt, PermissionsExt, symlink};
    let first = Server::new();
    let db = first.seed();
    let bill = "/api/usage?time_range=month&view=bill";
    let initial = first.json(bill);
    let root = first.root.path();
    let snapshot = root.join(".cache/ai-usage-dashboard/priced-month.cache");
    let info = snapshot.symlink_metadata().expect("private restart cache");
    assert_eq!(info.mode() & 0o777, 0o600);
    assert!(info.len() <= 512 * 1024);
    let raw = std::fs::read_to_string(&snapshot).unwrap();
    for private in [
        "My test",
        "codex:thread",
        "resp_unit",
        "metadata_json",
        "usage.db",
    ] {
        assert!(!raw.contains(private), "cache contained {private}");
    }
    let database = root.join("usage.db");
    let read_again = || {
        Server::with_env(&[
            ("HOME", root.to_str().unwrap()),
            ("AI_USAGE_DB_PATH", database.to_str().unwrap()),
        ])
        .json(bill)
    };
    let hit = read_again();
    assert_eq!(hit["summary"], initial["summary"]);
    assert_eq!(hit["landing"], initial["landing"]);
    assert_eq!(
        snapshot.metadata().unwrap().ino(),
        info.ino(),
        "hit must not rewrite the snapshot"
    );
    db.execute_batch("UPDATE token_events SET output_tokens=21,total_tokens=121;")
        .unwrap();
    assert_eq!(read_again()["summary"]["total_tokens"], 121);
    assert_ne!(snapshot.metadata().unwrap().ino(), info.ino());
    std::fs::write(&snapshot, b"invalid cache").unwrap();
    assert_eq!(read_again()["summary"]["total_tokens"], 121);
    assert_ne!(std::fs::read(&snapshot).unwrap(), b"invalid cache");
    let target = root.join("unrelated");
    std::fs::write(&target, b"do not change").unwrap();
    std::fs::set_permissions(&target, std::fs::Permissions::from_mode(0o600)).unwrap();
    std::fs::remove_file(&snapshot).unwrap();
    symlink(&target, &snapshot).unwrap();
    assert_eq!(read_again()["summary"]["total_tokens"], 121);
    assert_eq!(std::fs::read(&target).unwrap(), b"do not change");
    assert!(snapshot.is_symlink());
}

#[cfg(all(
    feature = "benchmark-clock",
    any(target_os = "macos", target_os = "linux")
))]
#[test]
fn monthly_cache_recomputes_projection_and_does_not_hide_future_calls() {
    let initial = Server::with_env(&[("AI_USAGE_BENCHMARK_NOW", "2026-12-05T12:00:00Z")]);
    let db = initial.seed();
    db.execute_batch(
        "UPDATE sessions SET timestamp='2026-12-05T10:00:00Z',activity_at='2026-12-05T10:00:00Z';
         UPDATE token_events SET timestamp='2026-12-05T10:00:00Z';",
    )
    .unwrap();
    let root = initial.root.path();
    let dbpath = root.join("usage.db");
    let bill = "/api/usage?time_range=month&view=bill";
    let at = |time| {
        Server::with_env(&[
            ("HOME", root.to_str().unwrap()),
            ("AI_USAGE_DB_PATH", dbpath.to_str().unwrap()),
            ("AI_USAGE_BENCHMARK_NOW", time),
        ])
        .json(bill)
    };
    let first = initial.json(bill);
    let after = at("2026-12-05T23:00:00Z");
    assert_eq!(first["summary"], after["summary"]);
    assert_ne!(
        first["analytics"]["monthly_projection_usd"],
        after["analytics"]["monthly_projection_usd"]
    );
    assert_eq!(at("2026-12-05T09:00:00Z")["summary"]["total_tokens"], 0);
    db.execute_batch("UPDATE token_events SET timestamp='2026-12-05T18:00:00Z'")
        .unwrap();
    assert_eq!(at("2026-12-05T17:00:00Z")["summary"]["total_tokens"], 0);
    assert_eq!(at("2026-12-05T19:00:00Z")["summary"]["total_tokens"], 120);
    assert_eq!(at("2027-01-01T00:00:01Z")["summary"]["total_tokens"], 0);
}
