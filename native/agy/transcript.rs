//! Prefer exact counts, otherwise estimate the entire transcript. Never mix
//! tiers, and never include user content or tool arguments in the snapshot.
use super::*;
use regex::Regex;
use std::sync::LazyLock;

fn lines(path: &Path, mut visit: impl FnMut(usize, Value)) -> Option<()> {
    let file = fs::File::open(path).ok()?;
    for (i, line) in BufReader::new(file).split(b'\n').enumerate() {
        if let Ok(v @ Value::Object(_)) = serde_json::from_slice(&line.ok()?) {
            visit(i, v);
        }
    }
    Some(())
}
fn integer(v: &Value) -> Option<i64> {
    v.as_i64().filter(|n| (0..=MAX).contains(n))
}
fn recorded(path: &Path) -> Option<Vec<Call>> {
    let mut events = vec![];
    let mut seen = HashSet::new();
    let mut complete = true;
    let zone = crate::period::timezone();
    lines(path, |i, step| {
        if !complete || step["type"] != "PLANNER_RESPONSE" {
            return;
        }
        let [Some(uncached), Some(cached), Some(output)] =
            ["input_tokens", "cache_read_tokens", "output_tokens"].map(|k| integer(&step[k]))
        else {
            complete = false;
            return;
        };
        let tokens = Tokens {
            uncached,
            cached,
            output,
            ..Tokens::default()
        };
        if tokens.total() == 0 {
            return;
        }
        let mut index = integer(&step["step_index"]).unwrap_or(BASE + i as i64);
        if !seen.insert(index) {
            index = BASE + i as i64;
            while !seen.insert(index) {
                index += 1
            }
        }
        let at = step["created_at"]
            .as_str()
            .and_then(|_| crate::period::capture_timestamp(&step["created_at"], zone));
        events.push(Call {
            id: index.to_string(),
            tokens,
            at,
            ..Call::default()
        });
    })?;
    (complete && !events.is_empty()).then_some(events)
}

fn token_count(text: &str) -> i64 {
    // The dependency-free fallback used by the existing hook.
    static RE: LazyLock<Regex> =
        LazyLock::new(|| Regex::new(r"[\p{L}\p{N}_]+|[^\p{L}\p{N}_\s]|\s+").unwrap());
    RE.find_iter(text).count() as i64
}
// Preserve the spaces in the legacy json.dumps(tool_calls) token estimate.
fn tool_text(value: &Value) -> String {
    match value {
        Value::Object(o) => format!(
            "{{{}}}",
            o.iter()
                .map(|(k, v)| format!("{}: {}", json!(k), tool_text(v)))
                .collect::<Vec<_>>()
                .join(", ")
        ),
        Value::Array(a) => format!(
            "[{}]",
            a.iter().map(tool_text).collect::<Vec<_>>().join(", ")
        ),
        _ => value.to_string(),
    }
}

pub(super) fn read(
    path: &Path,
    id: &str,
    title: Option<String>,
    model: String,
    cat: &Catalog,
) -> Option<Snapshot> {
    let path = path.canonicalize().ok()?;
    let revision = t3::stat(&path).ok()??;
    if let Some(events) = recorded(&path) {
        return Some(snapshot(
            cat,
            id,
            title,
            model,
            events,
            file_time(&path),
            Some("agy-transcript-json"),
        ));
    }
    let mut events = vec![];
    let mut context = 0i64;
    let mut steps = 0u64;
    let (mut first, mut last) = (None, None);
    let zone = crate::period::timezone();
    lines(&path, |i, step| {
        steps += 1;
        let at = crate::period::capture_timestamp(&step["created_at"], zone)
            .unwrap_or_else(|| Utc::now().with_timezone(&chrono_tz::UTC));
        first.get_or_insert(at);
        last = Some(at);
        let source = step["source"].as_str().unwrap_or_default();
        let kind = step["type"].as_str().unwrap_or_default();
        let mut content = step["content"].as_str().unwrap_or_default().to_owned();
        let tools = &step["tool_calls"];
        if !tools.is_null()
            && !tools.as_array().is_some_and(Vec::is_empty)
            && !tools.as_object().is_some_and(|o| o.is_empty())
        {
            content.push_str(&tool_text(tools));
        }
        if matches!(source, "USER_EXPLICIT" | "USER" | "SYSTEM")
            || matches!(
                kind,
                "USER_INPUT" | "CHECKPOINT" | "SYSTEM_MESSAGE" | "GENERIC"
            )
        {
            context += token_count(&content);
        }
        if kind == "PLANNER_RESPONSE" || source == "MODEL" {
            let reasoning = token_count(step["thinking"].as_str().unwrap_or_default());
            let output = token_count(&content) + reasoning;
            let cached = if events.is_empty() {
                0
            } else {
                (context as f64 * 0.45) as i64
            };
            let tokens = Tokens {
                uncached: context - cached,
                cached,
                output,
                reasoning,
                ..Tokens::default()
            };
            events.push(Call {
                id: i.to_string(),
                tokens,
                at: Some(at),
                ..Call::default()
            });
        }
    })?;
    if steps == 0 {
        return None;
    }
    let mut s = snapshot(cat, id, title, model, events, first, None);
    s.start_time = first;
    s.created_at = first;
    s.end_time = last;
    s.activity_at = last;
    if s.events.is_empty() {
        s.cost = price(cat, &s.model, first, s.tokens)
    }
    s.metadata["step_count"] = json!(steps);
    s.metadata["capture_source_hash"] = json!(sha(path.as_os_str().as_encoded_bytes()));
    s.metadata["capture_mtime_ns"] = json!(revision.3);
    s.metadata["capture_ctime_ns"] = json!(revision.4);
    s.metadata["capture_size"] = json!(revision.2);
    Some(s)
}
