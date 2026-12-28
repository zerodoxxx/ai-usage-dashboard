//! A single, short-lived analytics process owns the large allocations from SQLite scans.
//! Its only connection is a pair of anonymous pipes. Closing stdin also shuts it down
//! if the launcher stops the parent while the worker is still warm.
use crate::{
    aa,
    cache::{Body, Revision},
    groups, period,
    pricing::Catalog,
    routing, store,
    types::{Params, Time},
    views::{self, Query},
};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::{
    env,
    io::{self, BufRead, BufReader, BufWriter, Write},
    process::{Child, ChildStdin, ChildStdout, Command, Stdio},
    sync::{Arc, Mutex},
    time::{Duration, Instant},
};

const IDLE: Duration = Duration::from_secs(4);

#[derive(Serialize, Deserialize)]
pub enum Action {
    Usage,
    Page(Params),
    Simulation(Params),
}
#[derive(Serialize, Deserialize)]
struct Request {
    query: Query,
    action: Action,
    benchmark: Option<aa::Catalog>,
    micros: i64,
}
#[derive(Serialize, Deserialize, Debug)]
pub enum Error {
    Invalid(String),
    Internal(String),
}
impl From<io::Error> for Error {
    fn from(e: io::Error) -> Self {
        Self::Internal(e.to_string())
    }
}
#[derive(Serialize, Deserialize)]
struct Meta {
    observed: Vec<(String, String)>,
    cacheable: bool,
    bill: Option<Value>,
}
pub struct Reply {
    pub observed: Vec<(String, String)>,
    pub body: Body,
    pub bill: Option<Body>,
    pub cacheable: bool,
}

fn send(out: &mut impl Write, value: &impl Serialize) -> io::Result<()> {
    serde_json::to_writer(&mut *out, value)?;
    out.write_all(b"\n")?;
    out.flush()
}
fn line(input: &mut impl BufRead) -> io::Result<Vec<u8>> {
    let mut bytes = Vec::new();
    input.read_until(b'\n', &mut bytes)?;
    if bytes.pop() != Some(b'\n') {
        return Err(io::ErrorKind::UnexpectedEof.into());
    }
    Ok(bytes)
}

