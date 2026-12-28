use super::*;
use serde_json::json;

fn sample(tool: &str, id: &str) -> Value {
    json!({"id":id,"tool":tool,"title":format!("Title {id}"),"model":format!("{tool}-model"),"activity_at":"2026-12-01T10:00:00Z","uncached_input":10,"cached_input":0,"total_input":10,"total_tokens":20,"output":10,"call_count":1,"cost_available":true,"cost_cached_usd":0.0000144,"cost_uncached_usd":0.000045,"savings_usd":0.00003})
}
#[test]
fn nested_cross_provider_keeps_total_and_searches_any_member() {
    let mut parent = sample("codex", "root");
    let mut leaf = sample("claude-code", "leaf");
    leaf["title"] = json!("the Needle");
    leaf["cost_available"] = json!(false);
    leaf["cost_cached_usd"] = json!(999);
    parent["metadata"] = json!({"private":true});
    let middle = sample("antigravity", "middle");
    let rows = [&parent, &leaf, &middle];
    let links = HashMap::from([
        (
            ("claude-code".into(), "leaf".into()),
            ("antigravity".into(), "middle".into()),
        ),
        (
            ("antigravity".into(), "middle".into()),
            ("codex".into(), "root".into()),
        ),
    ]);
    let out = group(&rows, &links, HashMap::new(), "NEEDLE", true);
    assert_eq!(out.len(), 1);
    let r = &out[0];
    assert_eq!(r["id"], "root");
    assert_eq!(r["total_tokens"], 60);
    assert_eq!(r["call_count"], 3);
    assert_eq!(r["cost_partial"], true);
    assert_eq!(r["cost_cached_usd"], 0.000029);
    assert!(r.get("metadata").is_none());
    assert_eq!(r["children"][0]["id"], "leaf");
    assert_eq!(r["breakdown"][1]["title"], "Claude subagents");
}
#[test]
fn inactive_driver_or_cycles_are_not_dropped() {
    let child = sample("codex", "child");
    let a = sample("codex", "a");
    let b = sample("codex", "b");
    let links = HashMap::from([
        (
            ("codex".into(), "child".into()),
            ("codex".into(), "parent".into()),
        ),
        (("codex".into(), "a".into()), ("codex".into(), "b".into())),
        (("codex".into(), "b".into()), ("codex".into(), "a".into())),
    ]);
    let identities =
        HashMap::from([(("codex".into(), "parent".into()), sample("codex", "parent"))]);
    let got = group(&[&child, &a, &b], &links, identities, "", false);
    assert_eq!(got.len(), 3);
    assert!(
        got.iter()
            .any(|r| r["id"] == "parent" && r["total_tokens"] == 20)
    );
}
#[test]
fn conflicting_edges_are_ignored_and_native_edges_override_t3() {
    let child = ("codex".to_string(), "c".to_string());
    let a = ("codex".to_string(), "a".to_string());
    let b = ("codex".to_string(), "b".to_string());
    let edges = unambiguous(vec![(child.clone(), a.clone()), (child.clone(), b.clone())]);
    assert!(edges.is_empty());
    let mut t3 = unambiguous(vec![(child.clone(), a)]);
    t3.extend(unambiguous(vec![(child.clone(), b.clone())]));
    assert_eq!(t3[&child], b);
}
#[test]
fn pagination_rejects_bad_values_and_hides_internal_fields() {
    let mut r = sample("codex", "1");
    r["usage_events"] = json!([1]);
    r["_usage_bounds"] = json!([1]);
    r["_cost_split_usd"] = json!([1]);
    let dir = tempfile::tempdir().unwrap();
    let p = Params::from([
        ("limit".into(), "2".into()),
        ("offset".into(), "0".into()),
        ("tool".into(), "all".into()),
        ("time_range".into(), "month".into()),
        ("timezone".into(), "UTC".into()),
    ]);
    let result = page_with(&[&r], dir.path(), &p, HashMap::new()).unwrap();
    assert_eq!(result["total"], 1);
    assert!(result["sessions"][0].get("usage_events").is_none());
    let mut bad = p.clone();
    bad.insert("limit".into(), "-1".into());
    assert!(page_with(&[&r], dir.path(), &bad, HashMap::new()).is_err());
}

