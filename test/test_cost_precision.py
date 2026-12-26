"""Rounding a displayed amount must not change the inputs to a larger total."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest

from src.parsers import aggregator, session_lineage
from src.parsers.codex import parse_codex_usage
from src.parsers.contracts import CostEstimate, TokenUsage, UsageEvent, UsageSession
from src.parsers.routing_simulator import simulate_model_routing
from src.pricing import PricingCatalog, calculate_event_cost_strict
from src.usage_store import write_usage_sessions

NOW = datetime(2026, 10, 12, 12, tzinfo=timezone.utc)
MODEL = "gpt-6-luna"


def _session(session_id, calls, *, spanning=False):
    events = [
        UsageEvent(
            timestamp=NOW - timedelta(hours=1), model=MODEL,
            usage=TokenUsage(input_tokens=2, cached_input_tokens=1), event_id=f"{session_id}-{i}",
        )
        for i in range(calls)
    ]
    if spanning:
        events.insert(0, UsageEvent(
            timestamp=NOW - timedelta(days=30), model=MODEL,
            usage=TokenUsage(input_tokens=10_000), event_id=f"{session_id}-old",
        ))
    return UsageSession(
        id=str(session_id), tool="codex", model=MODEL, created_at=events[0].timestamp,
        activity_at=events[-1].timestamp, events=events,
    )


def _single_call(session_id, tokens, *, days_ago=1, model=MODEL, reported=None):
    when = NOW - timedelta(days=days_ago)
    event = UsageEvent(
        timestamp=when, model=model, event_id=session_id, usage=TokenUsage(input_tokens=tokens),
        cost=CostEstimate(source="reported", reported_usd=reported) if reported is not None else None,
    )
    return UsageSession(
        id=session_id, tool="codex", model=model, created_at=when, activity_at=when, events=[event],
    )


@pytest.mark.parametrize(("sessions", "spanning"), [(1, False), (100, False), (100, True)])
def test_tiny_charges_survive_call_and_session_boundaries(monkeypatch, sessions, spanning):
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    write_usage_sessions("codex", [_session(i, 100 // sessions, spanning=spanning) for i in range(sessions)])
    # 100 fresh tokens at $0.10/M and 100 cache reads at $0.01/M.
    result = aggregator.get_tool_usage(time_range="month", now=NOW, include_cost_breakdown=True)
    summary = result["summary"]
    assert summary["cost_cached_usd"] == 0.000011
    assert summary["cost_uncached_usd"] == 0.000020
    assert summary["savings_usd"] == 0.000009
    assert summary["cost_split_usd"] == pytest.approx({
        "input": 0.000010, "cache_read": 0.000001, "cache_write": 0, "output": 0,
    })
    assert result["models"][0]["est_cost_cached_usd"] == summary["cost_cached_usd"]
    assert result["timeline"][-1]["cost_cached_usd"] == summary["cost_cached_usd"]
    assert result["analytics"]["comparison"]["current"]["cost_cached_usd"] == summary["cost_cached_usd"]
    bill = aggregator.get_tool_usage(
        time_range="month", now=NOW, include_sessions=False, include_cost_breakdown=True,
        defer=("comparison", "heatmap", "session_groups"), _bill_only=True,
    )
    assert bill["summary"] == summary


def test_grouped_session_sums_submicrodollar_members_before_rounding(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(session_lineage, "_PARENTS_CACHE", None)
    with closing(sqlite3.connect(tmp_path / "state_5.sqlite")) as db, db:
        db.execute("CREATE TABLE thread_spawn_edges (parent_thread_id TEXT, child_thread_id TEXT)")
        db.executemany("INSERT INTO thread_spawn_edges VALUES ('0', ?)", [(str(i),) for i in range(1, 10)])
    write_usage_sessions("codex", [_session(i, 1) for i in range(10)])
    page = aggregator.get_tool_sessions(
        time_range="custom", start="2026-10-11", end="2026-10-13", grouped=True,
    )
    [group] = page["sessions"]
    assert group["cost_cached_usd"] == 0.000001
    assert group["call_count"] == 10


def test_compare_unrounded_periods_and_project_unrounded_spend():
    write_usage_sessions("codex", [
        _single_call("previous", 4, days_ago=10),
        _single_call("current", 6),
    ])
    analytics = aggregator.get_tool_usage(time_range="7d", now=NOW)["analytics"]
    comparison = analytics["comparison"]
    # The two display values straddle the rounding threshold, but the
    # increase is only $0.0000002 on a $0.0000004 base.
    assert comparison["change_pct"]["cost_cached_usd"] == 50.0
    assert comparison["change_pct"]["cost_per_session_usd"] == 50.0
    assert comparison["delta"]["cost_cached_usd"] == 0
    assert comparison["delta"]["cost_per_session_usd"] == 0
    assert analytics["projected_30d_usd"] == 0.000003


def test_model_mix_uses_unrounded_model_subtotals():
    write_usage_sessions("codex", [
        _single_call(f"{days}-{i}", 4, days_ago=days, model=f"model-{days}-{i}", reported=cost)
        for days, cost in ((10, 0.0000004), (1, 0.0000008))
        for i in range(10)
    ])
    comparison = aggregator.get_tool_usage(time_range="7d", now=NOW)["analytics"]["comparison"]
    assert comparison["delta"]["cost_cached_usd"] == 0.000004
    components = comparison["decomposition"]["components"]
    assert components["model_mix"] == 0.000004
    assert components["other"] == 0


def test_bill_projects_before_rounding_month_to_date(monkeypatch):
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    write_usage_sessions("codex", [_single_call("current", 4)])
    bill = aggregator.get_tool_usage(
        time_range="month", now=NOW, include_sessions=False, include_cost_breakdown=True,
        defer=("comparison", "heatmap", "session_groups"), _bill_only=True,
    )
    assert bill["summary"]["cost_cached_usd"] == 0
    assert bill["analytics"]["monthly_projection_usd"] == 0.000001


@pytest.mark.parametrize(("calls", "tokens", "expected"), [
    (5, 1, 0.0),
    (15, 1, 0.000002),
    (23, 100_005, 0.230012),
])
@pytest.mark.parametrize("split", [False, True])
def test_half_microdollar_ties_are_independent_of_call_boundaries(calls, tokens, expected, split):
    counts = [tokens] * calls if split else [tokens * calls]
    write_usage_sessions("codex", [_single_call(str(i), count) for i, count in enumerate(counts)])
    result = aggregator.get_tool_usage(time_range="7d", now=NOW)
    # The input rows still carry the exact half that the final display rounds away.
    raw_cost = sum(row["cost_cached_usd"] for row in result["sessions"])
    assert raw_cost == pytest.approx(calls * tokens * 0.10 / 1_000_000, abs=1e-15)
    assert result["summary"]["cost_cached_usd"] == expected
    assert result["models"][0]["est_cost_cached_usd"] == expected
    comparison = result["analytics"]["comparison"]
    assert comparison["delta"]["cost_cached_usd"] == expected
    assert sum(comparison["decomposition"]["components"].values()) == expected


def test_codex_rollup_rounds_after_pricing_separate_calls(tmp_path):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    rows = [{"timestamp": NOW.isoformat(), "type": "session_meta", "payload": {"model": MODEL}}]
    for i in range(5):
        rows.append({
            "timestamp": (NOW + timedelta(seconds=i)).isoformat(),
            "type": "token_usage_record", "payload": {"usage": {"input_tokens": 1}},
        })
    (sessions / "rollout-tiny.jsonl").write_text("\n".join(map(json.dumps, rows)) + "\n")
    result = parse_codex_usage(tmp_path)
    assert result["summary"]["call_count"] == 5
    assert result["sessions"][0]["cost_cached_usd"] == pytest.approx(0.0000005)
    assert result["summary"]["cost_cached_usd"] == 0
    assert result["models"][0]["est_cost_cached_usd"] == 0


def test_tier_applies_before_rounding_the_cost_and_split():
    cost = calculate_event_cost_strict(
        MODEL, 1, 1, 0, provider="codex", service_tier="priority", include_cost_breakdown=True,
    )
    assert cost["cost_cached_usd"] == pytest.approx(0.00000022)
    assert cost["savings_usd"] == pytest.approx(0.00000018)
    assert cost["_cost_split_usd"] == pytest.approx((0.00000002, 0, 0.0000002, 0))


@pytest.mark.parametrize(("calls", "baseline", "target", "delta"), [
    (1000, 0.0001, 0.0002, 0.0001),
    (5, 0, 0.000001, 0),
])
def test_simulator_aggregates_small_source_and_destination_charges(calls, baseline, target, delta):
    catalog = PricingCatalog()
    for name, price in (("source", 0.10), ("target", 0.20)):
        catalog.register("codex", name, uncached_input=price, cached_input=0, output=0)
    result = simulate_model_routing(
        [{"id": "tiny", "tool": "codex", "model": "source", "uncached_input": calls,
          "total_tokens": calls, "call_count": calls,
          "usage_events": [{"model": "source", "input_tokens": 1, "total_tokens": 1} for _ in range(calls)]}],
        source_model="source", destination_model="target", catalog=catalog,
    )
    assert result["baseline_cost_usd"] == baseline
    assert result["simulated_cost_usd"] == target
    assert result["cost_delta_usd"] == delta
