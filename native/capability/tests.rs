use super::*;
use serde_json::{Value, json};

fn synthetic() -> Value {
    json!({"date":"2026-12-15","source":"synthetic","versions":{"intelligence":"5.0.2","frontiercode":"2.0","terminalbench":"4.1"},"units":"percentage_points",
        "rows":[{"provider":"claude","model":"Claude Opus 5.5","effort":"high","intelligence":50,"frontiercode":40,"terminalbench":60,"cost_per_task":4},
                {"provider":"claude","model":"Claude Sonnet 5.5","effort":"high","intelligence":50,"frontiercode":38,"terminalbench":54,"cost_per_task":1}]})
}
fn snapshot(v: Value) -> Snapshot {
    Snapshot::parse(&serde_json::to_string(&v).unwrap())
}
#[test]
fn lookup_is_generation_and_effort_specific() {
    let s = snapshot(synthetic());
    assert_eq!(s.reason, None);
    for name in [
        "claude-opus-5-5",
        "claude-5.5-opus",
        "claude-5-5-opus-20261214",
        "opus-5-5-latest",
    ] {
        assert_eq!(
            s.lookup("anthropic", name, "high").unwrap().model,
            "Claude Opus 5.5"
        );
    }
    for name in [
        "claude-opus-5-5-future",
        "claude-opus-5-5-20260230",
        "claude-opus-5-6",
    ] {
        assert!(s.lookup("claude", name, "high").is_none());
    }
    assert_eq!(s.efforts("claude", "Claude Opus 5.5"), vec!["high"]);
}
#[test]
fn rejects_invalid_and_ambiguous_snapshots() {
    let mut v = synthetic();
    let duplicate = v["rows"][0].clone();
    v["rows"].as_array_mut().unwrap().push(duplicate);
    assert_eq!(snapshot(v).reason.as_deref(), Some("snapshot_ambiguous"));
    let mut v = synthetic();
    v["rows"][0]["model"] = json!("claude-opus-5-5-20260230");
    assert_eq!(snapshot(v).reason.as_deref(), Some("snapshot_invalid"));
    let mut v = synthetic();
    v["versions"]["intelligence"] = json!("5.0");
    assert_eq!(snapshot(v).reason.as_deref(), Some("version_mismatch"));
    let dup = serde_json::to_string(&synthetic()).unwrap().replacen(
        "\"intelligence\":50",
        "\"intelligence\":49,\"intelligence\":50",
        1,
    );
    assert_eq!(
        Snapshot::parse(&dup).reason.as_deref(),
        Some("snapshot_ambiguous")
    );
}
#[test]
fn snapshot_path_rejects_missing_and_symlinks() {
    use std::os::unix::fs::symlink;
    let t = tempfile::tempdir().unwrap();
    let file = t.path().join("data");
    assert_eq!(
        Snapshot::load_path(&file).reason.as_deref(),
        Some("snapshot_unavailable")
    );
    std::fs::write(&file, serde_json::to_string(&synthetic()).unwrap()).unwrap();
    assert!(Snapshot::load_path(&file).reason.is_none());
    let link = t.path().join("link");
    symlink(file, &link).unwrap();
    assert_eq!(
        Snapshot::load_path(&link).reason.as_deref(),
        Some("snapshot_invalid")
    );
}
#[test]
fn bundled_and_default_efforts() {
    let s = Snapshot::load();
    assert_eq!(s.reason, None);
    assert_eq!(s.task_cost_rows().len(), 44);
    assert_eq!(
        s.lookup("codex", "gpt-6-luna", "high")
            .unwrap()
            .cost_per_task,
        0.08
    );
    assert_eq!(default_effort("GPT-6.3 Astra (Medium)"), "medium");
    assert_eq!(default_effort("Gemini 3 Neon"), "medium");
    assert_eq!(default_effort("Claude Opus 5.5"), "high");
}
#[test]
fn scoring_rounding_and_zero_weight_cap() {
    let s = snapshot(synthetic());
    let src = s.lookup("claude", "opus 5.5", "high").unwrap();
    let dst = s.lookup("claude", "sonnet 5.5", "high").unwrap();
    let out = score(src, dst, 100.0, 0.6);
    assert_eq!(out["status"], "comparable");
    assert_eq!(out["coding_gap"], 3.6);
    assert_eq!(out["estimated_cost_usd"], 25.0);
    assert!((out["credited_savings_usd"].as_f64().unwrap() - 75.0 * 6.4 / 7.0).abs() < 1e-9);
    let mut v = synthetic();
    v["rows"][1]["frontiercode"] = json!(28);
    v["rows"][1]["terminalbench"] = json!(60);
    let s = snapshot(v);
    let out = score(
        s.lookup("claude", "opus 5.5", "high").unwrap(),
        s.lookup("claude", "sonnet 5.5", "high").unwrap(),
        100.0,
        0.0,
    );
    assert_eq!(out["status"], "trade_off");
    assert_eq!(out["coding_gap"], 0.0);
    assert_eq!(out["coding_credit"], 0.4);
    assert_eq!(out["caveats"].as_array().unwrap().len(), 1);
}
#[test]
fn assessments_preserve_reasons_and_identity() {
    let s = snapshot(synthetic());
    let p = Params::new();
    let input = Assessment {
        source_provider: "claude",
        source_model: "Claude Opus 5.5",
        destination_provider: "claude",
        destination_model: "Claude Sonnet 5.5",
        raw_models: &[("anthropic".into(), "claude-opus-5-5-20261214".into())],
        baseline: 100.0,
        baseline_known: true,
        reasons: &[],
        routed: true,
        excluded: false,
    };
    let v = assess_with(&s, &p, &input);
    assert_eq!(v["status"], "comparable");
    assert_eq!(v["inputs"]["identity"], false);
    let raw = [("claude".into(), "claude-opus-5-5-future".into())];
    let v = assess_with(
        &s,
        &p,
        &Assessment {
            raw_models: &raw,
            ..input
        },
    );
    assert_eq!(v["reason"], "source_identity_unavailable");
    let v = assess_with(
        &s,
        &p,
        &Assessment {
            routed: false,
            excluded: true,
            reasons: &["unknown_lineage".into()],
            ..input
        },
    );
    assert_eq!(v["reason"], "unknown_lineage");
}

