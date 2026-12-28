//! Public HTTP behavior exercised against the shipped executable and private stores.
mod common;
use common::Server;
use rusqlite::Connection;
use serde_json::{Value, json};
use std::fs;

fn etag(headers: &str) -> &str {
    headers
        .lines()
        .find_map(|line| line.strip_prefix("etag: "))
        .expect("ETag header")
}

#[test]
fn missing_and_corrupt_stores_report_health_and_recover() {
    let server = Server::new();
    let url = "/api/usage?time_range=all&view=summary";
    let path = server.root.path().join("usage.db");
    let missing = server.json(url);
    assert_eq!(missing["store"]["database_exists"], false);
    assert_eq!(missing["store"]["readable"], false);
    assert!(missing["store"]["error"].is_null());
    assert_eq!(missing["summary"]["total_tokens"], 0);
    assert!(!path.exists());

    fs::write(&path, b"not a sqlite database").unwrap();
    let bad = server.json(url);
    assert_eq!(bad["store"]["database_exists"], true);
    assert_eq!(bad["store"]["readable"], false);
    assert!(
        bad["store"]["error"]
            .as_str()
            .is_some_and(|s| !s.is_empty())
    );
    assert_eq!(bad["summary"]["total_tokens"], 0);
    assert_eq!(fs::read(&path).unwrap(), b"not a sqlite database");
    fs::remove_file(&path).unwrap();
    let _db = server.seed();
    let restored = server.json(url);
    assert_eq!(restored["store"]["readable"], true);
    assert_eq!(restored["store"]["providers"]["codex"]["sessions"], 1);
    assert_eq!(restored["summary"]["total_tokens"], 120);
}

#[test]
fn an_empty_valid_store_is_readable_without_migration() {
    let server = Server::new();
    let path = server.root.path().join("usage.db");
    let db = Connection::open(&path).unwrap();
    db.execute_batch("CREATE TABLE marker (value TEXT); INSERT INTO marker VALUES ('intact');")
        .unwrap();
    drop(db);
    let before = fs::read(&path).unwrap();
    let usage = server.json("/api/usage?time_range=all&view=summary");
    assert_eq!(usage["store"]["readable"], true);
    assert_eq!(usage["store"]["providers"], json!({}));
    assert_eq!(usage["summary"]["total_tokens"], 0);
    assert_eq!(fs::read(&path).unwrap(), before);
}

#[test]
fn response_variants_and_conditional_requests_are_isolated() {
    let server = Server::new();
    let _db = server.seed();
    let base = "/api/usage?tool=codex&time_range=month&view=summary";
    let split = format!("{base}&include_cost_breakdown=true");
    let deferred = format!("{base}&defer=heatmap,comparison");
    let full = "/api/usage?tool=codex&time_range=month&view=full";
    let (status, h_base, b_base) = server.fetch(base, "");
    let (status_split, h_split, b_split) = server.fetch(&split, "");
    let (status_deferred, h_deferred, b_deferred) = server.fetch(&deferred, "");
    assert_eq!((status, status_split, status_deferred), (200, 200, 200));
    let base_json: Value = serde_json::from_str(&b_base).unwrap();
    let split_json: Value = serde_json::from_str(&b_split).unwrap();
    let deferred_json: Value = serde_json::from_str(&b_deferred).unwrap();
    assert!(base_json["summary"].get("cost_split_usd").is_none());
    assert!(split_json["summary"].get("cost_split_usd").is_some());
    assert_eq!(deferred_json["deferred"], json!(["comparison", "heatmap"]));
    assert_ne!(etag(&h_base), etag(&h_split));
    assert_ne!(etag(&h_base), etag(&h_deferred));
    assert_eq!(
        server
            .fetch(&split, &format!("If-None-Match: {}\r\n", etag(&h_base)))
            .0,
        200
    );
    for header in [
        format!("W/{}", etag(&h_split)),
        format!("\"other\", W/{}", etag(&h_split)),
        "*".into(),
    ] {
        let (code, headers, body) = server.fetch(&split, &format!("If-None-Match: {header}\r\n"));
        assert_eq!(code, 304);
        assert_eq!(body, "");
        assert!(headers.contains("cache-control: no-store"));
        assert_eq!(etag(&headers), etag(&h_split));
    }
    assert!(base_json.get("sessions").is_none());
    let full_json = server.json(full);
    assert!(full_json.get("tool_costs").is_none());
    assert_eq!(full_json["sessions"].as_array().unwrap().len(), 1);
    assert_eq!(server.json(base)["summary"], base_json["summary"]);
}