#[test]
fn reads_native_and_t3_lineage_with_conflict_resolution() {
    let dir = tempfile::tempdir().unwrap();
    let claude = dir.path().join("claude");
    let codex = dir.path().join("codex");
    let gemini = dir.path().join("gemini");
    let t3 = dir.path().join("t3");
    std::fs::create_dir_all(claude.join("projects/project/native-driver/subagents")).unwrap();
    std::fs::write(
        claude.join("projects/project/native-driver/subagents/agent-child.jsonl"),
        b"ignored",
    )
    .unwrap();
    std::fs::create_dir_all(&codex).unwrap();
    let conn = Connection::open(codex.join("state_5.sqlite")).unwrap();
    conn.execute_batch("CREATE TABLE thread_spawn_edges(child_thread_id TEXT, parent_thread_id TEXT); INSERT INTO thread_spawn_edges VALUES ('codex-child','native-parent'),('ambiguous','a'),('ambiguous','b'),('self','self');").unwrap();
    std::fs::create_dir_all(gemini.join("antigravity-cli")).unwrap();
    let conn = Connection::open(gemini.join("antigravity-cli/conversation_summaries.db")).unwrap();
    conn.execute_batch("CREATE TABLE conversation_summaries(conversation_id TEXT, parent_conversation_id TEXT); INSERT INTO conversation_summaries VALUES ('agy-child','agy-parent')").unwrap();
    std::fs::create_dir_all(t3.join("userdata")).unwrap();
    let conn = Connection::open(t3.join("userdata/statev2.sqlite")).unwrap();
    conn.execute_batch(r#"
       CREATE TABLE orchestration_v2_projection_subagents(parent_node_id TEXT,provider_thread_id TEXT,origin TEXT);
       CREATE TABLE orchestration_v2_projection_nodes(node_id TEXT,provider_thread_id TEXT);
       CREATE TABLE orchestration_v2_projection_provider_threads(provider_thread_id TEXT,provider TEXT,payload_json TEXT);
       INSERT INTO orchestration_v2_projection_nodes VALUES('n','p');
       INSERT INTO orchestration_v2_projection_subagents VALUES('n','c','app_owned'),('n','x','app_owned'),('n','ignored','provider_native');
       INSERT INTO orchestration_v2_projection_provider_threads VALUES
       ('p','claudeAgent','{"nativeThreadRef":{"nativeId":"parent"}}'),
       ('c','codex','{"nativeThreadRef":{"nativeId":"codex-child"}}'),
       ('x','antigravity','{"nativeThreadRef":{"nativeId":"t3-child"}}'),
       ('ignored','codex','{"nativeThreadRef":{"nativeId":"should-not-appear"}}');
    "#).unwrap();
    let actual = read_parents(&claude, &codex, &gemini, &t3);
    assert_eq!(actual.len(), 4);
    assert_eq!(
        actual[&("claude-code".into(), "agent-child".into())],
        ("claude-code".into(), "native-driver".into())
    );
    assert_eq!(
        actual[&("codex".into(), "codex-child".into())],
        ("codex".into(), "native-parent".into())
    );
    assert_eq!(
        actual[&("antigravity".into(), "t3-child".into())],
        ("claude-code".into(), "parent".into())
    );
    assert_eq!(
        actual[&("antigravity".into(), "agy-child".into())],
        ("antigravity".into(), "agy-parent".into())
    );
}

#[test]
fn inactive_parent_identity_is_loaded_from_the_store() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("usage.db");
    let c = Connection::open(&path).unwrap();
    c.execute_batch("CREATE TABLE sessions (provider TEXT, session_id TEXT, model TEXT, title TEXT); INSERT INTO sessions VALUES ('claude-code', 'claude-code:driver', 'opus', 'Driver title')").unwrap();
    let child = sample("antigravity", "child");
    let parents = HashMap::from([(
        ("antigravity".into(), "child".into()),
        ("claude-code".into(), "driver".into()),
    )]);
    let p = Params::from([
        ("grouped".into(), "true".into()),
        ("include_children".into(), "true".into()),
        ("q".into(), "driver title".into()),
    ]);
    let result = page_with(&[&child], &path, &p, parents).unwrap();
    assert_eq!(result["total"], 1);
    assert_eq!(result["sessions"][0]["id"], "driver");
    assert_eq!(result["sessions"][0]["model"], "opus");
    assert_eq!(result["sessions"][0]["children"][0]["id"], "child");
    assert_eq!(
        result["sessions"][0]["breakdown"][0]["title"],
        "agy subagents"
    );
}

