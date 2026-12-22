from copy import deepcopy

from src.parsers.session_groups import group_sessions


def _session(tool, session_id, *, activity="2026-12-01T10:00:00Z", **metrics):
    return {
        "id": session_id,
        "tool": tool,
        "model": f"{tool}-model",
        "title": f"Title of {session_id}",
        "activity_at": activity,
        "uncached_input": 10,
        "cached_input": 0,
        "total_input": 10,
        "total_tokens": 20,
        "output": 10,
        "call_count": 1,
        "cost_available": True,
        "cost_cached_usd": 0.0000144,
        "cost_uncached_usd": 0.000045,
        "savings_usd": 0.00003,
        **metrics,
    }


def test_nested_cross_provider_sessions_roll_up_to_driver_and_provider_totals():
    driver = ("codex", "shared-id")
    agy = ("antigravity", "shared-id")
    claude_first = ("claude-code", "claude-1")
    claude_second = ("claude-code", "claude-2")
    codex = ("codex", "codex-child")
    sessions = [
        _session(*agy, activity="2026-12-01T14:00:00+02:00", token_source="estimated"),
        _session(*claude_first, uncached_input=0, cached_input=70, cache_write=20,
                 total_input=90, total_tokens=100, cache_hit_rate=77.78,
                 cost_available=False, cost_cached_usd=999),
        _session(*driver, usage_events=[{"private": 1}], metadata={"private": 2},
                 _usage_bounds={"private": 3}, cost_source="reported"),
        _session(*claude_second, model="sonnet"),
        _session(*codex, activity="2026-12-01T11:30:00Z"),
    ]
    original = deepcopy(sessions)
    parents = {agy: codex, codex: driver, claude_first: agy, claude_second: driver}

    [group] = group_sessions(sessions, parents, lambda _: {})

    assert sessions == original
    assert (group["tool"], group["id"], group["title"], group["model"]) == (
        *driver, "Title of shared-id", "codex-model",
    )
    assert group["activity_at"] == "2026-12-01T14:00:00+02:00"
    assert (group["total_tokens"], group["call_count"], group["cache_hit_rate"]) == (180, 5, 53.85)
    assert group["total_input"] == 130
    assert group["cache_write"] == 20
    assert (group["token_source"], group["estimated"]) == ("mixed", False)
    assert (group["cost_available"], group["cost_partial"], group["cost_cached_usd"]) == (
        True, True, 0.000058,
    )
    assert group["cost_cached_usd"] == group["total_cost_usd"]
    assert not {"usage_events", "metadata", "_usage_bounds", "cost_source"} & group.keys()

    rows = group["breakdown"]
    assert [row["title"] for row in rows] == [
        "Driver", "Claude subagents", "Codex subagents", "agy subagents",
    ]
    assert [row["total_tokens"] for row in rows] == [20, 120, 20, 20]
    assert [row["tool"] for row in rows] == ["codex", "claude-code", "codex", "antigravity"]
    assert all("id" not in row for row in rows)
    assert all("model" not in row for row in rows[1:])
    assert rows[1]["cost_partial"] is True
    assert rows[3]["estimated"] is True


def test_inactive_driver_is_looked_up_in_bulk_and_query_matches_any_member():
    driver = ("antigravity", "inactive")
    intermediate = ("codex", "inactive-bridge")
    child = ("claude-code", "child")
    sessions = [_session(*child, title="needle", cost_available=False)]
    calls = []

    def lookup(keys):
        calls.append(set(keys))
        return {driver: _session(*driver, title="Driver title", total_tokens=900)}

    parents = {child: intermediate, intermediate: driver}
    for query in ("NeEdLe", "driver TITLE", "antigravity-model", "inactive"):
        [group] = group_sessions(sessions, parents, lookup, query=query)
        assert group["id"] == "inactive"
        assert group["total_tokens"] == 20
        assert group["activity_at"] == "2026-12-01T10:00:00Z"
        assert group["cost_available"] is False
        assert group["cost_partial"] is False
        assert group["cost_cached_usd"] == 0
        assert [(row["title"], row["tool"], row["total_tokens"]) for row in group["breakdown"]] == [
            ("Claude subagents", "claude-code", 20),
        ]
    assert calls == [{driver, intermediate}] * 4
    assert group_sessions(sessions, parents, lookup, query="No match") == []


def test_keeps_orphans_and_cycles_visible_and_uses_furthest_known_ancestor():
    first, second, cycle_leaf, orphan, standalone, child, fallback, missing = [
        ("codex", session_id)
        for session_id in ("first", "second", "cycle-leaf", "orphan", "standalone",
                           "child", "fallback", "missing")
    ]
    sessions = [
        _session(*first),
        _session(*second),
        _session(*cycle_leaf),
        _session(*orphan, activity="2026-12-01T12:15:00+02:00"),
        _session(*standalone, activity="2026-12-01T10:30:00Z"),
        _session(*child),
        _session(*fallback),
    ]
    parents = {first: second, second: first, cycle_leaf: first, orphan: missing,
               child: fallback, fallback: missing}

    grouped = group_sessions(sessions, parents, lambda _: {})

    assert [row["id"] for row in grouped[:2]] == ["standalone", "orphan"]
    assert {row["id"]: row["total_tokens"] for row in grouped} == {
        "first": 20, "second": 20, "cycle-leaf": 20, "orphan": 20, "standalone": 20,
        "fallback": 40,
    }
    assert sum(row["total_tokens"] for row in grouped) == 140


