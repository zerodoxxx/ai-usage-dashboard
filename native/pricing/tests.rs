use super::*;
use chrono::TimeZone;
fn stamp(iso: &str) -> Time {
    chrono_tz::UTC.from_utc_datetime(
        &chrono::DateTime::parse_from_rfc3339(iso)
            .unwrap()
            .naive_utc(),
    )
}

#[test]
fn versioned_aliases_never_absorb_unknown_versions() {
    let c = Catalog::bundled();
    assert_eq!(
        c.price(
            "codex",
            "gpt-9.8-astra",
            None,
            None,
            None,
            Tokens::default()
        )
        .status,
        "unknown"
    );
    assert_eq!(
        c.price(
            "openai",
            "GPT-6.3-Astra-2026",
            None,
            None,
            None,
            Tokens::default()
        )
        .canonical,
        "gpt-6.3-astra"
    );
    assert_eq!(
        c.price(
            "claude",
            "openai/gpt-5.5",
            None,
            None,
            None,
            Tokens::default()
        )
        .status,
        "unknown"
    );
    assert_eq!(
        c.price(
            "claude-code",
            "opus 5.5",
            None,
            None,
            None,
            Tokens::default()
        )
        .canonical,
        "Claude Opus 5.5"
    );
    assert_eq!(c.payload()["gpt-reserve"], c.payload()["gpt-5.6-luna"]);
}

#[test]
fn long_fast_and_unknown_tiers_and_promo_boundary() {
    let c = Catalog::bundled();
    let t = Tokens {
        uncached: 1_000_000,
        cached: 1_000_000,
        output: 1_000_000,
        ..Default::default()
    };
    let calc = |model, tier, n, when| c.price("codex", model, Some(tier), Some(n), when, t);
    assert_eq!(
        calc("gpt-6.3-astra", "priority", 272000, None).cost.split,
        [0.8, 0., 16., 80.]
    );
    assert_eq!(
        calc("gpt-6.3-astra", "priority", 272001, None).cost.split,
        [1.6, 0., 32., 120.]
    );
    assert_eq!(calc("gpt-5.5", "priority", 272001, None).status, "unpriced");
    assert_eq!(calc("gpt-5.5", "unknown", 0, None).status, "unpriced");
    let a = calc(
        "gpt-6.2-astra",
        "ultrafast",
        0,
        Some(stamp("2027-03-01T07:59:59Z")),
    );
    let b = calc(
        "gpt-6.2-astra",
        "ultrafast",
        0,
        Some(stamp("2027-03-01T08:00:00Z")),
    );
    assert_eq!(a.cost.usd * 2., b.cost.usd);
    assert_eq!(b.cost.split[2], 48.);
}
#[test]
fn ttl_write_rates_and_peak_time() {
    let c = Catalog::bundled();
    let tok = Tokens {
        writes: 2_000_000,
        w5: 1_000_000,
        w1: 1_000_000,
        ..Default::default()
    };
    assert_eq!(
        c.price("claude", "opus-5-5", None, None, None, tok)
            .cost
            .usd,
        13.
    );
    let deep = |when| {
        c.price(
            "deepseek",
            "deepseek-reasoner",
            None,
            None,
            Some(stamp(when)),
            Tokens {
                uncached: 1_000_000,
                ..Default::default()
            },
        )
    };
    assert_eq!(deep("2026-12-28T01:00:00Z").cost.usd, 1.32);
    assert_eq!(deep("2026-12-28T04:00:00Z").cost.usd, 0.66);
}

#[test]
fn openai_alias_is_catalog_scope_only_not_a_codex_event() {
    let c = Catalog::bundled();
    let t = Tokens {
        uncached: 1_000_000,
        ..Default::default()
    };
    let raw = c.price("openai", "gpt-6-luna", Some("fast"), Some(272001), None, t);
    assert_eq!(raw.cost.usd, 0.1);
    assert_eq!(
        c.price("codex", "gpt-6-luna", Some("fast"), Some(272001), None, t)
            .cost
            .usd,
        0.4
    );
}
