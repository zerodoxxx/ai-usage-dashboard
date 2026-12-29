//! Reconcile raw and prefixed Antigravity snapshots in the same read transaction.
use super::{Cost, Event, Time};
use std::{collections::HashMap, sync::Arc};

#[derive(Eq, Hash, PartialEq)]
enum Identity {
    Id(String),
    Usage {
        at: Option<Time>,
        model: Arc<str>,
        counters: [i64; 8],
    },
}

#[derive(Default)]
struct Volume {
    events: usize,
    tokens: i64,
    calls: i64,
}

impl Volume {
    fn add(&mut self, event: &Event) {
        self.events += 1;
        self.tokens += event.tokens.total();
        self.calls += event.calls;
    }
}

/// Read the raw session first. Only compare across the two snapshots so
/// repeated calls inside a single transcript retain their multiplicity.
#[derive(Default)]
pub(super) struct Overlap {
    raw: HashMap<Identity, bool>,
    prefixed: Volume,
    unique: Volume,
}

impl Overlap {
    pub(super) fn include(
        &mut self,
        prefixed: bool,
        id: &str,
        reported_total: i64,
        event: &Event,
    ) -> bool {
        // Match the parsed instant and normalized counters, including the
        // embedded-write convention. Keep different provider totals distinct.
        let key = if id.is_empty() {
            let tokens = event.tokens;
            Identity::Usage {
                at: event.at,
                model: event.model.clone(),
                counters: [
                    tokens.uncached,
                    tokens.cached,
                    tokens.output,
                    tokens.reasoning,
                    tokens.writes,
                    tokens.w5,
                    tokens.w1,
                    reported_total,
                ],
            }
        } else {
            Identity::Id(id.to_owned())
        };
        if !prefixed {
            self.raw.insert(key, false);
            return true;
        }
        self.prefixed.add(event);
        if let Some(matched) = self.raw.get_mut(&key) {
            *matched = true;
            return false;
        }
        self.unique.add(event);
        true
    }

    pub(super) fn has_new_events(&self) -> bool {
        self.unique.events > 0
    }

    /// The same decisions that selected the calls determine how much of
    /// the second receipt to include. The flag requests cost redistribution.
    pub(super) fn reported_cost(&self, raw: Cost, old: Cost) -> (Cost, bool) {
        if self.raw.is_empty() || self.prefixed.events == 0 {
            return (if raw.usd >= old.usd { raw } else { old }, false);
        }
        if !self.has_new_events() {
            return (raw, false);
        }
        if self.raw.values().all(|&matched| matched) {
            return (old, true);
        }
        let share = if self.prefixed.tokens > 0 {
            self.unique.tokens as f64 / self.prefixed.tokens as f64
        } else if self.prefixed.calls > 0 {
            self.unique.calls as f64 / self.prefixed.calls as f64
        } else {
            1.0
        };
        let mut cost = raw;
        cost.usd += old.usd * share;
        cost.baseline += old.baseline * share;
        cost.savings += old.savings * share;
        for (dest, value) in cost.split.iter_mut().zip(old.split) {
            *dest += value * share;
        }
        (cost, true)
    }
}