def test_session_without_subagents_has_empty_breakdown():
    standalone = ("codex", "standalone")
    sessions = [_session(*standalone, model="gpt-5.4")]

    [group] = group_sessions(sessions, {}, lambda _: {})

    assert (group["tool"], group["id"], group["model"], group["total_tokens"]) == (
        "codex", "standalone", "gpt-5.4", 20,
    )
    assert group["breakdown"] == []


def test_filtered_out_driver_with_subagents_omits_driver_row_from_breakdown():
    driver = ("claude-code", "driver-session")
    codex_child = ("codex", "codex-child")
    agy_child = ("antigravity", "agy-child")
    sessions = [
        _session(*codex_child, total_tokens=30),
        _session(*agy_child, total_tokens=50),
    ]
    parents = {codex_child: driver, agy_child: driver}

    def lookup(keys):
        assert keys == {driver}
        return {driver: _session(*driver, title="Driver Title", model="claude-opus-4-6", total_tokens=500)}

    [group] = group_sessions(sessions, parents, lookup)

    assert (group["tool"], group["id"], group["title"], group["model"]) == (
        "claude-code", "driver-session", "Driver Title", "claude-opus-4-6",
    )
    assert group["total_tokens"] == 80
    assert [(row["title"], row["tool"], row["total_tokens"]) for row in group["breakdown"]] == [
        ("Codex subagents", "codex", 30),
        ("agy subagents", "antigravity", 50),
    ]
    assert not any(row["title"] == "Driver" for row in group["breakdown"])


def test_opt_in_children_include_individual_nested_sessions_and_preserve_defaults():
    driver = ("codex", "driver")
    child = ("codex", "child")
    nested = ("claude-code", "nested")
    agy = ("antigravity", "agy")
    fourth = ("codex", "fourth")
    sessions = [
        _session(*driver, total_tokens=5),
        _session(*child, activity="2026-12-01T14:00:00Z", total_tokens=30,
                 metadata={"private": True}, usage_events=[{"private": True}]),
        _session(*nested, activity="2026-12-01T13:00:00Z", total_tokens=40),
        _session(*agy, activity="2026-12-01T12:00:00Z", total_tokens=50),
        _session(*fourth, activity="2026-12-01T11:00:00Z", total_tokens=60,
                 title="Unique needle"),
    ]
    parents = {child: driver, nested: child, agy: nested, fourth: driver}
    [default] = group_sessions(sessions, parents, lambda _: {})
    [group] = group_sessions(sessions, parents, lambda _: {}, include_children=True)
    assert "children" not in default
    assert {k: v for k, v in group.items() if k != "children"} == default
    assert group["total_tokens"] == 185
    assert [(c["tool"], c["id"], c["total_tokens"]) for c in group["children"]] == [
        ("codex", "child", 30), ("claude-code", "nested", 40),
        ("antigravity", "agy", 50), ("codex", "fourth", 60),
    ]
    assert all(not ({"metadata", "usage_events", "_usage_bounds"} & c.keys())
               for c in group["children"])
    [matched] = group_sessions(sessions, parents, lambda _: {}, query="NEEDLE", include_children=True)
    assert matched["children"][0]["id"] == "fourth"
    assert len(matched["children"]) == 4


def test_child_order_is_deterministic_and_duplicate_ids_roll_up():
    driver = ("codex", "driver")
    a, b = ("claude-code", "a"), ("codex", "b")
    sessions = [_session(*driver), _session(*b, total_tokens=2),
                _session(*a, total_tokens=3), _session(*b, total_tokens=4)]
    parents = {a: driver, b: driver}
    [group] = group_sessions(sessions, parents, lambda _: {}, include_children=True)
    assert [(c["tool"], c["id"], c["total_tokens"]) for c in group["children"]] == [
        ("claude-code", "a", 3), ("codex", "b", 6),
    ]


def test_codex_parent_without_usage_identity_is_resolved_from_thread_metadata(tmp_path, monkeypatch):
    import sqlite3

    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    with sqlite3.connect(tmp_path / "state_5.sqlite") as db:
        db.execute("CREATE TABLE threads (id TEXT, title TEXT, model TEXT)")
        db.execute("INSERT INTO threads VALUES (?, ?, ?)", ("parent", "Main session", "gpt-main"))
    parent, child = ("codex", "parent"), ("codex", "child")
    [default] = group_sessions([_session(*child)], {child: parent}, lambda _: {})
    assert (default["id"], default["title"]) == ("parent", "Main session")
    assert "children" not in default
    [group] = group_sessions([_session(*child)], {child: parent}, lambda _: {}, include_children=True)
    assert (group["id"], group["title"], group["model"]) == ("parent", "Main session", "gpt-main")
    assert group["total_tokens"] == 20
    assert [row["id"] for row in group["children"]] == ["child"]
