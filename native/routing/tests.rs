use super::*;

fn params(source: &str, dest: &str) -> Params {
    Params::from([
        ("source_model".into(), source.into()),
        ("destination_model".into(), dest.into()),
    ])
}
fn session(id: &str, model: &str) -> Session {
    Session {
        row: json!({"tool":"claude-code","id":id,"title":"private title"}),
        events: vec![Event {
            at: None,
            model: model.into(),
            canonical: "Claude Opus 4.6".into(),
            provider: "claude".into(),
            tier: None,
            request_size: None,
            tokens: Tokens {
                uncached: 1_000_000,
                output: 200_000,
                ..Tokens::default()
            },
            calls: 1,
            cost: Cost {
                usd: 10.0,
                baseline: 10.0,
                ..Cost::default()
            },
            status: "known".into(),
            reported: false,
            source: "reported".into(),
            timing: None,
            ttft: None,
        }],
        split: [0.; 4],
    }
}
#[test]
fn refuses_incomplete_scenario_and_unscoped_effort() {
    assert!(validate(&params("", "gpt-6-luna")).is_err());
    assert!(validate(&Params::from([("source_effort".into(), "high".into())])).is_err());
    let mut q = params("claude", "gpt");
    q.insert("capability".into(), "true".into());
    q.insert("unknown_key".into(), "x".into());
    assert_eq!(
        validate(&q).unwrap_err(),
        "Unsupported query parameters: unknown_key."
    );
}
#[test]
fn observed_destinations_deduplicate_aliases_and_keep_roles_private() {
    let catalog = Catalog::bundled();
    let rows = [
        session("private_1", "claude-opus-4-6"),
        session("private_2", "Claude Opus 4.6"),
    ];
    let options = options(&rows, &["driver", "subagent"], &catalog);
    assert_eq!(options["source_models"][0]["total_tokens"], 2_400_000);
    assert_eq!(
        options["source_models"][0]["roles"],
        json!(["driver", "subagent"])
    );
    assert_eq!(options["destination_models"].as_array().unwrap().len(), 1);
    assert!(!options.to_string().contains("private"));
}
#[test]
fn routing_mixed_model_sessions_counts_distinct_sessions_and_reports_only_aggregates() {
    let catalog = Catalog::bundled();
    let mut driver = session("private", "claude-opus-4-6");
    driver.events.push(driver.events[0].clone());
    let rows = [driver, session("private_2", "claude-opus-4-6")];
    let mut p = params("claude|Claude Opus 4.6", "Claude Haiku 4.5");
    p.insert("role".into(), "driver".into());
    let result = simulate(&p, &rows, &["driver", "subagent"], true, &catalog, &[]);
    assert_eq!(result["routed"]["session_count"], 1);
    assert_eq!(result["routed"]["baseline_cost_usd"], 20.0);
    assert_eq!(result["untouched"]["cost_usd"], 10.0);
    assert_eq!(result["routed"]["simulated_cost_usd"], 4.0);
    assert!(!result.to_string().contains("private"));
    assert_eq!(result["estimate"]["reason"], "no_data");
}
#[test]
fn task_ratio_and_identity_preserve_distinct_cost_bases() {
    let catalog = Catalog::bundled();
    let bench = [
        json!({"name":"Claude Opus 4.6 (High)","cost_per_task":2.0}),
        json!({"name":"Claude Haiku 4.5 (High)","cost_per_task":0.5}),
    ];
    let rows = [session("private", "claude-opus-4-6")];
    let result = simulate(
        &params("Claude Opus 4.6", "Claude Haiku 4.5"),
        &rows,
        &["driver"],
        true,
        &catalog,
        &bench,
    );
    assert_eq!(result["estimate"]["method"], "task");
    assert_eq!(result["simulated_cost_usd"], 2.5);
    assert!(result["cache_preservation"]["simulated_cost_uncached_usd"].is_null());
    let identity = simulate(
        &params("claude-opus-4-6", "Claude Opus 4.6"),
        &rows,
        &["driver"],
        true,
        &catalog,
        &bench,
    );
    assert_eq!(identity["estimate"]["method"], "identity");
    assert_eq!(identity["savings_usd"], 0.0);
}
#[test]
fn ambiguous_lineage_and_unknown_cost_refuse_unearned_savings() {
    let c = Catalog::bundled();
    let mut p = params("Claude Opus 4.6", "Claude Haiku 4.5");
    let mut rows = [session("s", "claude-opus-4-6")];
    p.insert("role".into(), "driver".into());
    let x = simulate(&p, &rows, &["unknown"], false, &c, &[]);
    assert_eq!(x["reasons"], json!(["missing_lineage"]));
    assert_eq!(x["ok"], false);
    rows[0].events[0].status = "unpriced".into();
    let x = simulate(&p, &rows, &["driver"], true, &c, &[]);
    assert_eq!(x["reasons"], json!(["unknown_source_price"]));
    assert_eq!(x["cost_complete"], false);
}
#[test]
fn mixed_request_tiers_exclude_only_unpriced_destination_calls() {
    let cat = Catalog::bundled();
    let mut row = session("request-window", "gpt-6.1-terra");
    row.row["tool"] = "codex".into();
    let e = &mut row.events[0];
    e.provider = "codex".into();
    e.canonical = e.model.clone();
    e.tier = Some("priority".into());
    e.tokens = Tokens {
        uncached: 100_000,
        ..Tokens::default()
    };
    e.request_size = Some(100_000);
    e.cost = cat
        .quote(
            "codex",
            &e.model,
            Some("priority"),
            e.request_size,
            None,
            e.tokens,
        )
        .cost;
    let mut large = e.clone();
    large.request_size = Some(300_000);
    large.tokens.uncached = 300_000;
    large.cost = cat
        .quote(
            "codex",
            &large.model,
            Some("priority"),
            large.request_size,
            None,
            large.tokens,
        )
        .cost;
    row.events.push(large);
    let mut p = params("gpt-6.1-terra", "gpt-5.5");
    p.insert("capability".into(), "true".into());
    let x = simulate(&p, &[row], &["driver"], true, &cat, &[]);
    assert_eq!(x["status"], "partial");
    assert_eq!(x["routed"]["total_tokens"], 100_000);
    assert_eq!(
        x["excluded"]["by_reason"]["unknown_price"]["total_tokens"],
        300_000
    );
    assert_eq!(x["assessment"]["coverage"]["partial"], true);
}
#[test]
fn cyclic_lineage_does_not_fall_back_to_driver() {
    let key = |id: &str| ("claude-code".to_string(), id.to_string());
    let parents = Parents::from([
        (key("a"), key("b")),
        (key("b"), key("c")),
        (key("c"), key("b")),
    ]);
    assert_eq!(
        classify(&session("a", "Claude Opus 4.6"), Some(&parents)),
        "unknown"
    );
}

#[test]
fn empty_capability_options_stay_local_without_inventing_destinations() {
    let query_params = Params::from([("capability".into(), "true".into())]);
    let result = query(&query_params, &[], &Catalog::bundled()).unwrap();
    assert_eq!(result["benchmark"]["status"], "local");
    assert_eq!(result["source_models"], json!([]));
    assert_eq!(result["destination_models"], json!([]));
    assert!(!result.as_object().unwrap().contains_key("legacy_benchmark"));
}
