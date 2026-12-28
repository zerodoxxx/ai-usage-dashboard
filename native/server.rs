//! Loopback server. Only cold reads and explicit requests wake a database worker.
use crate::{
    agy,
    cache::{self, Body, Cache, Revision},
    period,
    pricing::{self, Catalog},
    routing, store,
    types::*,
    views::Query,
    worker::{Action, Error, Worker},
};
use axum::{
    Json, Router,
    body::Bytes,
    extract::{Path, Query as Search, State},
    http::{HeaderMap, StatusCode, header},
    middleware::{self, Next},
    response::{Html, IntoResponse, Response},
    routing::get,
};
use chrono::Utc;
use serde_json::{Value, json};
use std::{
    env,
    path::PathBuf,
    process::Command,
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};

pub use crate::worker::run as analytics_worker;
fn process_error(error: Error) -> Failure {
    match error {
        Error::Invalid(e) => invalid(e),
        Error::Internal(e) => internal(e),
    }
}

type Failure = (StatusCode, Json<Value>);
type Api<T> = Result<T, Failure>;
fn invalid(message: String) -> Failure {
    (StatusCode::BAD_REQUEST, Json(json!({"detail":message})))
}
fn bad_field(field: &str) -> Failure {
    (
        StatusCode::UNPROCESSABLE_ENTITY,
        Json(
            json!({"detail":[{"loc":["query",field],"msg":"Invalid query parameter","type":"value_error"}]}),
        ),
    )
}
fn internal(e: impl std::fmt::Display) -> Failure {
    eprintln!("Dashboard request failed: {e}");
    (
        StatusCode::INTERNAL_SERVER_ERROR,
        Json(json!({"detail":"Could not load dashboard data."})),
    )
}
fn boolean(p: &mut Params, key: &str) -> Api<bool> {
    let Some(raw) = p.get_mut(key) else {
        return Ok(false);
    };
    let b = match raw.to_ascii_lowercase().as_str() {
        "true" | "yes" | "t" | "on" | "y" | "1" => true,
        "false" | "no" | "f" | "off" | "n" | "0" => false,
        _ => return Err(bad_field(key)),
    };
    *raw = b.to_string();
    Ok(b)
}
fn choice(p: &Params, key: &str, allowed: &[&str]) -> Api<()> {
    if p.get(key).is_some_and(|s| !allowed.contains(&s.as_str())) {
        return Err(bad_field(key));
    }
    Ok(())
}
fn number(p: &Params, key: &str, min: usize, max: usize) -> Api<()> {
    if p.get(key)
        .is_some_and(|s| s.parse::<usize>().map_or(true, |n| n < min || n > max))
    {
        return Err(bad_field(key));
    }
    Ok(())
}
fn enabled(key: &str) -> bool {
    env::var(key).as_deref() != Ok("0")
}
fn now() -> Time {
    #[cfg(feature = "benchmark-clock")]
    if let Ok(s) = env::var("AI_USAGE_BENCHMARK_NOW") {
        return chrono::DateTime::parse_from_rfc3339(&s)
            .expect("valid benchmark clock")
            .with_timezone(&period::timezone());
    }
    Utc::now().with_timezone(&period::timezone())
}