#[test]
fn session_search_paginates_all_matches() {
    let server = Server::new();
    let db = server.seed();
    db.execute_batch("WITH RECURSIVE n(i) AS (VALUES(0) UNION ALL SELECT i+1 FROM n WHERE i<129)
        INSERT INTO sessions (session_id,timestamp,date,model,title,provider,cache_write_mode,input_tokens,output_tokens,total_tokens,call_count,updated_at,activity_at)
        SELECT 'codex:page-'||printf('%03d',i),strftime('%Y-%m-%dT%H:%M:%S+00:00','now'),date('now'),'gpt-5.5',CASE WHEN i<110 THEN 'Needle ' ELSE 'Plain ' END || i,'codex','additive',10,1,11,1,datetime('now'),strftime('%Y-%m-%dT%H:%M:%S+00:00','now') FROM n;").unwrap();
    let url = "/api/usage/sessions?tool=codex&time_range=all&q=NEEDLE";
    let first = server.json(url);
    let tail = server.json(&format!("{url}&offset=100&limit=100"));
    assert_eq!(first["total"], 110);
    assert_eq!(first["offset"], 0);
    assert_eq!(first["limit"], 100);
    assert_eq!(first["sessions"].as_array().unwrap().len(), 100);
    assert_eq!(tail["total"], 110);
    assert_eq!(tail["offset"], 100);
    assert_eq!(tail["sessions"].as_array().unwrap().len(), 10);
    let ids: std::collections::HashSet<_> = first["sessions"]
        .as_array()
        .unwrap()
        .iter()
        .chain(tail["sessions"].as_array().unwrap())
        .map(|s| s["id"].as_str().unwrap())
        .collect();
    assert_eq!(ids.len(), 110);
    assert_eq!(
        server.json("/api/usage/sessions?tool=codex&time_range=all&q=absent")["total"],
        0
    );
}

#[test]
fn disabled_staging_returns_complete_summary_and_ignores_defer() {
    let server = Server::with_env(&[("AI_USAGE_STAGED", "0")]);
    let _db = server.seed();
    let body = server.json("/api/usage?tool=all&time_range=month&view=bill&defer=heatmap,comparison,session_groups,bogus");
    assert!(body.get("pricing").is_some());
    assert!(body["summary"].get("cost_split_usd").is_some());
    assert!(body["analytics"].get("top_sessions").is_some());
    assert!(body.get("deferred").is_none());
}

#[test]
fn validation_rejects_invalid_query_values() {
    let server = Server::new();
    for (url, expected) in [
        ("/api/usage?tool=unknown", 400),
        ("/api/usage?time_range=custom", 400),
        ("/api/usage?time_range=custom&start=not-a-date", 400),
        (
            "/api/usage?time_range=custom&start=2026-10-02&end=2026-10-01",
            400,
        ),
        ("/api/usage?time_range=month&view=bill&tool=codex", 400),
        (
            "/api/usage?time_range=month&view=summary&defer=comparison,bogus",
            400,
        ),
        ("/api/usage?allow_stale=maybe", 422),
        ("/api/usage/sessions?limit=101", 422),
        ("/api/usage/sessions?grouped=perhaps", 422),
        ("/api/routing-simulation?capability=perhaps", 422),
        ("/api/routing-simulation?frontiercode_weight=101", 422),
    ] {
        assert_eq!(server.fetch(url, "").0, expected, "{url}");
    }
}

#[test]
fn provider_filters_keep_store_health_unfiltered_and_revalidate_each_view() {
    let server = Server::new();
    let db = server.seed();
    db.execute_batch("BEGIN;
        UPDATE sessions SET updated_at='2026-01-01T00:00:00+00:00' WHERE provider='codex';
        INSERT INTO sessions (session_id,timestamp,date,model,title,provider,cache_write_mode,input_tokens,output_tokens,total_tokens,call_count,updated_at,activity_at)
        VALUES ('claude-code:other',strftime('%Y-%m-%dT%H:%M:%S+00:00','now'),date('now'),'claude-sonnet-4-5','Other','claude-code','additive',200,30,230,1,'2026-02-01T00:00:00+00:00',strftime('%Y-%m-%dT%H:%M:%S+00:00','now'));
        INSERT INTO token_events(session_id,step_index,timestamp,model,provider,cache_write_mode,input_tokens,output_tokens,total_tokens,event_id)
        SELECT session_id,0,timestamp,model,provider,cache_write_mode,input_tokens,output_tokens,total_tokens,'resp_other' FROM sessions WHERE provider='claude-code';
        COMMIT;").unwrap();
    let codex = "/api/usage?tool=codex&time_range=month&view=summary";
    let claude = "/api/usage?tool=claude-code&time_range=month&view=summary";
    let all = "/api/usage?tool=all&time_range=month&view=summary";
    let (code, _codex_h, codex_b) = server.fetch(codex, "");
    assert_eq!(code, 200);
    let first: Value = serde_json::from_str(&codex_b).unwrap();
    assert_eq!(first["summary"]["total_tokens"], 120);
    assert_eq!(
        first["store"]["providers"]["codex"],
        json!({"sessions":1,"last_write_at":"2026-01-01T00:00:00+00:00"})
    );
    assert_eq!(
        first["store"]["providers"]["claude-code"],
        json!({"sessions":1,"last_write_at":"2026-02-01T00:00:00+00:00"})
    );
    assert_eq!(server.json(claude)["summary"]["total_tokens"], 230);
    assert_eq!(server.json(all)["summary"]["total_tokens"], 350);
    db.execute_batch("BEGIN; UPDATE token_events SET output_tokens=31,total_tokens=231 WHERE provider='claude-code'; UPDATE sessions SET output_tokens=31,total_tokens=231 WHERE provider='claude-code'; COMMIT;").unwrap();
    assert_eq!(server.json(claude)["summary"]["total_tokens"], 231);
    assert_eq!(server.json(all)["summary"]["total_tokens"], 351);
    assert_eq!(server.json(codex)["summary"]["total_tokens"], 120);
    let (code, headers, body) = server.fetch(codex, "");
    assert_eq!(code, 200);
    let after: Value = serde_json::from_str(&body).unwrap();
    assert_eq!(after["summary"]["total_tokens"], 120);
    let (code, _, body) = server.fetch(codex, &format!("If-None-Match: {}\r\n", etag(&headers)));
    assert_eq!(code, 304);
    assert!(body.is_empty());
}

#[test]
fn removed_and_replaced_store_does_not_serve_a_warm_response() {
    let server = Server::new();
    let db = server.seed();
    db.execute_batch("PRAGMA journal_mode=DELETE;").unwrap();
    drop(db);
    let url = "/api/usage?time_range=all&view=summary";
    let (status, headers, _) = server.fetch(url, "");
    assert_eq!(status, 200);
    let path = server.root.path().join("usage.db");
    fs::remove_file(&path).unwrap();
    let (status, _, body) = server.fetch(url, &format!("If-None-Match: {}\r\n", etag(&headers)));
    assert_eq!(status, 200);
    let missing: Value = serde_json::from_str(&body).unwrap();
    assert_eq!(missing["store"]["readable"], false);
    assert_eq!(missing["store"]["database_exists"], false);
    assert_eq!(missing["summary"]["total_tokens"], 0);
    assert!(!path.exists());
    let _db = server.seed();
    assert_eq!(server.json(url)["summary"]["total_tokens"], 120);
}

#[test]
fn stale_poll_cannot_revive_a_store_found_unreadable_by_another_view() {
    let server = Server::new();
    drop(server.seed());
    let url = "/api/usage?time_range=all&view=summary";
    let (_, headers, _) = server.fetch(url, "");
    fs::write(server.root.path().join("usage.db"), b"unreadable store").unwrap();
    assert_eq!(
        server.json("/api/usage?time_range=all")["store"]["readable"],
        false
    );
    let (code, _, body) = server.fetch(
        &format!("{url}&allow_stale=true"),
        &format!("If-None-Match: {}\r\n", etag(&headers)),
    );
    assert_eq!(code, 200);
    assert_eq!(
        serde_json::from_str::<Value>(&body).unwrap()["store"]["readable"],
        false
    );
}

#[test]
fn replacing_the_database_never_leaks_previous_usage_on_a_stale_poll() {
    let server = Server::new();
    drop(server.seed());
    let url = "/api/usage?time_range=all&view=summary";
    assert_eq!(server.json(url)["summary"]["total_tokens"], 120);
    let replacement = server.root.path().join("replacement.db");
    let db = Connection::open(&replacement).unwrap();
    db.execute_batch("CREATE TABLE marker (id INTEGER);")
        .unwrap();
    drop(db);
    fs::rename(replacement, server.root.path().join("usage.db")).unwrap();
    let usage = server.json(&format!("{url}&allow_stale=true"));
    assert_eq!(usage["store"]["readable"], true);
    assert_eq!(usage["summary"]["total_tokens"], 0);
}

fn write_rate(server: &Server, rate: f64) {
    let dir = server.root.path().join(".cache/ai-usage-dashboard");
    fs::create_dir_all(&dir).unwrap();
    let mut index = json!({});
    for i in 0..21 {
        let name = if i == 0 {
            "gpt-5.5".to_owned()
        } else {
            format!("test-{i}")
        };
        index[name] = json!({"litellm_provider":(["openai","anthropic","gemini"][i%3]),
            "uncached_input":rate,"cached_input":0.5,"output":2.0});
    }
    let feed = json!({"source":"litellm","schema_version":1,"fetched_at":"2026-01-01T00:00:00Z",
        "source_url":"https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json","index":index});
    fs::write(dir.join("new"), feed.to_string()).unwrap();
    fs::rename(dir.join("new"), dir.join("litellm-pricing.json")).unwrap();
}

#[test]
fn pricing_refresh_reapplies_discovery_without_another_usage_request() {
    for start_with_feed in [true, false] {
        let server = Server::new();
        let _db = server.seed();
        if start_with_feed {
            write_rate(&server, 7.);
        }
        let url = "/api/usage?time_range=all&view=summary";
        assert_eq!(server.json(url)["summary"]["total_tokens"], 120);
        let first = server.json("/api/pricing");
        assert_eq!(
            first["gpt-5.5"]["uncached_input"],
            if start_with_feed { 7. } else { 5. }
        );
        write_rate(&server, 9.);
        let updated = server.json("/api/pricing");
        assert_eq!(updated["__meta__"]["source"], "litellm-cache");
        assert_eq!(updated["gpt-5.5"]["uncached_input"], 9.);
        assert!(updated.get("test-3").is_none());
        let second = server.json(&format!("{url}&allow_stale=true"));
        assert_eq!(second, server.json(url));
    }
}

#[test]
fn trailing_slashes_redirect_known_api_paths_and_preserve_queries() {
    let server = Server::new();
    for route in [
        "health",
        "usage",
        "usage/sessions",
        "routing-simulation",
        "pricing",
    ] {
        let (status, headers, _) = server.fetch(&format!("/api/{route}/?q=a%2Fb&limit=5"), "");
        assert_eq!(status, 307, "{route}");
        assert!(headers.contains(&format!("location: /api/{route}?q=a%2fb&limit=5\r\n")));
    }
    assert_eq!(server.fetch("/api/unknown/", "").0, 404);
}

#[test]
fn native_api_reference_keeps_the_previous_schema_and_both_documentation_pages() {
    let server = Server::new();
    let schema = server.json("/openapi.json");
    assert_eq!(schema["openapi"], "3.1.0");
    for path in [
        "/",
        "/api/health",
        "/api/pricing",
        "/api/usage",
        "/api/usage/sessions",
        "/api/routing-simulation",
    ] {
        assert!(
            schema["paths"][path]["get"]["responses"]["200"].is_object(),
            "{path}"
        );
    }
    let params = schema["paths"]["/api/usage"]["get"]["parameters"]
        .as_array()
        .unwrap();
    assert!(
        params
            .iter()
            .any(|p| p["name"] == "view"
                && p["schema"]["enum"] == json!(["full", "summary", "bill"]))
    );
    for (url, ui) in [("/docs", "SwaggerUIBundle"), ("/redoc", "redoc")] {
        let (status, headers, body) = server.fetch(url, "");
        assert_eq!(status, 200);
        assert!(headers.contains("content-type: text/html"));
        assert!(body.contains(ui) && body.contains("/openapi.json"));
    }
}

#[cfg(any(target_os = "macos", target_os = "linux"))]
#[test]
fn warm_bill_repopulates_model_discovery_before_a_price_update() {
    let first = Server::new();
    let _db = first.seed();
    let root = first.root.path();
    let path = root.join("usage.db");
    let bill = "/api/usage?time_range=month&view=bill";
    let base = first.json(bill);
    let second = Server::with_env(&[
        ("AI_USAGE_DB_PATH", path.to_str().unwrap()),
        ("XDG_CACHE_HOME", root.join(".cache").to_str().unwrap()),
    ]);
    assert_eq!(second.json(bill)["summary"], base["summary"]);
    write_rate(&first, 9.);
    let updated = second.json("/api/pricing");
    assert_eq!(updated["gpt-5.5"]["uncached_input"], 9.);
    assert_ne!(
        second.json(bill)["summary"]["cost_cached_usd"],
        base["summary"]["cost_cached_usd"]
    );
}
