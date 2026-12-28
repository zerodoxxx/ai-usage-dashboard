//! Read only documented usage fields from AGY's private protobuf layout.
//! A malformed optional duration or step link never discards valid usage.
use super::*;
use rusqlite::{OpenFlags, types::ValueRef};

#[derive(Clone, Copy)]
enum Wire<'a> {
    Int(u64),
    Msg(&'a [u8]),
    Fixed,
}
struct Fields<'a>(Vec<(u64, Wire<'a>)>);

fn var(buf: &mut &[u8]) -> Option<u64> {
    let mut value = 0;
    for shift in (0..64).step_by(7) {
        let (&b, rest) = buf.split_first()?;
        *buf = rest;
        if shift == 63 && b > 1 {
            return None;
        }
        value |= u64::from(b & 127) << shift;
        if b < 128 {
            return Some(value);
        }
    }
    None
}

impl<'a> Fields<'a> {
    fn read(mut buf: &'a [u8]) -> Option<Self> {
        let mut out = vec![];
        while !buf.is_empty() {
            let tag = var(&mut buf)?;
            if tag < 8 {
                return None;
            }
            let value = match tag & 7 {
                0 => Wire::Int(var(&mut buf)?),
                2 => {
                    let len = usize::try_from(var(&mut buf)?).ok()?;
                    let (part, rest) = buf.split_at_checked(len)?;
                    buf = rest;
                    Wire::Msg(part)
                }
                ty @ (1 | 5) => {
                    buf = buf.get(if ty == 1 { 8.. } else { 4.. })?;
                    Wire::Fixed
                }
                _ => return None,
            };
            out.push((tag >> 3, value));
        }
        Some(Self(out))
    }
    fn values(&self, k: u64) -> impl Iterator<Item = Wire<'a>> + '_ {
        self.0.iter().filter(move |(n, _)| *n == k).map(|(_, v)| *v)
    }
    // Outer None means invalid wire type; default only when absent.
    fn int(&self, k: u64) -> Option<u64> {
        self.values(k).try_fold(0, |_, v| match v {
            Wire::Int(n) => Some(n),
            _ => None,
        })
    }
    fn msg(&self, k: u64) -> Option<Option<&'a [u8]>> {
        self.values(k).try_fold(None, |_, v| match v {
            Wire::Msg(b) => Some(Some(b)),
            _ => None,
        })
    }
    fn tokens(&self, k: u64) -> Option<i64> {
        let n = self.int(k)?;
        (n <= MAX as u64).then_some(n as i64)
    }
    fn pair(&self, steps: &HashMap<i64, Option<Time>>) -> Option<i64> {
        let mut lowest = None;
        let mut consider = |n: u64| {
            if let Ok(i) = i64::try_from(n)
                && steps.contains_key(&i)
            {
                lowest = Some(lowest.map_or(i, |before: i64| before.min(i)));
            }
        };
        for v in self.values(2) {
            match v {
                Wire::Int(n) => consider(n),
                Wire::Msg(mut bytes) => {
                    while !bytes.is_empty() {
                        consider(var(&mut bytes)?)
                    }
                }
                _ => return None,
            }
        }
        lowest
    }
}
fn stamp(bytes: &[u8]) -> Option<Time> {
    let inner = Fields::read(Fields::read(bytes)?.msg(1)??)?;
    inner.values(1).next()?;
    let nano = inner.int(2)?;
    if nano >= 1_000_000_000 {
        return None;
    }
    let t = DateTime::from_timestamp(inner.int(1)?.try_into().ok()?, (nano as u32 / 1000) * 1000)?;
    (t.year() <= 9999).then(|| t.with_timezone(&chrono_tz::UTC))
}
fn duration(bytes: &[u8]) -> Option<u128> {
    let f = Fields::read(bytes)?;
    let (s, n) = (f.int(1)?, f.int(2)?);
    (s <= 315_576_000_000 && n < 1_000_000_000)
        .then(|| u128::from(s) * 1_000_000_000 + u128::from(n))
}
fn timing(top: &Fields, m: &Fields, output: i64) -> Option<Value> {
    if !top.msg(5)?.unwrap_or_default().is_empty() || m.int(14)? != 0 || m.values(17).count() > 1 {
        return None;
    }
    m.msg(17)?;
    let first = duration(m.msg(11)??)?;
    let mut v = json!({});
    if first > 0 {
        v["ttft_seconds"] = json!(first as f64 / 1e9);
        v["ttft_kind"] = json!("recorded")
    }
    if let Some(stream) = m.msg(12).flatten().and_then(duration)
        && first + stream > 0
    {
        v["tps_duration_seconds"] = json!((first + stream) as f64 / 1e9);
        v["tps_output_tokens"] = json!(output);
        v["tps_trustworthy"] = json!(true)
    }
    Some(v)
}
fn decode(
    data: &[u8],
    idx: i64,
    steps: &HashMap<i64, Option<Time>>,
    seen: &mut HashSet<i64>,
) -> Option<Option<Call>> {
    let top = Fields::read(data)?;
    let m = Fields::read(top.msg(1)?.unwrap_or_default())?;
    let Some(raw) = m.msg(4)? else {
        return Some(None);
    };
    let u = Fields::read(raw)?;
    let mut tokens = Tokens {
        uncached: u.tokens(2)?,
        cached: u.tokens(5)?,
        output: u.tokens(3)?,
        ..Tokens::default()
    };
    tokens.reasoning = u.tokens(9)?.min(tokens.output);
    if tokens.total() == 0 {
        return Some(None);
    }
    let model = m
        .msg(19)
        .flatten()
        .filter(|b| {
            !b.is_empty()
                && b.len() <= 80
                && b[0].is_ascii_alphanumeric()
                && b.iter()
                    .all(|c| c.is_ascii_alphanumeric() || b"._:/-".contains(c))
        })
        .and_then(|b| std::str::from_utf8(b).ok())
        .unwrap_or_default();
    let paired = top.pair(steps);
    let step = paired
        .filter(|i| !seen.contains(i))
        .or_else(|| BASE.checked_add(idx))?;
    seen.insert(step);
    let at = paired.and_then(|i| steps[&i]);
    let metadata = if model.is_empty() {
        None
    } else {
        timing(&top, &m, tokens.output)
    };
    Some(Some(Call {
        id: step.to_string(),
        model: model.to_owned(),
        at,
        tokens,
        metadata: metadata.unwrap_or_else(|| json!({})),
        ..Call::default()
    }))
}

