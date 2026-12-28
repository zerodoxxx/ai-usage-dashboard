//! Source revisions and cross-transcript response ownership.
use super::*;
type Rev = [i64; 3];
pub(super) type Sources = BTreeMap<String, Rev>;

fn key(v: &Value) -> Option<&str> {
    let s = v.as_str()?.trim();
    (!s.is_empty()
        && s.len() <= 128
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || b":_-".contains(&b)))
    .then_some(s)
}
fn revision(v: &Value) -> Option<Rev> {
    let get = |k: &str| {
        v.get(format!("capture_{k}"))
            .or_else(|| v.get(k))?
            .as_i64()
            .filter(|n| *n >= 0)
    };
    Some([get("mtime_ns")?, get("ctime_ns")?, get("size")?])
}
pub(super) fn manifest(v: &Value) -> Sources {
    let mut result = Sources::new();
    match &v["capture_sources"] {
        Value::Object(o) => {
            for (k, r) in o {
                if let (Some(k), Some(r)) = (key(&Value::String(k.clone())), revision(r)) {
                    result.insert(k.into(), r);
                }
            }
        }
        Value::Array(a) => {
            for item in a {
                if let (Some(k), Some(r)) = (key(&item["capture_source_hash"]), revision(item)) {
                    result.insert(k.into(), r);
                }
            }
        }
        _ => {}
    }
    if result.is_empty()
        && let (Some(k), Some(r)) = (key(&v["capture_source_hash"]), revision(v))
    {
        result.insert(k.into(), r);
    }
    result
}
fn revisions(v: &mut Value, sources: &Sources, merged: bool) {
    if sources.is_empty() {
        // Never allow malformed nested fields to bypass the metadata allowlist.
        v.as_object_mut().unwrap().remove("capture_sources");
        return;
    }
    let mut payload = json!({});
    for (k, [m, c, s]) in sources {
        payload[k] = json!({"capture_mtime_ns":m,"capture_ctime_ns":c,"capture_size":s});
    }
    if sources.len() == 1 {
        let k = sources.keys().next().unwrap();
        v["capture_source_hash"] = json!(k);
        v.as_object_mut()
            .unwrap()
            .extend(payload[k].as_object().unwrap().clone());
    } else {
        if merged || v["capture_quality"].is_null() {
            v["capture_quality"] = "merged-fragments".into();
        }
        if merged {
            let joined = sources.keys().cloned().collect::<Vec<_>>().join("\n");
            v["capture_source_hash"] = json!(format!("merged:{:x}", Sha256::digest(joined)));
            for name in ["capture_mtime_ns", "capture_ctime_ns", "capture_size"] {
                v.as_object_mut().unwrap().remove(name);
            }
        }
    }
    v["capture_sources"] = payload;
}
fn event_sources(e: &Call) -> BTreeSet<String> {
    e.metadata["capture_source_hashes"]
        .as_array()
        .into_iter()
        .flatten()
        .chain([&e.metadata["capture_source_hash"]])
        .filter_map(key)
        .map(str::to_owned)
        .collect()
}
fn tag(e: &mut Call, sources: &BTreeSet<String>) {
    let m = e.metadata.as_object_mut().unwrap();
    if sources.is_empty() {
        m.remove("capture_source_hashes");
        m.remove("capture_source_hash");
    } else {
        if !m
            .get("capture_source_hash")
            .and_then(key)
            .is_some_and(|k| sources.contains(k))
        {
            m.insert(
                "capture_source_hash".into(),
                json!(sources.first().unwrap()),
            );
        }
        m.insert("capture_source_hashes".into(), json!(sources));
    }
}
fn rank(e: &Call, sources: &Sources) -> Option<Rev> {
    key(&e.metadata["capture_source_hash"])
        .and_then(|k| sources.get(k))
        .copied()
        .or_else(|| {
            event_sources(e)
                .iter()
                .filter_map(|k| sources.get(k))
                .max()
                .copied()
        })
}
pub(super) fn identity(e: &Call) -> Option<&str> {
    [
        Some(e.id.as_str()),
        e.metadata["message_id"].as_str(),
        e.metadata["request_id"].as_str(),
    ]
    .into_iter()
    .flatten()
    .find(|s| !s.is_empty())
}
// Existing calls precede the incoming fragment. Track whether any stored
// value survives, including ties where the new observation supersedes it.
fn deduplicate(events: Vec<Call>, revs: &Sources, stored_count: usize) -> (Vec<Call>, bool) {
    let mut pos = HashMap::<String, usize>::new();
    let mut out: Vec<Call> = vec![];
    let mut retained = Vec::with_capacity(stored_count);
    for (index, mut e) in events.into_iter().enumerate() {
        let mut sources = event_sources(&e);
        if let Some(id) = identity(&e) {
            if let Some(&idx) = pos.get(id) {
                let previous = &mut out[idx];
                sources.extend(event_sources(previous));
                if e.at > previous.at
                    || e.at == previous.at
                        && (revs.is_empty() || rank(&e, revs) >= rank(previous, revs))
                {
                    *previous = e;
                    if idx < retained.len() {
                        retained[idx] = index < stored_count;
                    }
                }
                tag(previous, &sources);
                continue;
            }
            pos.insert(id.to_string(), out.len());
        }
        tag(&mut e, &sources);
        if index < stored_count {
            retained.push(true);
        }
        out.push(e);
    }
    (out, retained.into_iter().any(|v| v))
}
// A partial source may have authoritative header totals. Replace those only
// when the event set has changed through reconciliation or deduplication.
fn sum(s: &mut Snapshot, replace_header: bool) {
    let mut t = Tokens::default();
    let mut total: Option<Cost> = None;
    let mut reported = Some(0.);
    for e in &s.events {
        t.uncached += e.tokens.uncached;
        t.cached += e.tokens.cached;
        t.writes += e.tokens.writes;
        t.output += e.tokens.output;
        t.reasoning += e.tokens.reasoning;
        t.w5 += e.tokens.w5;
        t.w1 += e.tokens.w1;
        t.unclassified += e.tokens.unclassified;
        if let Some(cost) = e.cost {
            let combined = total.get_or_insert_with(Cost::default);
            combined.usd += cost.usd;
            combined.baseline += cost.baseline;
            combined.savings += cost.savings;
        }
        reported = reported.zip(e.reported).map(|(a, b)| a + b);
    }
    if replace_header || s.tokens == Tokens::default() {
        s.tokens = t;
    } else if t.writes > s.tokens.writes {
        s.tokens.writes = t.writes;
        s.tokens.w5 = t.w5;
        s.tokens.w1 = t.w1;
    }
    let n = s
        .events
        .iter()
        .map(|event| {
            if event.metadata["synthetic"] == true {
                event.metadata["call_count"].as_i64().unwrap_or(1).max(0)
            } else {
                1
            }
        })
        .sum::<i64>();
    s.calls = if replace_header { n } else { s.calls.max(n) };
    if !s.events.is_empty()
        && (replace_header
            || (s.cost.is_none()
                && s.reported.is_none()
                && s.events
                    .iter()
                    .all(|e| e.cost.is_some() || e.reported.is_some())))
    {
        s.reported = reported;
        s.cost = total.or(s.cost);
    }
}
pub(super) fn prepare(s: &mut Snapshot) {
    if !s.metadata.is_object() {
        s.metadata = json!({});
    }
    let sources = manifest(&s.metadata);
    revisions(&mut s.metadata, &sources, false);
    for event in &mut s.events {
        if !event.metadata.is_object() {
            event.metadata = json!({});
        }
        if sources.len() == 1 && event.metadata["capture_source_hash"].is_null() {
            event.metadata["capture_source_hash"] = json!(sources.keys().next().unwrap());
        }
    }
    let n = s.events.len();
    s.events = deduplicate(std::mem::take(&mut s.events), &Sources::new(), 0).0;
    sum(s, n != s.events.len());
}
fn current(incoming: &Sources, stored: &Sources) -> Sources {
    incoming
        .iter()
        .filter(|(k, v)| stored.get(*k).is_none_or(|r| r <= *v))
        .map(|(k, r)| (k.clone(), *r))
        .collect()
}
pub(super) fn combine(
    mut old: Snapshot,
    incoming: &Snapshot,
    copied: bool,
) -> DbResult<Option<Snapshot>> {
    let mut sources = manifest(&old.metadata);
    let revised = manifest(&incoming.metadata);
    if revised.len() > 1
        && incoming
            .events
            .iter()
            .any(|e| !event_sources(e).iter().any(|k| revised.contains_key(k)))
    {
        return Err("merged events must identify their source transcript".into());
    }
    let accepted = current(&revised, &sources);
    if accepted.is_empty() || copied && accepted.iter().all(|(k, r)| sources.get(k) == Some(r)) {
        return Ok(None);
    }
    let mut events = Vec::new();
    for mut e in old.events {
        let mut keys = event_sources(&e);
        if keys.is_empty() && sources.len() == 1 {
            keys.extend(sources.keys().cloned())
        }
        let known = !keys.is_empty();
        if !copied {
            keys.retain(|k| !accepted.contains_key(k));
        }
        if !known || !keys.is_empty() {
            tag(&mut e, &keys);
            events.push(e);
        }
    }
    let stored_count = events.len();
    for mut e in incoming.events.iter().cloned() {
        let mut keys = event_sources(&e);
        keys.retain(|k| accepted.contains_key(k));
        if !keys.is_empty() {
            tag(&mut e, &keys);
            events.push(e);
        }
    }
    sources.extend(accepted);
    let (merged, retained) = deduplicate(events, &sources, stored_count);
    old.events = merged;
    old.events
        .sort_by(|a, b| (a.at.is_none(), a.at, &a.id).cmp(&(b.at.is_none(), b.at, &b.id)));
    old.metadata
        .as_object_mut()
        .unwrap()
        .extend(incoming.metadata.as_object().unwrap().clone());
    revisions(&mut old.metadata, &sources, true);
    if !incoming.title.is_empty() {
        old.title = incoming.title.clone();
    }
    if !incoming.model.is_empty() {
        old.model = incoming.model.clone();
    }
    old.reasoning_effort = incoming.reasoning_effort.clone().or(old.reasoning_effort);
    old.created_at = old.created_at.or(incoming.created_at);
    let times = old.events.iter().filter_map(|e| e.at);
    old.start_time = times
        .clone()
        .chain(old.start_time)
        .chain(incoming.start_time)
        .min();
    old.end_time = times
        .clone()
        .chain(old.end_time)
        .chain(incoming.end_time)
        .max();
    old.activity_at = times
        .chain(old.activity_at)
        .chain(incoming.activity_at)
        .max();
    let prior = old.calls;
    // A stored row has an explicit cost source even when it is unpriced.
    // The incoming header covers only its own fragment. As in _sum_event_cost,
    // it is a fallback solely when none of the retained rows supplies a cost.
    old.cost = if retained {
        None
    } else {
        incoming.cost.or(old.cost)
    };
    sum(&mut old, true);
    if old.events.is_empty() {
        old.calls = prior.max(incoming.calls);
    }
    Ok(Some(old))
}

