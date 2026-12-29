//! Reconcile overlapping Codex usage streams without retaining conversation content.
use super::*;

/// Inclusive input, cache read, output, reasoning, cache write and provider
/// total. Keep the provider counters intact until overlapping streams agree.
#[derive(Default, Copy, Clone, PartialEq, Eq)]
struct Usage([i64; 6]);

fn counter(value: &Value) -> Option<i64> {
    value
        .as_i64()
        .or_else(|| value.as_str()?.trim().parse().ok())
        .or_else(|| {
            let n = value.as_f64()?;
            // i64::MAX rounds up to 2^63 as an f64, so the bound is exclusive.
            (n >= 0.0 && n < i64::MAX as f64).then_some(n as i64)
        })
}

impl Usage {
    fn read(value: &Value) -> Self {
        let mut v = [
            "input_tokens",
            "cached_input_tokens",
            "output_tokens",
            "reasoning_output_tokens",
            "cache_write_input_tokens",
            "total_tokens",
        ]
        .map(|name| counter(&value[name]).unwrap_or(0).max(0));
        v[1] = v[1].min(v[0]);
        if v[5] == 0 {
            v[5] = v[0].saturating_add(v[2]).saturating_add(v[4])
        }
        Self(v)
    }
    fn empty(self) -> bool {
        self == Self::default()
    }
    fn has_components(self) -> bool {
        let [input, _, output, _, writes, _] = self.0;
        input > 0 || output > 0 || writes > 0
    }
    fn tokens(self) -> Tokens {
        let [input, cached, output, reasoning, writes, total] = self.0;
        Tokens {
            uncached: (input - cached).max(0),
            cached,
            output,
            reasoning,
            writes,
            unclassified: total
                .saturating_sub(input.saturating_add(output).saturating_add(writes))
                .max(0),
            ..Tokens::default()
        }
    }
    fn apply(self, event: &mut Call) {
        event.tokens = self.tokens();
        event.note_codex_total(self.0[5]);
    }
    fn delta(self, old: Self) -> Self {
        if self.0.iter().zip(old.0).any(|(a, b)| *a < b) {
            return self;
        }
        Self(std::array::from_fn(|i| self.0[i] - old.0[i]))
    }
    fn advance(&mut self, usage: Self, cumulative: Self) {
        for i in 0..6 {
            self.0[i] = self.0[i].saturating_add(usage.0[i]).max(cumulative.0[i]);
        }
    }
}

fn allocate(total: i64, weights: &[i64]) -> Vec<i64> {
    if total == 0 {
        return vec![0; weights.len()];
    }
    let sum = weights.iter().map(|x| *x as i128).sum::<i128>();
    let amounts = weights
        .iter()
        .map(|x| {
            if sum == 0 {
                total as i128
            } else {
                total as i128 * (*x as i128)
            }
        })
        .collect::<Vec<_>>();
    let divisor = if sum == 0 { weights.len() as i128 } else { sum };
    let mut result = amounts
        .iter()
        .map(|n| (n / divisor) as i64)
        .collect::<Vec<_>>();
    let remain = total - result.iter().sum::<i64>();
    let mut order = (0..weights.len()).collect::<Vec<_>>();
    order.sort_by_key(|&i| std::cmp::Reverse(amounts[i] % divisor));
    for i in order.into_iter().take(remain as usize) {
        result[i] += 1;
    }
    result
}

