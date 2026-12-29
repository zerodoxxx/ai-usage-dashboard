use super::*;
use crate::{views, worker::Reply};
use chrono::TimeZone;
use rusqlite::Connection;

fn dashboard() -> (tempfile::TempDir, App, Connection, Query) {
    let dir = tempfile::tempdir().unwrap();
    let mut app = Dashboard::new();
    Arc::get_mut(&mut app).unwrap().db = dir.path().join("private.db");
    *app.last_refresh.lock().unwrap() = Some(Instant::now());
    let db = Connection::open(&app.db).unwrap();
    db.execute_batch("PRAGMA journal_mode=WAL;
        CREATE TABLE sessions(session_id TEXT, timestamp TEXT, model TEXT, input_tokens INTEGER, call_count INTEGER);
        INSERT INTO sessions VALUES ('s','2020-01-01','gemini-2.5-pro',100,1);").unwrap();
    let q = Query::parse(&Params::from([("time_range".into(), "all".into())]), false).unwrap();
    (dir, app, db, q)
}

#[test]
fn today_cannot_reuse_yesterday_across_local_midnight() {
    let (_dir, app, _db, mut query) = dashboard();
    query.range = "today".into();
    let before = chrono_tz::Asia::Kolkata
        .with_ymd_and_hms(2026, 12, 9, 23, 59, 59)
        .unwrap();
    let at = |delta| Revision::current(&app.db, before + chrono::Duration::seconds(delta));
    let mut cache = app.cache.lock().unwrap();
    cache.put(query.clone(), at(0), Body::new(&json!("yesterday")), false);
    assert!(cache.get(&query, &at(1), true).is_none());
}

#[tokio::test]
async fn a_busy_worker_queues_one_refresh_per_view() {
    let (_dir, app, db, q) = dashboard();
    let busy = app.worker.lock().await;
    let start = Revision::current(&app.db, now());
    let put = |rev| {
        app.cache
            .lock()
            .unwrap()
            .put(q.clone(), rev, Body::new(&json!(100)), false)
    };
    put(start.clone());
    db.execute_batch("UPDATE sessions SET input_tokens=101;")
        .unwrap();
    let rev = Revision::current(&app.db, now());
    assert_ne!(start, rev);
    let needs_refresh = || app.cache.lock().unwrap().get(&q, &rev, true).unwrap().1;
    assert_eq!(app.response(q.clone(), true).await.unwrap().bytes, "100");
    assert!(
        !needs_refresh(),
        "repeat poll requested a duplicate refresh"
    );
    // Give the queued request its turn. Another foreground request has already
    // published the new revision, so it will finish without launching a child.
    tokio::task::yield_now().await;
    put(rev.clone());
    drop(busy);
    let _drained = app.worker.lock().await;
    put(start);
    assert!(needs_refresh(), "worker never released the refresh slot");
}

#[test]
fn conflicting_wal_updates_advance_stale_polls_and_keep_fresh_reads_cold() {
    let (_dir, app, db, q) = dashboard();
    let prices = Catalog::bundled();
    let latest = app
        .rebuild_with(&q, |current| {
            let data = views::usage(
                &app.db,
                &prices,
                &q,
                current,
                &q.window(current).unwrap(),
                None,
                &mut None,
            )
            .unwrap();
            db.execute_batch("UPDATE sessions SET input_tokens=input_tokens+1;")
                .unwrap();
            Ok(Reply {
                observed: prices.observed(),
                body: Body::new(&data),
                cacheable: data["store"]["readable"] == true,
            })
        })
        .unwrap();
    let rev = Revision::current(&app.db, now());
    let mut cache = app.cache.lock().unwrap();
    assert_eq!(
        serde_json::from_slice::<Value>(&latest.bytes).unwrap()["summary"]["total_tokens"],
        102
    );
    assert!(cache.get(&q, &rev, false).is_none());
    let (poll, refresh) = cache.get(&q, &rev, true).expect("last successful snapshot");
    assert_eq!(poll.bytes, latest.bytes);
    assert!(refresh);
}

#[test]
fn large_cached_views_support_automatic_polls_even_after_an_oversize_replacement() {
    let (_dir, app, db, query) = dashboard();
    let rev = Revision::current(&app.db, now());
    let mut cache = app.cache.lock().unwrap();
    let body = |size| Body {
        bytes: Bytes::from(vec![0; size]),
        etag: format!("\"{size}\""),
    };
    let large = body(5 * 1024 * 1024);
    cache.put(query.clone(), rev.clone(), large.clone(), false);
    assert_eq!(
        cache
            .get(&query, &rev, false)
            .expect("cache a large view")
            .0
            .etag,
        large.etag
    );
    db.execute_batch("UPDATE sessions SET input_tokens=101;")
        .unwrap();
    let next = Revision::current(&app.db, now());
    cache.put(
        query.clone(),
        next.clone(),
        body(64 * 1024 * 1024 + 1),
        false,
    );
    assert!(cache.get(&query, &next, false).is_none());
    let (stale, refresh) = cache.get(&query, &next, true).expect("keep prior view");
    assert_eq!(stale.etag, large.etag);
    assert!(refresh);
}
