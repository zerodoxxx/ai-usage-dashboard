"""Response/session caching and pricing-resolution memoization."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
from threading import Barrier, Event
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

import src.app as app_module
from src.parsers import aggregator
from src.pricing import PricingCatalog, PricingRates
from src.usage_store import write_usage_sessions
from test_store_read_path import TestClient, _get_revalidated_usage, _make_session


def _usage(client, query: str = "tool=codex&time_range=all") -> dict:
    response = client.get(f"/api/usage?{query}")
    assert response.status_code == 200
    return response.json()


@pytest.fixture
def cached_usage(monkeypatch):
    monkeypatch.setattr(app_module, "refresh_pricing", lambda: None)
    real_key = app_module.usage_cache_key

    def fixed_minute(*args):
        key = real_key(*args)
        return key._replace(minute=1) if key is not None else None

    monkeypatch.setattr(app_module, "usage_cache_key", fixed_minute)
    write_usage_sessions("codex", [_make_session(
        "codex", "cache-1", "One", "gpt-6-luna",
        input_tokens=1_000, cached_tokens=0, output_tokens=100, reported_cost=0.5,
    )])
    with TestClient(app_module.app) as client:
        before = _usage(client)
        assert len(before["sessions"]) == 1
        yield client, before


@pytest.fixture
def changed_usage(cached_usage):
    write_usage_sessions("codex", [_make_session(
        "codex", "cache-2", "Two", "gpt-6-luna",
        input_tokens=2_000, cached_tokens=0, output_tokens=200, reported_cost=0.7,
    )])
    return cached_usage


def _refresh_job():
    with app_module._USAGE_RESPONSE_CACHE_LOCK:
        (job,) = app_module._USAGE_RESPONSE_JOBS.values()
    return job


@contextmanager
def _blocked_refresh(monkeypatch, *, error=None):
    started, release = Event(), Event()
    real_usage = app_module.get_tool_usage

    def held_usage(*args, **kwargs):
        started.set()
        assert release.wait(timeout=5), "Timed out waiting to release the refresh"
        if error is not None:
            raise error
        return real_usage(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(app_module, "get_tool_usage", held_usage)
        try:
            yield started, release
        finally:
            with app_module._USAGE_RESPONSE_CACHE_LOCK:
                jobs = tuple(app_module._USAGE_RESPONSE_JOBS.values())
            release.set()
            for job in jobs:
                job.exception(timeout=5)


def test_cache_hit_skips_recomputation(monkeypatch, cached_usage) -> None:
    client, before = cached_usage
    build = Mock(wraps=app_module.get_tool_usage)
    submit = Mock(wraps=app_module._USAGE_REFRESH_POOL.submit)
    monkeypatch.setattr(app_module, "get_tool_usage", build)
    monkeypatch.setattr(app_module._USAGE_REFRESH_POOL, "submit", submit)
    assert _usage(client) == before
    build.assert_not_called()
    submit.assert_not_called()


def test_changed_inputs_return_stale_while_recompute_is_blocked(monkeypatch, changed_usage) -> None:
    client, before = changed_usage
    with _blocked_refresh(monkeypatch) as (started, _release):
        assert _usage(client) == before
        assert started.wait(timeout=5)
        assert not _refresh_job().done()


def test_concurrent_stale_requests_start_one_recompute(monkeypatch, changed_usage) -> None:
    client, before = changed_usage
    submit = Mock(wraps=app_module._USAGE_REFRESH_POOL.submit)
    monkeypatch.setattr(app_module._USAGE_REFRESH_POOL, "submit", submit)
    ready = Barrier(8)

    def request_usage():
        ready.wait(timeout=5)
        return _usage(client)

    with _blocked_refresh(monkeypatch) as (started, _release), ThreadPoolExecutor(max_workers=8) as clients:
        responses = [clients.submit(request_usage) for _ in range(8)]
        assert all(response.result(timeout=5) == before for response in responses)
        assert started.wait(timeout=5)
        submit.assert_called_once()


def test_next_request_returns_fresh_data_after_recompute(monkeypatch, changed_usage) -> None:
    client, before = changed_usage
    with _blocked_refresh(monkeypatch) as (started, release):
        assert _usage(client) == before
        assert started.wait(timeout=5)
        job = _refresh_job()
        release.set()
        job.result(timeout=5)

        after = _usage(client)
        assert len(after["sessions"]) == len(before["sessions"]) + 1
        assert after["summary"]["total_cost_usd"] != before["summary"]["total_cost_usd"]


def test_failed_recompute_keeps_stale_data_and_next_request_retries(monkeypatch, caplog, changed_usage) -> None:
    client, before = changed_usage
    failure = RuntimeError("refresh failed in test")
    with _blocked_refresh(monkeypatch, error=failure) as (started, release):
        assert _usage(client) == before
        assert started.wait(timeout=5)
        job = _refresh_job()
        release.set()
        assert job.exception(timeout=5) is failure
        assert "Usage cache refresh failed for tool=codex time_range=all" in caplog.text

    with _blocked_refresh(monkeypatch) as (started, release):
        assert _usage(client) == before
        assert started.wait(timeout=5)
        retry = _refresh_job()
        release.set()
        retry.result(timeout=5)
        assert len(_usage(client)["sessions"]) == len(before["sessions"]) + 1


def test_cache_is_keyed_by_database_path(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(app_module, "refresh_pricing", lambda: None)
    app_module._USAGE_RESPONSE_CACHE.clear()
    aggregator._SESSION_CACHE.clear()
    write_usage_sessions("codex", [_make_session("codex", "path-a", "A", "gpt-6-luna",
                                                 input_tokens=10, cached_tokens=0, output_tokens=1, reported_cost=0.1)])
    with TestClient(app_module.app) as client:
        assert len(_usage(client)["sessions"]) == 1
        monkeypatch.setenv("AI_USAGE_DB_PATH", str(tmp_path / "other.db"))
        assert _usage(client)["sessions"] == []
        write_usage_sessions("codex", [_make_session("codex", "path-b", "B", "gpt-6-luna",
                                                     input_tokens=3, cached_tokens=0, output_tokens=2)])
        assert [session["id"] for session in _usage(client)["sessions"]] == ["path-b"]


@pytest.fixture
def aggregation_clock(monkeypatch):
    class Clock(datetime):
        current = datetime(2026, 7, 15, 23, 59, tzinfo=ZoneInfo("Asia/Kolkata"))

        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz) if tz is not None else cls.current.replace(tzinfo=None)

    monkeypatch.setenv("AI_USAGE_TIMEZONE", "Asia/Kolkata")
    monkeypatch.setattr(aggregator, "datetime", Clock)
    app_module.active_pricing_payload(refresh=False)
    monkeypatch.setattr(app_module, "refresh_pricing", lambda: None)
    return Clock


def _session_at(session_id, timestamp):
    session = _make_session(
        "codex", session_id, session_id, "gpt-6-luna",
        input_tokens=1_000, cached_tokens=0, output_tokens=100, reported_cost=0.5,
    )
    session.created_at = session.start_time = session.end_time = session.activity_at = timestamp
    session.events[0].timestamp = timestamp
    return session


def test_all_time_reuses_aggregation_across_minutes(monkeypatch, aggregation_clock):
    aggregation_clock.current -= timedelta(hours=1)
    write_usage_sessions("codex", [_session_at("first", aggregation_clock.current - timedelta(days=2))])
    aggregate = Mock(wraps=aggregator._aggregate_usage_history)
    monkeypatch.setattr(aggregator, "_aggregate_usage_history", aggregate)
    client = TestClient(app_module.app)
    before = _usage(client)

    aggregation_clock.current += timedelta(minutes=1)
    after = _get_revalidated_usage(client, "/api/usage?tool=codex&time_range=all", monkeypatch).json()

    aggregate.assert_called_once()
    before_analytics, after_analytics = before["analytics"], after["analytics"]
    assert after_analytics["window_end"] == aggregation_clock.current.isoformat()
    assert after_analytics["projected_30d_usd"] < before_analytics["projected_30d_usd"]
    for key in ("window_end", "projected_30d_usd", "monthly_projection_usd"):
        del before_analytics[key], after_analytics[key]
    assert before == after


def test_database_revision_evicts_aggregates_across_tool_views(monkeypatch, aggregation_clock):
    write_usage_sessions("codex", [_session_at("first", aggregation_clock.current)])
    aggregate = Mock(wraps=aggregator._aggregate_usage_history)
    monkeypatch.setattr(aggregator, "_aggregate_usage_history", aggregate)
    aggregator._SESSION_CACHE.clear()
    client = TestClient(app_module.app)
    assert _usage(client)["summary"]["call_count"] == 1
    assert _usage(client, "tool=all&time_range=all")["summary"]["call_count"] == 1
    assert len(aggregator._SESSION_CACHE) == 2

    write_usage_sessions("codex", [_session_at("second", aggregation_clock.current)])
    after = _get_revalidated_usage(client, "/api/usage?tool=codex&time_range=all", monkeypatch).json()

    assert after["summary"]["call_count"] == 2
    assert aggregate.call_count == 3
    assert len(aggregator._SESSION_CACHE) == 1


@pytest.mark.parametrize(("range_query", "aggregation_calls"), [
    ("time_range=all", 1),
    ("time_range=custom&start=2026-07-12&end=2026-07-14", 2),
])
def test_cached_usage_renders_new_local_day(monkeypatch, aggregation_clock, range_query, aggregation_calls):
    write_usage_sessions("codex", [
        _session_at("yesterday", aggregation_clock.current - timedelta(days=1)),
        _session_at("midnight", aggregation_clock.current + timedelta(minutes=1)),
    ])
    aggregate = Mock(wraps=aggregator._aggregate_usage_history)
    monkeypatch.setattr(aggregator, "_aggregate_usage_history", aggregate)
    client = TestClient(app_module.app)
    query = f"tool=codex&{range_query}"
    before = _usage(client, query)
    assert before["heatmap_daily"][-1]["date"] == "2026-07-15"
    assert before["heatmap_daily"][-1]["call_count"] == 0

    aggregation_clock.current += timedelta(minutes=2)
    after = _get_revalidated_usage(client, f"/api/usage?{query}", monkeypatch).json()

    assert aggregate.call_count == aggregation_calls
    assert after["heatmap_daily"][-1]["date"] == "2026-07-16"
    assert after["heatmap_daily"][-1]["call_count"] == 1
    (model_key,) = after["heatmap_by_model"]
    assert after["heatmap_by_model"][model_key][-1]["call_count"] == 1
    if range_query == "time_range=all":
        assert after["timeline"][-1] == after["heatmap_daily"][-1]
        assert after["analytics"]["daily_calls"][-1] == {"date": "2026-07-16", "call_count": 1}
    else:
        assert after["timeline"] == before["timeline"]
        assert after["analytics"] == before["analytics"]


def test_cache_invalidates_when_future_event_becomes_plausible(monkeypatch, aggregation_clock):
    aggregation_clock.current -= timedelta(hours=1)
    write_usage_sessions("codex", [
        _session_at("future", aggregation_clock.current + timedelta(days=1, seconds=30)),
    ])
    aggregate = Mock(wraps=aggregator._aggregate_usage_history)
    monkeypatch.setattr(aggregator, "_aggregate_usage_history", aggregate)
    before = aggregator.get_tool_usage("codex")
    assert sum(row["call_count"] for row in before["hourly_timeline"]) == 0

    aggregation_clock.current += timedelta(minutes=1)
    after = aggregator.get_tool_usage("codex")

    assert aggregate.call_count == 2
    assert sum(row["call_count"] for row in after["hourly_timeline"]) == 1


def test_rolling_range_drops_usage_that_ages_out_between_minutes(monkeypatch, aggregation_clock):
    write_usage_sessions("codex", [
        _session_at("expiring", aggregation_clock.current + timedelta(days=-7, seconds=30)),
    ])
    query = "tool=codex&time_range=7d"
    client = TestClient(app_module.app)
    assert _usage(client, query)["summary"]["call_count"] == 1

    aggregation_clock.current += timedelta(minutes=1)
    after = _get_revalidated_usage(client, f"/api/usage?{query}", monkeypatch).json()

    assert after["summary"]["call_count"] == 0


def test_response_cache_respects_byte_budget(monkeypatch):
    monkeypatch.setattr(app_module, "_USAGE_RESPONSE_CACHE", app_module.OrderedDict())
    monkeypatch.setattr(app_module, "_USAGE_RESPONSE_CACHE_BYTES", 10)

    def cache(view, size):
        key = app_module.UsageCacheKey((view,), (), (), 1)
        app_module._cache_usage_response(app_module._UsageResponse(key, {}, b"x" * size))

    cache("a", 4)
    cache("b", 4)
    cache("c", 6)
    assert list(app_module._USAGE_RESPONSE_CACHE) == [("b",), ("c",)]
    cache("b", 2)
    cache("d", 2)
    assert list(app_module._USAGE_RESPONSE_CACHE) == [("c",), ("b",), ("d",)]
    cache("c", 11)
    assert list(app_module._USAGE_RESPONSE_CACHE) == [("b",), ("d",)]
    assert sum(len(item.body) for item in app_module._USAGE_RESPONSE_CACHE.values()) == 4


def test_resolve_memo_matches_uncached_and_tracks_catalog_changes() -> None:
    catalog = PricingCatalog()
    catalog.register("claude", "claude-sonnet-4", {"uncached_input": 3.0, "cached_input": 0.3, "output": 15.0},
                     aliases=("sonnet",))
    for name, provider in (("claude/sonnet", None), ("sonnet", "claude"), ("nope", None), ("", None)):
        memoized = catalog.resolve(name, provider)
        assert catalog.resolve(name, provider) == memoized
        assert memoized == catalog._resolve_uncached(name, provider) if name else True
    version = catalog.version
    assert catalog.resolve("brand-new").status == "unknown"
    catalog.register("claude", "brand-new", {"uncached_input": 1.0, "cached_input": 0.1, "output": 2.0})
    assert catalog.version != version
    assert catalog.resolve("brand-new").rates == PricingRates(1.0, 0.1, 2.0)