#[test]
fn matches_python_grouping_reference_on_mixed_nested_sessions() {
    let f: Value = serde_json::from_str(include_str!("differential.json")).unwrap();
    let rows: Vec<_> = f["sessions"].as_array().unwrap().iter().collect();
    let edges: Edges = f["parents"]
        .as_array()
        .unwrap()
        .iter()
        .map(|v| {
            let a = v.as_array().unwrap();
            (
                (a[0].as_str().unwrap().into(), a[1].as_str().unwrap().into()),
                (a[2].as_str().unwrap().into(), a[3].as_str().unwrap().into()),
            )
        })
        .collect();
    for q in ["", "work 17", "model-1", "notthere"] {
        assert_eq!(
            json!(group(&rows, &edges, HashMap::new(), q, true)),
            f[format!("result:{q}")],
            "query={q:?}"
        );
    }
}

#[test]
fn search_uses_unicode_case_folding() {
    let mut row = sample("codex", "one");
    row["title"] = json!("Straße Μάϊος ﬀ");
    let params = Params::from([("q".into(), "STRASSE ΜΆΪΟΣ FF".into())]);
    let dir = tempfile::tempdir().unwrap();
    assert_eq!(
        page_with(&[&row], dir.path(), &params, HashMap::new()).unwrap()["total"],
        1
    );
    let params = Params::from([
        ("q".into(), "strasse ΜΆΪΟΣ ff".into()),
        ("grouped".into(), "true".into()),
    ]);
    assert_eq!(
        page_with(&[&row], dir.path(), &params, HashMap::new()).unwrap()["total"],
        1
    );
}

#[test]
fn packed_pages_preserve_order_unicode_and_bounds() {
    let mut a = sample("codex", "early");
    let mut b = sample("codex", "later");
    a["title"] = json!("große Straße");
    a["usage_events"] = json!(["never public"]);
    b["activity_at"] = json!("2026-12-02T10:00:00Z");
    b["title"] = json!("STRASSE");
    let c = sample("claude-code", "tie");
    let rows = [&a, &b, &c];
    let packed = PackedRows::new(rows.iter().copied()).unwrap();
    for (term, offset) in [
        ("", 0),
        ("", 1),
        ("", 2),
        ("GROSSE", 0),
        ("strasse codex", 1),
        ("missing", 0),
        ("", 999),
    ] {
        let params = Params::from([
            ("q".into(), term.to_owned()),
            ("limit".into(), "1".into()),
            ("offset".into(), offset.to_string()),
        ]);
        let expected = page(&rows, Path::new("not-opened"), &params).unwrap();
        assert_eq!(
            packed.page(Path::new("not-opened"), &params).unwrap(),
            expected
        );
    }
}

#[test]
fn t3_fallback_requires_one_unambiguous_root() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("test.sqlite");
    let db = Connection::open(&path).unwrap();
    db.execute_batch(r#"
        CREATE TABLE orchestration_v2_projection_subagents(parent_node_id,provider_thread_id,origin,thread_id);
        CREATE TABLE orchestration_v2_projection_nodes(node_id,provider_thread_id,kind,thread_id);
        CREATE TABLE orchestration_v2_projection_provider_threads(provider_thread_id,provider,payload_json,thread_id,owner_node_id);
        INSERT INTO orchestration_v2_projection_nodes VALUES ('n',NULL,'root_turn','thread');
        INSERT INTO orchestration_v2_projection_subagents VALUES ('n','c','app_owned','thread');
        INSERT INTO orchestration_v2_projection_provider_threads VALUES
          ('p','codex','{"nativeThreadRef":{"nativeId":"parent"}}','thread',NULL),
          ('c','claudeAgent','{"nativeThreadRef":{"nativeId":"child"}}','thread','n');
    "#).unwrap();
    assert_eq!(t3_edges(&path).len(), 1);
    db.execute_batch("INSERT INTO orchestration_v2_projection_provider_threads VALUES ('x','codex','{}','thread',NULL);").unwrap();
    assert!(t3_edges(&path).is_empty());
}