#[derive(Default)]
struct Stream {
    events: Vec<Call>,
    metrics: Vec<Usage>,
    sum: Usage,
}
impl Stream {
    fn push(&mut self, e: Call, u: Usage) {
        self.sum.advance(u, Usage::default());
        self.events.push(e);
        self.metrics.push(u);
    }
    fn reconcile(mut self, target: Usage) -> Self {
        let mut inputs = Vec::new();
        let excess_weights: Vec<_> = self
            .metrics
            .iter()
            .map(|usage| {
                if target.has_components() {
                    usage.tokens().unclassified
                } else {
                    usage.0[5]
                }
            })
            .collect();
        let unknown: Vec<bool> = self
            .metrics
            .iter()
            .map(|u| !u.has_components() && u.0[5] > 0)
            .collect();
        let preserve_unknown =
            unknown.iter().any(|v| *v) && unknown.iter().any(|v| !*v) && target.has_components();
        for field in 0..5 {
            let values = if field == 1 {
                allocate(target.0[1], &inputs)
            } else {
                let mut weights = self
                    .metrics
                    .iter()
                    .zip(&unknown)
                    .map(|(u, is_unknown)| {
                        if preserve_unknown && *is_unknown {
                            0
                        } else if !preserve_unknown && field == 0 && u.0[0] == 0 {
                            u.0[5]
                        } else {
                            u.0[field]
                        }
                    })
                    .collect::<Vec<_>>();
                if preserve_unknown && weights.iter().all(|v| *v == 0) {
                    for (weight, is_unknown) in weights.iter_mut().zip(&unknown) {
                        *weight = i64::from(!*is_unknown);
                    }
                }
                allocate(target.0[field], &weights)
            };
            for (v, val) in self.metrics.iter_mut().zip(&values) {
                v.0[field] = *val;
            }
            if field == 0 {
                inputs = values;
            }
        }
        // Keep the provider's total beyond the classified components, even
        // when cumulative counters cause the individual calls to be adjusted.
        let classified = target.0[0]
            .saturating_add(target.0[2])
            .saturating_add(target.0[4]);
        let excess = target.0[5].saturating_sub(classified).max(0);
        let writes_outside_total = target.0[5] == target.0[0].saturating_add(target.0[2]);
        for (usage, extra) in self
            .metrics
            .iter_mut()
            .zip(allocate(excess, &excess_weights))
        {
            usage.0[5] = usage.0[0]
                .saturating_add(usage.0[2])
                .saturating_add(if writes_outside_total { 0 } else { usage.0[4] })
                .saturating_add(extra);
        }
        for (event, usage) in self.events.iter_mut().zip(self.metrics.iter_mut()) {
            usage.0[1] = usage.0[0].min(usage.0[1]);
            usage.apply(event);
            let m = event.metadata.as_object_mut().unwrap();
            m.insert("tps_trustworthy".into(), json!(false));
            m.remove("ttft_seconds");
            m.remove("ttft_kind");
            if m.get("service_tier").and_then(Value::as_str) == Some("unknown") {
                m.remove("_clear_service_tier");
            } else {
                m.remove("service_tier");
                m.insert("_clear_service_tier".into(), json!(true));
            }
        }
        self
    }
}

#[derive(Default)]
struct Timing {
    input: Option<Time>,
    start: Option<Time>,
    end: Option<Time>,
}
impl Timing {
    fn output(&mut self, t: Option<Time>) {
        if self.end.is_none() {
            self.start = self.input
        }
        self.end = t;
    }
    fn finish(
        &mut self,
        completed: Option<Time>,
        fallback: Option<Time>,
        usage: Usage,
        trust: bool,
    ) -> Call {
        let end = completed.or(self.end);
        let elapsed = self
            .start
            .zip(end)
            .map(|(s, e)| (e - s).num_microseconds().unwrap_or_default() as f64 / 1e6);
        let meta = json!({"tps_duration_seconds":elapsed,"tps_output_tokens":usage.0[2],"tps_trustworthy":trust&&self.end.is_some()&&self.start.is_some()});
        if !matches!((self.input,end),(Some(i),Some(e)) if i>e) {
            self.input = None;
        }
        self.start = None;
        self.end = None;
        let mut event = Call {
            at: end.or(fallback),
            metadata: meta,
            ..Default::default()
        };
        usage.apply(&mut event);
        event
    }
}

#[derive(Default)]
struct Turn {
    id: String,
    output: bool,
    first: Option<usize>,
}
impl Turn {
    fn matches(&self, id: &str) -> bool {
        self.id.is_empty() || id.is_empty() || self.id == id
    }
}

fn text(v: &Value) -> &str {
    v.as_str().unwrap_or("").trim()
}

fn tier(v: &Value) -> Option<&'static str> {
    match v.as_str()? {
        "auto" => None,
        "standard" | "default" => Some("default"),
        "priority" => Some("priority"),
        "fast" => Some("fast"),
        "ultrafast" => Some("ultrafast"),
        _ => Some("unknown"),
    }
}

