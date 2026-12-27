"""The first HTTP response must describe the same usage as the detailed dashboard."""
from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import src.app as app
from scripts.benchmark_startup import BILL, DETAILS, landing_from_summary
from src import usage_store
from src.parsers import aggregator, landing
from src.parsers.contracts import TokenUsage, UsageEvent, UsageSession
from src.usage_store import write_usage_sessions
from test_bill_first_coverage import _freeze_clock, _seed_parity_fixture
from test_store_read_path import TestClient

NOW = datetime(2026, 12, 17, 5, 30, tzinfo=timezone.utc)


@pytest.fixture
def client(monkeypatch):
    _freeze_clock(monkeypatch, NOW, "Asia/Kolkata")
    app.active_pricing_payload(refresh=False)
    monkeypatch.setattr(app, "refresh_pricing", lambda: None)
    with TestClient(app.app) as client:
        yield client
    aggregator._MONTH_CACHE_WRITER.submit(lambda: None).result(timeout=10)


@pytest.fixture
def usage_queries(monkeypatch):
    queries = []
    connect = usage_store._connect_read_only

    def traced(path):
        connection = connect(path)
        connection.set_trace_callback(queries.append)
        return connection

    monkeypatch.setattr(usage_store, "_connect_read_only", traced)
    return queries


def _write_calls():
    before = NOW.replace(day=1, hour=0, minute=0) - timedelta(hours=6)
    usage = TokenUsage(input_tokens=1200, cached_input_tokens=450, output_tokens=120, reasoning_output_tokens=30)
    events = [
        UsageEvent(timestamp=before, usage=usage, model="gpt-5.5", event_id="old"),
        UsageEvent(timestamp=before + timedelta(hours=1), usage=usage, model="gpt-5.5",
                   event_id="resp_first", metadata={"service_tier": "priority"}),
        UsageEvent(timestamp=NOW - timedelta(minutes=10), usage=usage, model="gpt-6-luna",
                   event_id="resp_second", metadata={"request_input_tokens": 300000}),
    ]
    write_usage_sessions("codex", [UsageSession(
        id="private-session", title="private-title", tool="codex", provider="codex", model="mixed",
        created_at=before, activity_at=events[-1].timestamp, events=events, call_count=3,
    )])
    usage = TokenUsage(input_tokens=300, cached_input_tokens=12, output_tokens=80,
                       cache_write_tokens=120, cache_write_5m_tokens=45, cache_write_1h_tokens=75)
    write_usage_sessions("claude-code", [UsageSession(
        id="claude", tool="claude-code", provider="claude", model="claude-sonnet-4-5",
        created_at=NOW, activity_at=NOW, usage=usage, events=[
            UsageEvent(timestamp=NOW, usage=usage, model="claude-sonnet-4-5", event_id="c"),
        ], call_count=1,
    )])


def _assert_matches(client):
    bill = client.get(BILL).json()
    details = client.get(DETAILS).json()
    assert bill["summary"] == details["summary"]
    assert bill["landing"] == landing_from_summary(details)
    assert bill["analytics"] == {key: details["analytics"][key] for key in bill["analytics"]}
    assert "private-" not in str(bill)
    assert "sessions" not in bill and "pricing" not in bill
    return bill


def test_first_request_includes_exact_tiered_receipt_and_calendar(client):
    _write_calls()
    bill = _assert_matches(client)
    assert bill["summary"]["call_count"] == 3
    assert bill["landing"]["timeline"][0]["call_count"] == 1
    assert len(bill["landing"]["models"]) == 3
    aggregator._MONTH_CACHE_WRITER.submit(lambda: None).result(timeout=10)
    cache = Path(os.environ["XDG_CACHE_HOME"]) / "ai-usage-dashboard" / "priced-month.cache"
    assert cache.read_bytes().startswith(b"landing-")
    assert b"private-" not in cache.read_bytes()


def test_first_request_respects_in_place_corrections(client):
    _write_calls()
    bill = client.get(BILL).json()
    aggregator._MONTH_CACHE_WRITER.submit(lambda: None).result(timeout=10)
    with sqlite3.connect(os.environ["AI_USAGE_DB_PATH"]) as connection:
        connection.execute("UPDATE token_events SET input_tokens=input_tokens+10, total_tokens=total_tokens+10 "
                           "WHERE event_id = 'resp_first'")
    updated = _assert_matches(client)
    assert updated["summary"]["total_tokens"] == bill["summary"]["total_tokens"] + 10


def test_irregular_and_unpriced_sessions_use_the_same_landing_contract(client):
    _seed_parity_fixture(Path(os.environ["AI_USAGE_DB_PATH"]), NOW)
    _assert_matches(client)


def test_cached_landing_recomputes_projection_when_clock_moves(client, monkeypatch):
    _write_calls()
    first = client.get(BILL).json()
    aggregator._MONTH_CACHE_WRITER.submit(lambda: None).result(timeout=10)
    _freeze_clock(monkeypatch, NOW + timedelta(hours=3), "Asia/Kolkata")
    later = _assert_matches(client)
    assert later["summary"] == first["summary"]
    assert later["landing"] == first["landing"]
    assert later["analytics"]["monthly_projection_usd"] < first["analytics"]["monthly_projection_usd"]