fn read_once(path: &Path) -> rusqlite::Result<Option<Vec<Call>>> {
    // Immutable avoids creating sidecars. Never use it to read a live WAL.
    let wal = match fs::metadata(sidecar(path, "-wal")) {
        Ok(m) => m.len() > 0,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => false,
        _ => return Ok(None),
    };
    if wal && !sidecar(path, "-shm").is_file() {
        return Ok(None);
    }
    let db = if wal {
        Connection::open_with_flags(path, OpenFlags::SQLITE_OPEN_READ_ONLY)?
    } else {
        let mut uri = "file:".to_owned();
        use std::fmt::Write;
        for &c in path.as_os_str().as_encoded_bytes() {
            if c.is_ascii_alphanumeric() || b"/-._~".contains(&c) {
                uri.push(c as char)
            } else {
                write!(uri, "%{c:02X}").unwrap()
            }
        }
        uri.push_str("?immutable=1");
        Connection::open_with_flags(
            uri,
            OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_URI,
        )?
    };
    db.busy_timeout(Duration::from_millis(250))?;
    db.execute_batch("BEGIN")?;
    let mut steps = HashMap::new();
    let mut query = db.prepare("SELECT idx,metadata FROM steps WHERE step_type=15")?;
    let mut rows = query.query([])?;
    while let Some(row) = rows.next()? {
        if let ValueRef::Integer(i) = row.get_ref(0)? {
            steps.insert(i, row.get_ref(1)?.as_blob().ok().and_then(stamp));
        }
    }
    let mut query = db.prepare("SELECT idx,data FROM gen_metadata ORDER BY idx")?;
    let mut rows = query.query([])?;
    let (mut bad, mut total) = (0u64, 0u64);
    let mut calls = vec![];
    let mut seen = HashSet::new();
    while let Some(row) = rows.next()? {
        let data = row.get_ref(1)?;
        if matches!(data, ValueRef::Null | ValueRef::Blob([])) {
            continue;
        }
        total += 1;
        let call = match (row.get_ref(0)?, data) {
            (ValueRef::Integer(i), ValueRef::Blob(b)) => decode(b, i, &steps, &mut seen),
            _ => None,
        };
        match call {
            None => bad += 1,
            Some(Some(c)) => calls.push(c),
            _ => {}
        }
    }
    if bad > 0 {
        eprintln!("Antigravity: {bad} of {total} non-empty rows did not decode.")
    }
    Ok((bad * 20 <= total).then_some(calls))
}
pub(super) fn read(path: &Path) -> Option<Vec<Call>> {
    let path = fs::canonicalize(path).ok()?;
    if !path.is_file() {
        return None;
    }
    match read_once(&path) {
        Ok(result) => result,
        Err(rusqlite::Error::SqliteFailure(error, _))
            if matches!(
                error.code,
                rusqlite::ErrorCode::DatabaseBusy
                    | rusqlite::ErrorCode::DatabaseLocked
                    | rusqlite::ErrorCode::DatabaseCorrupt
                    | rusqlite::ErrorCode::NotADatabase
            ) =>
        {
            std::thread::sleep(Duration::from_millis(50));
            read_once(&path).ok().flatten()
        }
        _ => None,
    }
}
