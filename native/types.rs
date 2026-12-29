use chrono::DateTime;
use chrono_tz::Tz;
use serde_json::Value;
use std::{collections::HashMap, sync::Arc};

pub type Time = DateTime<Tz>;
pub type Params = HashMap<String, String>;

#[derive(Debug, Clone, Default, Copy, PartialEq, Eq)]
pub struct Tokens {
    pub uncached: i64,
    pub cached: i64,
    pub output: i64,
    pub reasoning: i64,
    pub writes: i64,
    pub w5: i64,
    pub w1: i64,
    /// Portion of the provider total without an input/output/cache-write breakdown.
    pub unclassified: i64,
}
impl Tokens {
    pub fn total(&self) -> i64 {
        self.uncached + self.cached + self.output + self.writes + self.unclassified
    }
    pub fn input(&self) -> i64 {
        self.uncached + self.cached + self.writes
    }
    /// Codex can report cache writes as detail within input, or add them
    /// to the provider total. Only recognize the former on an exact match.
    pub(crate) fn codex_excluded_writes(&self, reported: i64) -> i64 {
        if reported > 0 && reported == self.uncached + self.cached + self.output {
            self.writes
        } else {
            0
        }
    }
}
impl std::ops::AddAssign for Tokens {
    fn add_assign(&mut self, other: Self) {
        *self = Self {
            uncached: self.uncached + other.uncached,
            cached: self.cached + other.cached,
            output: self.output + other.output,
            reasoning: self.reasoning + other.reasoning,
            writes: self.writes + other.writes,
            w5: self.w5 + other.w5,
            w1: self.w1 + other.w1,
            unclassified: self.unclassified + other.unclassified,
        };
    }
}
#[derive(Debug, Clone, Copy, Default)]
pub struct Cost {
    pub usd: f64,
    pub baseline: f64,
    pub savings: f64,
    /// Cache read, cache write, fresh input, output, in dollars.
    pub split: [f64; 4],
}
#[derive(Debug, Clone)]
pub struct Event {
    pub at: Option<Time>,
    pub model: Arc<str>,
    pub canonical: Arc<str>,
    pub provider: Arc<str>,
    pub tier: Option<Arc<str>>,
    pub request_size: Option<i64>,
    pub tokens: Tokens,
    pub calls: i64,
    pub cost: Cost,
    pub status: Arc<str>,
    pub reported: bool,
    pub source: Arc<str>,
    pub timing: Option<(i64, f64)>,
    pub ttft: Option<(f64, Arc<str>)>,
}
#[derive(Debug, Clone)]
pub struct Session {
    /// Public session fields as in _strip_usage_events, unrounded until serialization.
    pub row: Value,
    pub events: Vec<Event>,
    pub split: [f64; 4],
}
#[derive(Debug, Clone)]
pub struct Window {
    pub start: Option<Time>,
    pub end: Time,
    pub inclusive: bool,
}
impl Window {
    pub fn contains(&self, t: Time) -> bool {
        self.start.is_none_or(|s| t >= s) && (t < self.end || (self.inclusive && t == self.end))
    }
}
pub fn round_usd(usd: f64) -> f64 {
    let micros = usd * 1_000_000.0;
    let midpoint = micros.floor() + 0.5;
    (if (micros - midpoint).abs() <= (micros.abs() * 1e-12).min(1e-6) {
        midpoint
    } else {
        micros
    })
    .round_ties_even()
        / 1_000_000.0
}
pub fn iso(t: Time) -> String {
    t.to_rfc3339_opts(
        if t.timestamp_subsec_micros() == 0 {
            chrono::SecondsFormat::Secs
        } else {
            chrono::SecondsFormat::Micros
        },
        false,
    )
}