type App = Arc<Dashboard>;
struct Dashboard {
    db: PathBuf,
    cache: Mutex<Cache>,
    // Serialize expensive rebuilds, including concurrent requests for the same view.
    worker: Arc<tokio::sync::Mutex<()>>,
    analytics: Worker,
    rate_state: Mutex<Option<(Option<cache::FileStamp>, u64, Catalog)>>,
    last_refresh: Mutex<Option<Instant>>,
}
impl Dashboard {
    fn new() -> App {
        Arc::new(Self {
            db: store::db_path(),
            cache: Mutex::default(),
            worker: Arc::new(tokio::sync::Mutex::new(())),
            analytics: Worker::default(),
            rate_state: Mutex::default(),
            last_refresh: Mutex::default(),
        })
    }
    fn prices(&self) -> Catalog {
        let file = cache::stamp(&pricing::cache_path());
        let generation = pricing::generation();
        let mut guard = self.rate_state.lock().unwrap();
        if let Some((stamp, loaded, prices)) = &*guard
            && *stamp == file
            && *loaded == generation
        {
            return prices.clone();
        }
        let prices = Catalog::load();
        *guard = Some((file, generation, prices.clone()));
        prices
    }
    fn refresh(self: &Arc<Self>) {
        if env::var("AI_USAGE_OFFLINE").as_deref() == Ok("1") {
            return;
        }
        let mut last = self.last_refresh.lock().unwrap();
        if last.is_some_and(|t| t.elapsed() < Duration::from_secs(300)) {
            return;
        }
        *last = Some(Instant::now());
        let app = self.clone();
        tokio::task::spawn_blocking(move || {
            if pricing::refresh().is_err() {
                *app.rate_state.lock().unwrap() = None;
            }
        });
    }
    fn rebuild(&self, q: &Query) -> Api<Body> {
        for attempt in 0..3 {
            let current = now();
            let revision = Revision::current(&self.db, current);
            if let Some((cached, _)) = self.cache.lock().unwrap().get(q, &revision, false) {
                return Ok(cached);
            }
            q.window(current).map_err(invalid)?;
            let reply = self
                .analytics
                .compute(q, Action::Usage, current, &self.prices())
                .map_err(process_error)?;
            let result = reply.bill.unwrap_or_else(|| reply.body.clone());
            if revision != Revision::current(&self.db, now()) {
                if attempt < 2 {
                    continue;
                }
                // A pinned read is consistent on its own, but no longer current for the cache.
                return Ok(result);
            }
            if reply.cacheable {
                let mut cache = self.cache.lock().unwrap();
                if q.view == "bill" {
                    cache.put(q.details(), revision.clone(), reply.body);
                    cache.put(q.clone(), revision, result.clone())
                } else {
                    cache.put(q.clone(), revision, reply.body);
                }
            }
            return Ok(result);
        }
        unreachable!()
    }
    async fn response(self: &Arc<Self>, q: Query, stale: bool) -> Api<Body> {
        self.refresh();
        let revision = Revision::current(&self.db, now());
        let hit = self.cache.lock().unwrap().get(&q, &revision, stale);
        let app = self.clone();
        if let Some((body, refresh)) = hit {
            if refresh && let Ok(permit) = self.worker.clone().try_lock_owned() {
                tokio::task::spawn_blocking(move || {
                    let _permit = permit;
                    if app.rebuild(&q).is_err() {
                        app.cache.lock().unwrap().failure(&q)
                    }
                });
            }
            return Ok(body);
        }
        let permit = self.worker.clone().lock_owned().await;
        tokio::task::spawn_blocking(move || {
            let _permit = permit;
            app.rebuild(&q)
        })
        .await
        .map_err(internal)?
    }
}
async fn usage(
    State(app): State<App>,
    Search(mut p): Search<Params>,
    headers: HeaderMap,
) -> Api<Response> {
    choice(&p, "view", &["bill", "summary", "full"])?;
    let stale = boolean(&mut p, "allow_stale")?;
    boolean(&mut p, "include_cost_breakdown")?;
    boolean(&mut p, "include_window_bounds")?;
    let q = Query::parse(&p, enabled("AI_USAGE_STAGED")).map_err(invalid)?;
    let body = app.response(q, stale).await?;
    let validator = [(header::ETAG, body.etag.clone())];
    if headers
        .get(header::IF_NONE_MATCH)
        .and_then(|v| v.to_str().ok())
        .is_some_and(|h| body.matches(h))
    {
        return Ok((StatusCode::NOT_MODIFIED, validator).into_response());
    }
    Ok((
        validator,
        [(header::CONTENT_TYPE, "application/json")],
        body.bytes,
    )
        .into_response())
}
async fn secondary(app: App, mut p: Params, simulation: bool) -> Api<Response> {
    if simulation {
        choice(&p, "role", &["driver", "subagent", "all"])?;
        for key in ["source_effort", "destination_effort"] {
            choice(
                &p,
                key,
                &["low", "medium", "high", "xhigh", "max", "non-reasoning"],
            )?;
        }
        number(&p, "frontiercode_weight", 0, 100)?;
        let capability = boolean(&mut p, "capability")?;
        routing::validate(&p).map_err(invalid)?;
        if !capability {
            app.refresh()
        }
    } else {
        number(&p, "offset", 0, usize::MAX)?;
        number(&p, "limit", 1, 100)?;
        boolean(&mut p, "grouped")?;
        boolean(&mut p, "include_children")?;
        app.refresh()
    }
    let permit = app.worker.clone().lock_owned().await;
    tokio::task::spawn_blocking(move || {
        let _permit = permit;
        let current = now();
        let q = Query::parse(&p, false).map_err(invalid)?;
        q.window(current).map_err(invalid)?;
        let action = if simulation {
            Action::Simulation(p)
        } else {
            Action::Page(p)
        };
        let reply = app
            .analytics
            .compute(&q, action, current, &app.prices())
            .map_err(process_error)?;
        Ok((
            [(header::CONTENT_TYPE, "application/json")],
            reply.body.bytes,
        )
            .into_response())
    })
    .await
    .map_err(internal)?
}