#[derive(Default)]
struct Context {
    thread: String,
    agent: String,
    seen_meta: bool,
    inherited: bool,
    child_started: bool,
    model: String,
    active_model: String,
    active_turn: String,
    active_tier: Option<&'static str>,
    models: HashMap<String, String>,
    tiers: HashMap<String, Option<&'static str>>,
    started: HashSet<String>,
    ambiguous: HashSet<String>,
    turn: Option<Turn>,
    modern: Timing,
    legacy: Timing,
}
impl Context {
    fn local(&self) -> bool {
        !self.inherited || self.child_started
    }
    // A settings change after task_started is intended for the next turn.
    // Desktop may supply the first setting after turn_context instead.
    fn locked(&self, k: &str) -> bool {
        self.started.contains(k) && self.tiers.get(k).copied().flatten().is_some()
    }
    fn settings(&mut self, p: &Value) {
        if !self.local() {
            self.active_model.clear();
            self.active_tier = None;
            self.models.retain(|id, _| id == &self.active_turn);
            self.tiers.clear();
            self.started.clear();
            self.ambiguous.clear();
            self.modern = Timing::default();
            self.legacy = Timing::default();
            if self
                .turn
                .as_ref()
                .is_none_or(|t| t.id != self.active_turn || self.active_turn.is_empty() || t.output)
            {
                self.turn = None;
            }
            self.child_started = true;
        }
        let settings = &p["thread_settings"];
        if !text(&settings["model"]).is_empty() {
            self.model = text(&settings["model"]).into();
        }
        let next = tier(&settings["service_tier"]);
        let id = &self.active_turn;
        if !id.is_empty() && next != self.active_tier && !self.locked(id) {
            if next == Some("unknown") {
                self.ambiguous.insert(id.clone());
                self.tiers.insert(id.clone(), next);
            } else if self.active_tier.is_some() {
                self.ambiguous.insert(id.clone());
                if self.get_tier(id) != Some("unknown") {
                    self.tiers.insert(id.clone(), None);
                }
            } else if !self.ambiguous.contains(id) {
                self.tiers.insert(id.clone(), next);
            }
        }
        self.active_tier = next;
    }
    fn boundary(&mut self, p: &Value, calls: &mut [Call]) {
        let id = text(&p["turn_id"]);
        match text(&p["type"]) {
            "thread_settings_applied"
                if !self.thread.is_empty() && text(&p["thread_id"]) == self.thread =>
            {
                self.settings(p)
            }
            "task_started" => {
                self.turn = Some(Turn {
                    id: id.to_owned(),
                    ..Default::default()
                });
                if !id.is_empty() && self.local() {
                    self.started.insert(id.to_owned());
                    self.tiers.insert(id.to_owned(), self.active_tier);
                }
            }
            kind @ ("turn_aborted" | "turn_complete" | "task_complete")
                if self.turn.as_ref().is_some_and(|t| t.matches(id)) =>
            {
                let turn = self.turn.take().unwrap();
                if kind != "turn_aborted"
                    && p["error"].is_null()
                    && let (Some(i), Some(ms)) = (turn.first, p["time_to_first_token_ms"].as_f64())
                    && ms > 0.
                    && ms <= 300000.
                {
                    calls[i].metadata["ttft_seconds"] = json!(ms / 1000.);
                    calls[i].metadata["ttft_kind"] = json!("turn");
                }
            }
            _ => {}
        }
    }
    fn get_tier(&self, k: &str) -> Option<&'static str> {
        if k.is_empty() {
            self.active_tier
        } else {
            self.tiers.get(k).copied().flatten()
        }
    }
    fn response(&mut self, p: &Value, t: Option<Time>, trigger: bool) {
        let kind = text(&p["type"]);
        let role = text(&p["role"]);
        if matches!(kind, "function_call_output" | "custom_tool_call_output")
            || kind == "message" && role == "user"
            || kind == "agent_message"
                && trigger
                && (self.agent.is_empty() || text(&p["recipient"]) == self.agent)
        {
            self.modern.input = t;
            self.legacy.input = t;
        } else if matches!(kind, "function_call" | "custom_tool_call" | "reasoning")
            || kind == "message" && role == "assistant"
        {
            self.modern.output(t);
            self.legacy.output(t);
            if let Some(turn) = &mut self.turn {
                turn.output = true
            }
        }
    }
    fn modern_call(&mut self, p: &Value, event: &mut Call, index: usize) {
        let thread = text(&p["thread_id"]);
        let id = text(&p["turn_id"]);
        let own = if thread.is_empty() || self.thread.is_empty() {
            !self.inherited
        } else {
            self.thread == thread
        };
        if own {
            set_size(event, &p["usage"]);
            let key = if id.is_empty() { &self.active_turn } else { id };
            if p["service_tier"].is_null() {
                if let Some(t) = self.get_tier(key) {
                    event.metadata["service_tier"] = json!(t);
                } else if self.ambiguous.contains(key) {
                    event.metadata["_clear_service_tier"] = json!(true);
                }
            } else if let Some(t) = tier(&p["service_tier"]) {
                event.metadata["service_tier"] = json!(t);
            } else {
                event.metadata["_clear_service_tier"] = json!(true);
            }
            let context = if id.is_empty() {
                self.active_model.as_str()
            } else {
                self.models.get(id).map_or("", String::as_str)
            };
            event.model = [text(&p["model"]), context, &self.model]
                .into_iter()
                .find(|t| !t.is_empty())
                .unwrap_or("")
                .to_owned();
        } else {
            event.model = "unknown".into();
        }
        if let Some(turn) = &mut self.turn
            && turn.matches(id)
            && turn.output
            && turn.first.is_none()
        {
            turn.first = Some(index);
        }
    }
}