def test_page_reload_reuses_month_history_across_minutes(client, monkeypatch, usage_queries):
    _write_calls()
    first = _assert_matches(client)
    aggregator._MONTH_CACHE_WRITER.submit(lambda: None).result(timeout=10)
    usage_queries.clear()
    _freeze_clock(monkeypatch, NOW + timedelta(minutes=2), "Asia/Kolkata")
    later = client.get(BILL).json()
    assert later["summary"] == first["summary"]
    assert later["landing"] == first["landing"]
    assert later["analytics"]["monthly_projection_usd"] < first["analytics"]["monthly_projection_usd"]
    assert not [sql for sql in usage_queries if "FROM token_events" in sql or "FROM sessions" in sql]


def test_prewarm_passes_unsupported_month_to_regular_pricing_once(client, usage_queries):
    _write_calls()
    with sqlite3.connect(os.environ["AI_USAGE_DB_PATH"]) as connection:
        connection.execute("UPDATE token_events SET metadata_json = ? WHERE event_id = 'resp_second'",
                           ('{"service_tier":"unknown"}',))
    landing.prewarm()
    # The server must still read and price full records, but must not repeat
    # the projected event reads that already found the unsupported call.
    projected = {sql for sql in usage_queries if "FROM token_events " in sql and "step_index" in sql}
    assert projected
    usage_queries.clear()
    app._prewarm_usage_caches()
    assert projected.isdisjoint(usage_queries)
    assert _assert_matches(client)["summary"]["call_count"] == 3


def test_store_correction_between_prewarms_retries_projection(client):
    _write_calls()
    with sqlite3.connect(os.environ["AI_USAGE_DB_PATH"]) as connection:
        connection.execute("UPDATE token_events SET metadata_json = ? WHERE event_id = 'resp_second'",
                           ('{"service_tier":"unknown"}',))
    landing.prewarm()
    with sqlite3.connect(os.environ["AI_USAGE_DB_PATH"]) as connection:
        connection.execute("UPDATE token_events SET metadata_json = '{}' WHERE event_id = 'resp_second'")
    _assert_matches(client)
    aggregator._MONTH_CACHE_WRITER.submit(lambda: None).result(timeout=10)
    cache = Path(os.environ["XDG_CACHE_HOME"]) / "ai-usage-dashboard" / "priced-month.cache"
    assert cache.read_bytes().startswith(b"landing-")


def test_no_future_calls_can_enter_an_unchanged_restart_snapshot(client, monkeypatch):
    _write_calls()
    _freeze_clock(monkeypatch, NOW - timedelta(minutes=2), "Asia/Kolkata")
    before = _assert_matches(client)
    assert before["summary"]["call_count"] == 2
    _freeze_clock(monkeypatch, NOW, "Asia/Kolkata")
    assert _assert_matches(client)["summary"]["call_count"] == 3


def test_empty_store_keeps_the_meter_and_calendar_consistent(client):
    write_usage_sessions("codex", [])
    data = _assert_matches(client)
    assert not data["landing"]["models"]
    assert data["summary"]["total_tokens"] == 0


def test_isolated_read_preserves_session_rows_and_revision(client, monkeypatch):
    import concurrent.futures

    _write_calls()
    # Use the exact same workload on interpreters and on older Python versions.
    monkeypatch.setattr(aggregator, "_PARALLEL_MIN_EVENTS", 1)
    reference = aggregator.get_tool_usage(time_range="month", include_cost_breakdown=True)
    aggregator._SESSION_CACHE.clear()
    aggregator._SESSION_ENTRY_CACHE.clear()
    bill = client.get(BILL).json()
    assert bill["summary"] == reference["summary"]
    if hasattr(concurrent.futures, "InterpreterPoolExecutor") and (os.cpu_count() or 1) > 1:
        assert landing._preparing is not None
    assert aggregator.get_tool_usage(time_range="month", include_cost_breakdown=True) == reference
    assert landing._preparing is None
    with sqlite3.connect(os.environ["AI_USAGE_DB_PATH"]) as connection:
        connection.execute("UPDATE token_events SET cached_input_tokens=cached_input_tokens-1 "
                           "WHERE event_id='resp_second'")
    assert _assert_matches(client)["summary"]["cached_input"] == reference["summary"]["cached_input"] - 1


def test_projection_still_works_without_isolated_interpreters(client, monkeypatch):
    import concurrent.futures

    monkeypatch.setattr(aggregator, "_PARALLEL_MIN_EVENTS", 1)
    monkeypatch.setattr(concurrent.futures, "InterpreterPoolExecutor", None, raising=False)
    _write_calls()
    _assert_matches(client)
    aggregator._MONTH_CACHE_WRITER.submit(lambda: None).result(timeout=10)
    cache = Path(os.environ["XDG_CACHE_HOME"]) / "ai-usage-dashboard" / "priced-month.cache"
    assert cache.read_bytes().startswith(b"landing-")


def test_legacy_non_integer_counters_follow_standard_normalization(client):
    _write_calls()
    with sqlite3.connect(os.environ["AI_USAGE_DB_PATH"]) as connection:
        connection.execute("UPDATE token_events SET input_tokens=input_tokens+0.25, "
                           "total_tokens=total_tokens+0.25 WHERE event_id='resp_first'")
    assert _assert_matches(client)["summary"]["call_count"] == 3