const ASSETS: &[(&str, &[u8])] = include!(concat!(env!("OUT_DIR"), "/assets.rs"));
async fn asset(Path(name): Path<String>) -> Response {
    let Some((url, data)) = ASSETS
        .iter()
        .find(|(url, _)| url.strip_prefix("/static/") == Some(&name))
    else {
        return StatusCode::NOT_FOUND.into_response();
    };
    let mime = if url.ends_with(".css") {
        "text/css; charset=utf-8"
    } else {
        "text/javascript; charset=utf-8"
    };
    ([(header::CONTENT_TYPE, mime)], Bytes::from_static(data)).into_response()
}
fn routes(app: App) -> Router {
    Router::new()
        .route(
            "/",
            get(|| async { Html(include_str!(concat!(env!("OUT_DIR"), "/index.html"))) }),
        )
        .route("/static/{*name}", get(asset))
        .route(
            "/api/health",
            get(|| async {
                Json(json!({"status":"ok","timestamp":now().with_timezone(&Utc).to_rfc3339()}))
            }),
        )
        .route(
            "/api/pricing",
            get(|State(app): State<App>| async move {
                app.refresh();
                tokio::task::spawn_blocking(move || Json(app.prices().payload()))
                    .await
                    .map_err(internal)
            }),
        )
        .route("/api/usage", get(usage))
        .route(
            "/api/usage/sessions",
            get(|State(app): State<App>, Search(p): Search<Params>| secondary(app, p, false)),
        )
        .route(
            "/api/routing-simulation",
            get(|State(app): State<App>, Search(p): Search<Params>| secondary(app, p, true)),
        )
        .with_state(app)
        .layer(middleware::from_fn(
            |request: axum::extract::Request, next: Next| async move {
                let mut response = next.run(request).await;
                let headers = response.headers_mut();
                headers.insert(
                    header::CACHE_CONTROL,
                    "no-store, no-cache, must-revalidate, max-age=0"
                        .parse()
                        .unwrap(),
                );
                headers.insert(header::PRAGMA, "no-cache".parse().unwrap());
                headers.insert(header::EXPIRES, "0".parse().unwrap());
                response
            },
        ))
}

pub async fn run(host: &str, port: u16, open: bool) -> Result<(), String> {
    let listener = tokio::net::TcpListener::bind((host, port))
        .await
        .map_err(|e| e.to_string())?;
    let address = listener.local_addr().map_err(|e| e.to_string())?;
    let app = Dashboard::new();
    if enabled("AI_USAGE_T3_SYNC") {
        tokio::spawn(async {
            loop {
                match tokio::task::spawn_blocking(agy::sync).await {
                    Ok(Ok(_)) => {}
                    _ => eprintln!("Could not sync local Antigravity history."),
                }
                tokio::time::sleep(agy::sync_delay()).await;
            }
        });
    }
    if enabled("AI_USAGE_PREWARM") {
        let handle = app.clone();
        tokio::spawn(async move {
            let args = Params::from([
                ("time_range".into(), "month".into()),
                ("view".into(), "bill".into()),
            ]);
            if let Ok(q) = Query::parse(&args, enabled("AI_USAGE_STAGED")) {
                let _ = handle.response(q, false).await;
            }
        });
    }
    let url = format!("http://{address}");
    println!("{url}");
    if open {
        let _ = Command::new(if cfg!(target_os = "macos") {
            "open"
        } else {
            "xdg-open"
        })
        .arg(url)
        .spawn();
    }
    axum::serve(listener, routes(app))
        .await
        .map_err(|e| e.to_string())
}