struct Process {
    child: Child,
    input: BufWriter<ChildStdin>,
    output: BufReader<ChildStdout>,
    prices: Catalog,
    last: Instant,
}
impl Drop for Process {
    fn drop(&mut self) {
        // Only a read-only worker can be stopped here. Hooks and the importer run independently.
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}
impl Process {
    fn start(prices: &Catalog) -> io::Result<Self> {
        let mut child = Command::new(env::current_exe()?)
            .arg("__analytics")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()?;
        let mut process = Self {
            input: BufWriter::new(child.stdin.take().unwrap()),
            output: BufReader::with_capacity(65536, child.stdout.take().unwrap()),
            child,
            prices: prices.clone(),
            last: Instant::now(),
        };
        send(&mut process.input, prices)?;
        Ok(process)
    }
    fn request(&mut self, req: &Request) -> io::Result<Result<Reply, Error>> {
        send(&mut self.input, req)?;
        let header: Result<Meta, Error> = serde_json::from_slice(&line(&mut self.output)?)?;
        let meta = match header {
            Ok(meta) => meta,
            Err(e) => return Ok(Err(e)),
        };
        let body = Body::from_bytes(line(&mut self.output)?);
        Ok(Ok(Reply {
            observed: meta.observed,
            body,
            bill: meta.bill.as_ref().map(Body::new),
            cacheable: meta.cacheable,
        }))
    }
}

#[derive(Default, Clone)]
pub struct Worker(Arc<Mutex<Option<Process>>>);
impl Worker {
    pub fn compute(
        &self,
        q: &Query,
        action: Action,
        now: Time,
        prices: &Catalog,
    ) -> Result<Reply, Error> {
        let mut guard = self.0.lock().unwrap();
        // This method runs on the parent's blocking pool. The catalog's refresh
        // and retry state must outlive an idle analytics subprocess.
        let benchmark = match &action {
            Action::Simulation(params) => routing::benchmark(params),
            _ => None,
        };
        let req = Request {
            query: q.clone(),
            action,
            benchmark,
            micros: now.timestamp_micros(),
        };
        if guard
            .as_ref()
            .is_none_or(|p| !p.prices.same_catalog(prices))
        {
            let start_timer = guard.is_none();
            *guard = Some(Process::start(prices)?);
            if start_timer {
                let worker = self.clone();
                tokio::spawn(async move {
                    worker.expire().await;
                });
            }
        }
        let process = guard.as_mut().unwrap();
        let response = process.request(&req);
        process.last = Instant::now();
        if response.is_err() {
            *guard = None;
        }
        response?
    }
    async fn expire(self) {
        let mut remaining = IDLE;
        loop {
            tokio::time::sleep(remaining).await;
            if let Ok(mut guard) = self.0.try_lock() {
                let Some(process) = guard.as_ref() else {
                    return;
                };
                remaining = IDLE.saturating_sub(process.last.elapsed());
                if remaining.is_zero() {
                    let old = guard.take();
                    tokio::task::spawn_blocking(move || drop(old));
                    return;
                }
            } else {
                remaining = IDLE;
            }
        }
    }
}

// Only packed session headers for the two common filter windows survive between
// requests in a burst. Never keep the call history or cache across DB revisions.
#[derive(Default)]
struct Pages {
    revision: Option<Revision>,
    month: Option<groups::PackedRows>,
    all: Option<groups::PackedRows>,
}
impl Pages {
    fn slot(&mut self, q: &Query, revision: Revision) -> Option<&mut Option<groups::PackedRows>> {
        if self.revision.as_ref() != Some(&revision) {
            *self = Self {
                revision: Some(revision),
                ..Self::default()
            };
        }
        if q.tool != "all" || q.start.is_some() || q.end.is_some() {
            return None;
        }
        match q.range.as_str() {
            "month" => Some(&mut self.month),
            "all" => Some(&mut self.all),
            _ => None,
        }
    }
    fn dispatch(&mut self, req: Request, prices: &Catalog) -> Result<(Meta, Value), Error> {
        let q = req.query;
        let now = chrono::DateTime::from_timestamp_micros(req.micros)
            .ok_or_else(|| Error::Invalid("Invalid timestamp".into()))?
            .with_timezone(&period::timezone());
        let window = q.window(now).map_err(Error::Invalid)?;
        let db = store::db_path();
        let slot = self.slot(&q, Revision::current(&db, now));
        let mut bill = None;
        let result = match req.action {
            Action::Usage => {
                let details = if q.view == "bill" {
                    q.details()
                } else {
                    q.clone()
                };
                let result = views::usage(&db, prices, &details, now, &window, slot)
                    .map_err(Error::Internal)?;
                if q.view == "bill" {
                    bill = Some(views::bill(&result));
                }
                result
            }
            Action::Simulation(params) => {
                let sessions = if store::health(&db)["readable"] == true {
                    store::load(&db, &q.tool, &window, prices).map_err(Error::Internal)?
                } else {
                    vec![]
                };
                routing::query_with_benchmark(&params, &sessions, prices, req.benchmark)
                    .map_err(Error::Invalid)?
            }
            Action::Page(mut params) => {
                params.insert("tool".into(), q.tool.clone());
                params.insert("time_range".into(), q.range);
                params.insert("timezone".into(), now.timezone().name().into());
                if let Some(packed) = slot.as_deref().and_then(Option::as_ref) {
                    packed.page(&db, &params).map_err(Error::Invalid)?
                } else {
                    let rows = if store::health(&db)["readable"] == true {
                        let rows = store::load_rows(&db, &q.tool, &window, prices)
                            .map_err(Error::Internal)?;
                        if let Some(cache) = slot {
                            *cache = groups::PackedRows::new(rows.iter());
                        }
                        rows
                    } else {
                        vec![]
                    };
                    groups::page(&rows.iter().collect::<Vec<_>>(), &db, &params)
                        .map_err(Error::Invalid)?
                }
            }
        };
        let meta = Meta {
            cacheable: result["store"]["readable"] == true,
            observed: prices.observed(),
            bill,
        };
        Ok((meta, result))
    }
}
pub fn run() -> Result<(), String> {
    let mut reader = io::stdin().lock();
    let mut output = BufWriter::with_capacity(65536, io::stdout().lock());
    let mut pages = Pages::default();
    let prices: Catalog = serde_json::from_slice(&line(&mut reader).map_err(|e| e.to_string())?)
        .map_err(|e| e.to_string())?;
    while !reader.fill_buf().map_err(|e| e.to_string())?.is_empty() {
        let request = serde_json::from_slice(&line(&mut reader).map_err(|e| e.to_string())?)
            .map_err(|e| e.to_string())?;
        match pages.dispatch(request, &prices) {
            Ok((meta, value)) => {
                send(&mut output, &Ok::<_, Error>(meta)).and_then(|_| send(&mut output, &value))
            }
            Err(error) => send(&mut output, &Err::<Meta, _>(error)),
        }
        .map_err(|e| e.to_string())?;
    }
    Ok(())
}