#[test]
fn documented_examples_match_capability_policy() {
    let cases: Vec<Value> =
        serde_json::from_str(include_str!("../../test/fixtures/capability_examples.json")).unwrap();
    let evidence = |value: &Value| Evidence {
        provider: "claude".into(),
        model: "sample".into(),
        effort: "high".into(),
        intelligence: value["intelligence"].as_f64().unwrap(),
        frontiercode: value["frontiercode"].as_f64().unwrap(),
        terminalbench: value["terminalbench"].as_f64().unwrap(),
        cost_per_task: value["cost_per_task"].as_f64().unwrap(),
    };
    for example in cases {
        let out = score(
            &evidence(&example["source"]),
            &evidence(&example["destination"]),
            example["baseline"].as_f64().unwrap(),
            example["weight"].as_f64().unwrap(),
        );
        assert_eq!(
            out["status"], example["expected_status"],
            "{}",
            example["name"]
        );
        assert!(
            (out["coding_gap"].as_f64().unwrap() - example["expected_gap"].as_f64().unwrap()).abs()
                < 1e-12
        );
        assert!(
            (out["credited_savings_usd"].as_f64().unwrap()
                - example["expected_savings"].as_f64().unwrap())
            .abs()
                < 1e-12
        );
        if let Some(loss) = example.get("expected_frontiercode_loss") {
            assert_eq!(out["frontiercode_loss"], *loss);
        }
    }
}

#[test]
fn malformed_metadata_and_non_numbers_are_rejected() {
    let mut v = synthetic();
    v["versions"]["intelligence"] = json!("old");
    v["versions"]
        .as_object_mut()
        .unwrap()
        .remove("terminalbench");
    assert_eq!(snapshot(v).reason.as_deref(), Some("snapshot_invalid"));
    for bad in [Value::Null, json!(true), json!(-1), json!(101)] {
        let mut v = synthetic();
        v["rows"][0]["intelligence"] = bad;
        assert_eq!(snapshot(v).reason.as_deref(), Some("snapshot_invalid"));
    }
}