fn set_size(e: &mut Call, u: &Value) {
    if let Some(size) = counter(&u["input_tokens"]).filter(|v| *v >= 0) {
        e.metadata["request_input_tokens"] = json!(size)
    }
}
pub(super) fn parse(path: &Path, deadline: Deadline) -> Result<Snapshot, String> {
    let zone = crate::period::timezone();
    let mut ctx = Context::default();
    let (mut modern, mut legacy, mut fallback) =
        (Stream::default(), Stream::default(), Stream::default());
    let (mut total, mut previous) = (Usage::default(), Usage::default());
    let mut turns = HashMap::<String, Usage>::new();
    let mut ids = HashSet::new();
    let (mut trigger, mut thread_total, mut total_only_thread) = (false, false, false);
    let (mut first, mut last) = (None, None);
    let mut records = 0;
    let f = fs::File::open(path).map_err(|_| "cannot open rollout")?;
    for line in BufReader::new(f).lines() {
        check(deadline)?;
        let line = line.map_err(|_| "invalid rollout")?;
        if line.trim().is_empty() {
            continue;
        }
        let r: Value = serde_json::from_str(&line).map_err(|_| "incomplete or invalid rollout")?;
        if !r.is_object() {
            return Err("invalid rollout".into());
        }
        let kind = text(&r["type"]);
        let p = &r["payload"];
        let incoming = std::mem::take(&mut trigger);
        if kind == "inter_agent_communication_metadata" {
            trigger = p["trigger_turn"] == true;
            continue;
        }
        if kind == "event_msg" {
            ctx.boundary(p, &mut modern.events);
        }
        if !matches!(kind, "session_meta" | "response_item" | "turn_context")
            && !line.contains("token")
        {
            continue;
        }
        let t = crate::period::capture_timestamp(&r["timestamp"], zone);
        if t.is_some() {
            first = first.or(t);
            last = t
        }
        match kind {
            "session_meta" => {
                ctx.inherited |= !text(&p["forked_from_id"]).is_empty()
                    || p["history_base"].as_object().is_some_and(|v| !v.is_empty())
                    || p["history_base"].as_str().is_some_and(|v| !v.is_empty())
                    || p["history_base"].as_array().is_some_and(|v| !v.is_empty())
                    || p["history_base"].as_f64().is_some_and(|v| v != 0.)
                    || p["history_base"] == true;
                if ctx.seen_meta {
                    continue;
                }
                ctx.seen_meta = true;
                ctx.thread = text(&p["id"]).into();
                if ctx.thread.is_empty() {
                    ctx.thread = text(&p["session_id"]).into()
                }
                ctx.agent = text(&p["agent_path"]).into();
                ctx.model = text(&p["provenance"]["model"]).into();
                if ctx.model.is_empty() {
                    ctx.model = text(&p["model"]).into()
                }
            }
            "turn_context" => {
                let id = text(&p["turn_id"]);
                ctx.active_turn = id.into();
                if !id.is_empty() && !ctx.locked(id) {
                    ctx.ambiguous.remove(id);
                    ctx.tiers.insert(id.to_owned(), ctx.active_tier);
                }
                ctx.active_model = text(&p["model"]).into();
                if !id.is_empty() && !ctx.active_model.is_empty() {
                    ctx.models.insert(id.to_owned(), ctx.active_model.clone());
                }
            }
            "response_item" => ctx.response(p, t, incoming),
            "token_usage_record" => {
                let id = match &p["response_id"] {
                    Value::String(s) => s.clone(),
                    Value::Number(n) => n.to_string(),
                    _ => String::new(),
                };
                if !id.is_empty() && !ids.insert(id.clone()) {
                    continue;
                }
                records += 1;
                let u = Usage::read(&p["usage"]);
                let mut event = ctx.modern.finish(t, t, u, true);
                if !u.empty() {
                    event.id = id;
                    ctx.modern_call(p, &mut event, modern.events.len());
                    modern.push(event, u);
                }
                let cumulative = Usage::read(&p["thread_token_usage"]);
                thread_total |= !cumulative.empty();
                if !cumulative.empty() {
                    total_only_thread = !cumulative.has_components();
                }
                total.advance(u, cumulative);
                let turn = text(&p["turn_id"]);
                let k = if turn.is_empty() {
                    ctx.active_turn.as_str()
                } else {
                    turn
                };
                let cumulative = if k.is_empty() {
                    Usage::default()
                } else {
                    Usage::read(&p["turn_token_usage"])
                };
                turns
                    .entry(k.to_owned())
                    .or_default()
                    .advance(u, cumulative);
            }
            "event_msg" if p["type"] == "token_count" => {
                let info = &p["info"];
                let recent = &info["last_token_usage"];
                let last_u = Usage::read(recent);
                let cum = Usage::read(&info["total_token_usage"]);
                let (u, stream) = if cum.empty() {
                    (last_u, &mut fallback)
                } else {
                    let delta = cum.delta(previous);
                    previous = cum;
                    (delta, &mut legacy)
                };
                if u.empty() {
                    continue;
                }
                let exact = u == last_u;
                let mut event = ctx.legacy.finish(None, t, u, exact);
                if exact {
                    set_size(&mut event, recent);
                }
                if ctx.local() {
                    event.model = if ctx.active_model.is_empty() {
                        ctx.model.clone()
                    } else {
                        ctx.active_model.clone()
                    };
                }
                if let Some(tier) = ctx.get_tier(&ctx.active_turn)
                    && ctx.local()
                    && (tier == "unknown" || exact)
                {
                    event.metadata["service_tier"] = json!(tier);
                } else if ctx.ambiguous.contains(&ctx.active_turn) || !ctx.inherited && !exact {
                    event.metadata["_clear_service_tier"] = json!(true);
                }
                stream.push(event, u);
            }
            _ => {}
        }
    }
    if !thread_total {
        total = Usage::default();
        for v in turns.values() {
            total.advance(*v, Usage::default());
        }
    }
    total.advance(Usage::default(), previous);
    if ctx.inherited && !modern.events.is_empty() {
        total = modern.sum;
    }
    if total.empty() {
        total = fallback.sum;
    }
    // A token_count status often repeats the preceding response. Prefer a
    // stream with the exact authoritative totals and never sum the streams.
    let mut streams = [modern, legacy, fallback];
    let choice = streams
        .iter()
        .position(|s| !s.events.is_empty() && s.sum == total)
        .or_else(|| streams.iter().position(|s| !s.events.is_empty()));
    let events = match choice {
        Some(i) => {
            let stream = std::mem::take(&mut streams[i]);
            let status_only_total = !previous.empty() && !previous.has_components();
            let target_only_total = !total.has_components();
            if (target_only_total || status_only_total || total_only_thread)
                && stream.sum.has_components()
                && total.0[5] >= stream.sum.0[5]
            {
                // A context-window status can supply just a total. Preserve
                // exact responses and use only independently known cumulative
                // components for the gap. Never price the capacity itself.
                let mut events = stream.events;
                let known = events.iter().map(Call::codex_total).sum::<i64>();
                let remainder = total.0[5].saturating_sub(known);
                if remainder > 0 {
                    let mut extra = Call {
                        at: last.or(first),
                        metadata: json!({"synthetic": true, "call_count": 0}),
                        ..Call::default()
                    };
                    let delta = total.delta(stream.sum);
                    delta.apply(&mut extra);
                    if extra.codex_total() != remainder
                        || delta.0[1] > delta.0[0]
                        || delta.0[3] > delta.0[2]
                    {
                        extra.tokens = Tokens {
                            unclassified: remainder,
                            ..Default::default()
                        };
                    }
                    events.push(extra);
                }
                events
            } else if stream.sum == total {
                stream.events
            } else {
                stream.reconcile(total).events
            }
        }
        None if !total.empty() => {
            let mut event = Call {
                at: last.or(first),
                metadata: json!({}),
                ..Default::default()
            };
            total.apply(&mut event);
            vec![event]
        }
        None => vec![],
    };
    let mut snapshot_tokens = total.tokens();
    if snapshot_tokens.writes > 0 {
        // An excluded write on one response must not consume an unclassified
        // count supplied by a different response in the same session.
        snapshot_tokens.unclassified = events.iter().map(|e| e.tokens.unclassified).sum();
    }
    Ok(Snapshot {
        model: if ctx.active_model.is_empty() {
            ctx.model
        } else {
            ctx.active_model
        },
        tokens: snapshot_tokens,
        calls: if records > 0 && choice.is_none() {
            records
        } else {
            events
                .iter()
                .map(|e| e.metadata["call_count"].as_i64().unwrap_or(1).max(0))
                .sum()
        },
        events,
        start_time: first,
        end_time: last,
        ..Default::default()
    })
}