// Build a candidate index once for the whole batch. Re-check collisions inside
// the transaction: a previous snapshot in this batch can release a response
// or change its winning timestamp. Do not read unrelated transcript metadata.
pub(super) struct Owners(HashMap<String, String>);
impl Owners {
    pub(super) fn load(db: &Connection, sessions: &[Snapshot]) -> DbResult<Self> {
        let wanted: BTreeSet<&str> = sessions
            .iter()
            .flat_map(|s| &s.events)
            .filter_map(identity)
            .collect();
        let mut owners = HashMap::new();
        if !wanted.is_empty() {
            let mut q = db.prepare(
                "SELECT event_id,session_id FROM token_events
                 WHERE provider='claude-code' AND event_id IS NOT NULL
                   AND event_id IN (SELECT value FROM json_each(?))",
            )?;
            let mut rows = q.query([serde_json::to_string(&wanted)?])?;
            while let Some(r) = rows.next()? {
                owners.entry(r.get(0)?).or_insert(r.get(1)?);
            }
        }
        Ok(Self(owners))
    }
    pub(super) fn record(&mut self, id: &str, s: &Snapshot) {
        for k in s.events.iter().filter_map(identity) {
            self.0.insert(k.into(), id.to_string());
        }
    }
    pub(super) fn claim(&mut self, db: &Connection, id: &str, s: &mut Snapshot) -> DbResult<bool> {
        let mut updates: BTreeMap<String, Vec<Call>> = BTreeMap::new();
        let before = s.events.len();
        let mut probe = db.prepare_cached(
            "SELECT timestamp,timestamp_missing,metadata_json FROM token_events
             WHERE provider='claude-code' AND session_id=? AND event_id=?",
        )?;
        for e in std::mem::take(&mut s.events) {
            if let Some(k) = identity(&e)
                && let Some(owner) = self.0.get(k).filter(|v| *v != id)
                && let Some((at, meta)) = probe
                    .query_row([owner.as_str(), k], |r| {
                        let at = if r.get::<_, bool>(1)? {
                            None
                        } else {
                            rows::parse_time(r.get(0)?)
                        };
                        Ok((at, rows::metadata(r.get(2)?)))
                    })
                    .optional()?
            {
                if e.at.is_some()
                    && (e.at > at
                        || e.at == at
                            && key(&meta["capture_source_hash"])
                                .is_some_and(|k| event_sources(&e).contains(k)))
                {
                    updates.entry(owner.clone()).or_default().push(e);
                }
            } else {
                s.events.push(e);
            }
        }
        if before == s.events.len() {
            return Ok(true);
        }
        let existing: Option<String> = db
            .query_row(
                "SELECT metadata_json FROM sessions WHERE provider='claude-code' AND session_id=?",
                [id],
                |r| r.get(0),
            )
            .optional()?;
        let incoming = current(
            &manifest(&s.metadata),
            &manifest(&rows::metadata(existing.clone())),
        );
        for (owner, mut events) in updates {
            let keys: BTreeSet<_> = events.iter().flat_map(event_sources).collect();
            let accepted: Sources = incoming
                .iter()
                .filter(|(k, _)| keys.contains(*k))
                .map(|(k, v)| (k.clone(), *v))
                .collect();
            if accepted.is_empty() {
                continue;
            }
            events.retain(|e| event_sources(e).iter().any(|k| accepted.contains_key(k)));
            let mut fragment = Snapshot {
                events,
                metadata: json!({}),
                ..Default::default()
            };
            revisions(&mut fragment.metadata, &accepted, false);
            if rows::upsert(db, "claude-code", &owner, &fragment, true)? {
                self.record(&owner, &fragment);
            }
        }
        if s.events.is_empty() && existing.is_none() {
            return Ok(false);
        }
        s.cost = None;
        s.reported = None;
        sum(s, true);
        Ok(true)
    }
}
