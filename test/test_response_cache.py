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

    def fixed_minute(*args, **kwargs):
        key = real_key(*args, **kwargs)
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


@pytest.fixture
def defer_store(monkeypatch):
    monkeypatch.setattr(app_module, "refresh_pricing", lambda: None)
    real_key = app_module.usage_cache_key

    def fixed_minute(*args, **kwargs):
        key = real_key(*args, **kwargs)
        return key._replace(minute=1) if key is not None else None

    monkeypatch.setattr(app_module, "usage_cache_key", fixed_minute)
    with app_module._USAGE_RESPONSE_CACHE_LOCK:
        app_module._USAGE_RESPONSE_CACHE.clear()
    write_usage_sessions("codex", [_session("defer-1")])
    return TestClient(app_module.app)


def _poll(client) -> dict:
    return _usage(client, "tool=codex&time_range=all&allow_stale=true")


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


def test_changed_inputs_return_stale_to_polls_while_recompute_is_blocked(monkeypatch, changed_usage) -> None:
    client, before = changed_usage
    with _blocked_refresh(monkeypatch) as (started, _release):
        assert _poll(client) == before
        assert started.wait(timeout=5)
        assert not _refresh_job().done()


def test_concurrent_stale_requests_start_one_recompute(monkeypatch, changed_usage) -> None:
    client, before = changed_usage
    submit = Mock(wraps=app_module._USAGE_REFRESH_POOL.submit)
    monkeypatch.setattr(app_module._USAGE_REFRESH_POOL, "submit", submit)
    ready = Barrier(8)

    def request_usage():
        ready.wait(timeout=5)
        return _poll(client)

    with _blocked_refresh(monkeypatch) as (started, _release), ThreadPoolExecutor(max_workers=8) as clients:
        responses = [clients.submit(request_usage) for _ in range(8)]
        assert all(response.result(timeout=5) == before for response in responses)
        assert started.wait(timeout=5)
        submit.assert_called_once()


def test_next_request_returns_fresh_data_after_recompute(monkeypatch, changed_usage) -> None:
    client, before = changed_usage
    with _blocked_refresh(monkeypatch) as (started, release):
        assert _poll(client) == before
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
        assert _poll(client) == before
        assert started.wait(timeout=5)
        job = _refresh_job()
        release.set()
        assert job.exception(timeout=5) is failure
        assert "Usage cache refresh failed for tool=codex time_range=all" in caplog.text

    # The failed view is left alone for a while, then polls retry.
    real_monotonic = app_module.monotonic
    monkeypatch.setattr(app_module, "monotonic", lambda: real_monotonic() + app_module._USAGE_REFRESH_BACKOFF_SECONDS + 1)
    with _blocked_refresh(monkeypatch) as (started, release):
        assert _poll(client) == before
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


def test_month_etag_matches_after_restart_cache_restore(monkeypatch, aggregation_clock):
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    monkeypatch.setenv("AI_USAGE_STAGED", "1")
    write_usage_sessions("codex", [_session_at("first", aggregation_clock.current - timedelta(days=2))])
    query = (
        "/api/usage?tool=all&time_range=month&view=summary&include_window_bounds=false"
        "&include_cost_breakdown=true&defer=comparison,heatmap,session_groups"
    )
    aggregate = Mock(wraps=aggregator._aggregate_usage_history)
    monkeypatch.setattr(aggregator, "_aggregate_usage_history", aggregate)
    with TestClient(app_module.app) as client:
        first = client.get(query)
        assert first.status_code == 200
        assert aggregate.call_count == 1
        aggregator._MONTH_CACHE_WRITER.submit(lambda: None).result(timeout=5)
        full_query = "/api/usage?tool=all&time_range=month&view=full&include_window_bounds=false"
        first_full = client.get(full_query)
        assert first_full.status_code == 200
        aggregation_count = aggregate.call_count
        with aggregator._SESSION_CACHE_LOCK:
            aggregator._SESSION_CACHE.clear()
            aggregator._SESSION_ENTRY_CACHE.clear()
        monkeypatch.setattr(aggregator, "_MONTH_CACHE_CHECKED", None)
        with app_module._USAGE_RESPONSE_CACHE_LOCK:
            app_module._USAGE_RESPONSE_CACHE.clear()

        restored = client.get(query, headers={"If-None-Match": first.headers["etag"]})
        assert aggregate.call_count == aggregation_count
        assert restored.status_code == 304
        assert restored.headers["etag"] == first.headers["etag"]
        restored_full = client.get(full_query, headers={"If-None-Match": first_full.headers["etag"]})
        assert restored_full.status_code == 304
        assert restored_full.headers["etag"] == first_full.headers["etag"]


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


def test_dashboard_representation_revalidates_without_window_timestamp_churn(aggregation_clock):
    aggregation_clock.current -= timedelta(hours=1)
    write_usage_sessions("codex", [_session_at("first", aggregation_clock.current - timedelta(days=2))])
    query = "/api/usage?tool=codex&time_range=30d&view=summary"
    dashboard_query = f"{query}&include_window_bounds=false"
    with TestClient(app_module.app) as client:
        first = client.get(dashboard_query)
        assert first.status_code == 200
        assert "window_end" not in first.json()["analytics"]

        exact = client.get(query)
        assert exact.json()["analytics"]["window_end"] == aggregation_clock.current.isoformat()
        assert exact.headers["etag"] != first.headers["etag"]

        aggregation_clock.current += timedelta(minutes=1)
        unchanged = client.get(dashboard_query, headers={"If-None-Match": first.headers["etag"]})
        assert unchanged.status_code == 304
        assert unchanged.content == b""
        assert client.get(query).json()["analytics"]["window_end"] == aggregation_clock.current.isoformat()


@pytest.mark.parametrize("opt_in_first", [False, True])
def test_cost_breakdown_has_an_independent_cached_representation(monkeypatch, cached_usage, opt_in_first):
    client, _ = cached_usage
    real_usage = app_module.get_tool_usage

    def usage_with_breakdown(*args, **kwargs):
        include_cost_breakdown = kwargs.pop("include_cost_breakdown", False)
        payload = real_usage(*args, **kwargs)
        if include_cost_breakdown:
            payload["summary"]["cost_split_usd"] = {
                "cache_read": 0.1, "cache_write": 0.0, "input": 0.2, "output": 0.2,
            }
        return payload

    monkeypatch.setattr(app_module, "get_tool_usage", usage_with_breakdown)
    base = "/api/usage?tool=codex&time_range=all&view=summary"
    opted_in = f"{base}&include_cost_breakdown=true"
    urls = (opted_in, base) if opt_in_first else (base, opted_in)
    responses = {url: client.get(url) for url in urls}
    legacy, breakdown = responses[base], responses[opted_in]
    assert legacy.status_code == breakdown.status_code == 200
    assert "cost_split_usd" not in legacy.json()["summary"]
    assert breakdown.json()["summary"]["cost_split_usd"]["cache_read"] == 0.1
    assert legacy.headers["etag"] != breakdown.headers["etag"]
    for url, response in responses.items():
        assert client.get(url, headers={"If-None-Match": response.headers["etag"]}).status_code == 304
    assert client.get(base, headers={"If-None-Match": breakdown.headers["etag"]}).status_code == 200
    assert client.get(opted_in, headers={"If-None-Match": legacy.headers["etag"]}).status_code == 200
    parameters = app_module.app.openapi()["paths"]["/api/usage"]["get"]["parameters"]
    assert "include_cost_breakdown" not in {parameter["name"] for parameter in parameters}


def test_cost_breakdown_stale_refresh_keeps_its_representation(monkeypatch, cached_usage):
    client, _ = cached_usage
    real_usage = app_module.get_tool_usage

    def usage_with_breakdown(*args, **kwargs):
        include_cost_breakdown = kwargs.pop("include_cost_breakdown", False)
        payload = real_usage(*args, **kwargs)
        if include_cost_breakdown:
            payload["summary"]["cost_split_usd"] = {"input": payload["summary"]["cost_cached_usd"]}
        return payload

    monkeypatch.setattr(app_module, "get_tool_usage", usage_with_breakdown)
    query = "tool=codex&time_range=all&view=summary&include_cost_breakdown=true"
    before = _usage(client, query)
    write_usage_sessions("codex", [_make_session(
        "codex", "cache-breakdown", "Two", "gpt-6-luna",
        input_tokens=2_000, cached_tokens=0, output_tokens=200, reported_cost=0.7,
    )])
    with _blocked_refresh(monkeypatch) as (started, release):
        assert _usage(client, f"{query}&allow_stale=true") == before
        assert started.wait(timeout=5)
        job = _refresh_job()
        release.set()
        job.result(timeout=5)
    after = _usage(client, query)
    assert after["summary"]["cost_split_usd"]["input"] == after["summary"]["cost_cached_usd"]
    assert after["summary"]["cost_cached_usd"] != before["summary"]["cost_cached_usd"]
    assert "cost_split_usd" not in _usage(client, "tool=codex&time_range=all&view=summary")["summary"]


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
    ("time_range=custom&start=2026-07-12&end=2026-07-14", 1),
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
        app_module._cache_usage_response(app_module._UsageResponse(key, {}, b"x" * size, '"etag"'))

    cache("a", 4)
    cache("b", 4)
    cache("c", 6)
    assert list(app_module._USAGE_RESPONSE_CACHE) == [("b",), ("c",)]
    cache("b", 2)
    cache("d", 2)
    assert list(app_module._USAGE_RESPONSE_CACHE) == [("c",), ("b",), ("d",)]
    cache("c", 11)
    assert list(app_module._USAGE_RESPONSE_CACHE) == [("c",), ("b",), ("d",)]
    assert sum(len(item.body) for item in app_module._USAGE_RESPONSE_CACHE.values()) == 10


def test_oversize_body_keeps_prior_entry_for_view(monkeypatch):
    monkeypatch.setattr(app_module, "_USAGE_RESPONSE_CACHE", app_module.OrderedDict())
    monkeypatch.setattr(app_module, "_USAGE_RESPONSE_CACHE_BYTES", 10)
    key = app_module.UsageCacheKey(("a",), (), (), 1)
    prior = app_module._UsageResponse(key, {}, b"x" * 4, '"prior"')
    oversize = app_module._UsageResponse(key, {}, b"x" * 11, '"oversize"')

    app_module._cache_usage_response(prior)
    app_module._cache_usage_response(oversize)

    assert app_module._USAGE_RESPONSE_CACHE[("a",)] is prior


def test_sessions_refresh_failure_returns_structured_error(monkeypatch) -> None:
    def refresh_fails():
        raise RuntimeError("pricing offline")

    monkeypatch.setattr(app_module, "refresh_pricing", refresh_fails)
    with TestClient(app_module.app) as client:
        response = client.get("/api/usage/sessions?tool=codex&time_range=all")

    assert response.status_code == 500
    assert response.json() == {"detail": "Error loading sessions: pricing offline"}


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


def _session(session_id: str):
    return _make_session(
        "codex", session_id, session_id, "gpt-6-luna",
        input_tokens=500, cached_tokens=0, output_tokens=50, reported_cost=0.1,
    )


@contextmanager
def _count_result_waiters(monkeypatch):
    """Track callers blocked on a rebuild; the thread running the build never waits."""
    waiters = Mock(wraps=lambda: None)
    reached = Event()
    real_result = app_module._UsageJob.result

    def result(self, timeout=None):
        waiters()
        reached.set()
        return real_result(self, timeout)

    with monkeypatch.context() as patch:
        patch.setattr(app_module._UsageJob, "result", result)
        yield waiters, reached


def _cached_entry():
    return app_module._USAGE_RESPONSE_CACHE[app_module.usage_cache_key("codex", "all", None, None).view]


def _wait_for_calls(mock: Mock, count: int) -> None:
    done = Event()
    mock.side_effect = lambda *_: done.set() if mock.call_count >= count else None
    if mock.call_count >= count:
        done.set()
    assert done.wait(timeout=5), f"Expected {count} calls, saw {mock.call_count}"


def test_fresh_request_waits_for_running_poll_job(monkeypatch, changed_usage) -> None:
    client, before = changed_usage
    with _count_result_waiters(monkeypatch) as (waiters, reached), _blocked_refresh(monkeypatch) as (started, release):
        assert _poll(client) == before
        assert started.wait(timeout=5)
        poll_job = _refresh_job()
        with ThreadPoolExecutor(max_workers=1) as clients:
            fresh = clients.submit(_usage, client)
            assert reached.wait(timeout=5)
            assert not fresh.done()
            release.set()
            after = fresh.result(timeout=5)
        waiters.assert_called_once()
        assert poll_job.done()
    assert len(after["sessions"]) == len(before["sessions"]) + 1


def test_concurrent_cold_requests_share_one_build(monkeypatch, cached_usage) -> None:
    client, before = cached_usage
    with app_module._USAGE_RESPONSE_CACHE_LOCK:
        app_module._USAGE_RESPONSE_CACHE.clear()
    ready = Barrier(8)

    def request_usage():
        ready.wait(timeout=5)
        return _usage(client)

    with _count_result_waiters(monkeypatch) as (waiters, _reached), _blocked_refresh(monkeypatch) as (started, release):
        build = Mock(wraps=app_module.get_tool_usage)
        monkeypatch.setattr(app_module, "get_tool_usage", build)
        with ThreadPoolExecutor(max_workers=8) as clients:
            responses = [clients.submit(request_usage) for _ in range(8)]
            assert started.wait(timeout=5)
            _wait_for_calls(waiters, 7)
            release.set()
            results = [response.result(timeout=5) for response in responses]
        assert all(result == results[0] for result in results)
        assert len(results[0]["sessions"]) == len(before["sessions"])
        build.assert_called_once()


def test_changed_store_revision_discards_rebuild_before_publication(monkeypatch, cached_usage) -> None:
    client, before = cached_usage
    write_usage_sessions("codex", [_session("changed-1")])
    real_usage = app_module.get_tool_usage
    computed, hold, release = [], Event(), Event()

    def usage_then_change(*args, **kwargs):
        payload = real_usage(*args, **kwargs)
        computed.append(len(payload["sessions"]))
        if len(computed) == 1:
            hold.set()
            assert release.wait(timeout=5)
        return payload

    monkeypatch.setattr(app_module, "get_tool_usage", usage_then_change)
    with ThreadPoolExecutor(max_workers=1) as clients:
        fresh = clients.submit(_usage, client)
        assert hold.wait(timeout=5)
        write_usage_sessions("codex", [_session("changed-2")])
        release.set()
        after = fresh.result(timeout=5)

    # The first build saw two sessions, was discarded, and a retry saw all three.
    assert computed == [2, 3]
    assert len(after["sessions"]) == 3
    assert _cached_entry().key.store == app_module.usage_cache_key("codex", "all", None, None).store
    assert not app_module._USAGE_RESPONSE_JOBS


def test_prewarm_and_first_defer_request_share_one_build(monkeypatch, defer_store) -> None:
    client = defer_store
    build = Mock(wraps=app_module.get_tool_usage)
    monkeypatch.setattr(app_module, "get_tool_usage", build)
    dashboard_query = (
        "tool=all&time_range=month&view=bill"
    )
    with _count_result_waiters(monkeypatch) as (waiters, reached), _blocked_refresh(monkeypatch) as (started, release):
        with ThreadPoolExecutor(max_workers=2) as workers:
            prewarm = workers.submit(app_module._prewarm_usage_caches)
            assert started.wait(timeout=5)
            first = workers.submit(_usage, client, dashboard_query)
            assert reached.wait(timeout=5)
            waiters.assert_called_once()
            release.set()
            prewarm.result(timeout=5)
            response = first.result(timeout=5)
    assert build.call_count == 1
    assert build.call_args.kwargs["defer"] == ("comparison", "heatmap", "session_groups")
    assert build.call_args.kwargs["_bill_only"] is True
    assert response["view"] == "bill"
    assert "top_sessions" not in response["analytics"]


@pytest.mark.parametrize("retry_until_stable", [True, False])
@pytest.mark.parametrize("view", ["summary", "bill"])
def test_restart_cache_waits_for_a_stable_bill_to_be_published(
    monkeypatch, defer_store, retry_until_stable, view,
) -> None:
    client = defer_store
    real_usage = app_module.get_tool_usage
    real_set_result = app_module._UsageJob.set_result
    builds = 0
    completed = []
    queued = []

    def usage_then_write(*args, **kwargs):
        nonlocal builds
        payload = real_usage(*args, **kwargs)
        builds += 1
        if builds == 1 or not retry_until_stable:
            write_usage_sessions("codex", [_session(f"while-building-{builds}")])
        return payload

    def record_result(job, body):
        real_set_result(job, body)
        completed.append((job, body))

    def record_submission(write):
        if not completed:
            queued.append((False, False, False))
            return
        job, body = completed[-1]
        published = app_module._USAGE_RESPONSE_CACHE.get(job.key.view)
        queued.append((
            job.done(),
            published is not None and (published.body, published.etag) == body,
            write.is_current(),
        ))

    monkeypatch.setattr(app_module, "get_tool_usage", usage_then_write)
    monkeypatch.setattr(app_module._UsageJob, "set_result", record_result)
    monkeypatch.setattr(aggregator, "_queue_month_cache_write", record_submission)
    response = client.get(
        f"/api/usage?tool=all&time_range=month&view={view}&include_window_bounds=false"
        "&include_cost_breakdown=true&defer=heatmap,comparison,session_groups"
    )
    assert response.status_code == 200
    assert response.headers["etag"] == completed[-1][1].etag
    if retry_until_stable:
        assert builds == 2
        assert queued == [(True, True, True)]
    else:
        assert builds == app_module._USAGE_BUILD_ATTEMPTS
        assert queued == []


def test_restart_cache_submission_failure_keeps_the_bill_available(monkeypatch, defer_store) -> None:
    submit = Mock(side_effect=OSError("simulated cache worker submission failure"))
    monkeypatch.setattr(aggregator._MONTH_CACHE_WRITER, "submit", submit)
    client = defer_store
    query = (
        "tool=all&time_range=month&view=summary&include_window_bounds=false"
        "&include_cost_breakdown=true&defer=heatmap,comparison,session_groups"
    )

    first = _usage(client, query)
    assert _usage(client, query) == first
    submit.assert_called_once()
    assert not app_module._USAGE_RESPONSE_JOBS


def test_revision_retry_keeps_defer_forwarded(monkeypatch, defer_store) -> None:
    client = defer_store
    write_usage_sessions("codex", [_session("defer-2")])
    real_usage = app_module.get_tool_usage
    computed, forwarded, hold, release = [], [], Event(), Event()

    def usage_then_change(*args, **kwargs):
        forwarded.append(tuple(sorted(kwargs.get("defer", ()))))
        payload = real_usage(*args, **kwargs)
        computed.append(len(payload["sessions"]))
        if len(computed) == 1:
            hold.set()
            assert release.wait(timeout=5)
        return payload

    monkeypatch.setattr(app_module, "get_tool_usage", usage_then_change)
    with ThreadPoolExecutor(max_workers=1) as clients:
        fresh = clients.submit(_usage, client, "tool=codex&time_range=30d&defer=heatmap,comparison")
        assert hold.wait(timeout=5)
        write_usage_sessions("codex", [_session("defer-3")])
        release.set()
        after = fresh.result(timeout=5)

    # The discarded build and its retry must both carry the requested defer tokens.
    assert computed == [2, 3]
    assert forwarded == [("comparison", "heatmap"), ("comparison", "heatmap")]
    assert after.get("deferred") == ["comparison", "heatmap"]


def test_defer_and_full_responses_do_not_share_a_cache_entry(defer_store) -> None:
    client = defer_store
    full_query = "tool=codex&time_range=30d"

    assert "deferred" not in _usage(client, full_query)
    deferred = _usage(client, f"{full_query}&defer=comparison,heatmap")
    assert deferred.get("deferred") == ["comparison", "heatmap"]
    assert "deferred" not in _usage(client, full_query)


def test_defer_token_order_shares_one_build(monkeypatch, defer_store) -> None:
    client = defer_store
    build = Mock(wraps=app_module.get_tool_usage)
    monkeypatch.setattr(app_module, "get_tool_usage", build)
    first = _usage(client, "tool=codex&time_range=all&defer=heatmap,comparison")
    second = _usage(client, "tool=codex&time_range=all&defer=comparison,heatmap")

    assert second == first
    assert build.call_count == 1


def test_sustained_writes_return_last_snapshot_and_publish_it_under_its_start_key(monkeypatch, cached_usage) -> None:
    client, before = cached_usage
    write_usage_sessions("codex", [_session("changed-1")])
    real_usage = app_module.get_tool_usage
    builds = Mock()

    def usage_with_concurrent_writes(*args, **kwargs):
        payload = real_usage(*args, **kwargs)
        builds()
        write_usage_sessions("codex", [_session(f"churn-{builds.call_count}")])
        return payload

    monkeypatch.setattr(app_module, "get_tool_usage", usage_with_concurrent_writes)
    response = client.get("/api/usage?tool=codex&time_range=all")

    assert response.status_code == 200
    assert builds.call_count == app_module._USAGE_BUILD_ATTEMPTS
    entry = _cached_entry()
    assert entry.body == response.content
    assert entry.key.store != app_module.usage_cache_key("codex", "all", None, None).store
    assert not app_module._USAGE_RESPONSE_JOBS

    # A poll takes the snapshot immediately; the next fresh request rebuilds.
    monkeypatch.setattr(app_module, "get_tool_usage", real_usage)
    jobs = []
    real_submit = app_module._USAGE_REFRESH_POOL.submit

    def record_submit(*args, **kwargs):
        jobs.append(real_submit(*args, **kwargs))
        return jobs[-1]

    monkeypatch.setattr(app_module._USAGE_REFRESH_POOL, "submit", record_submit)
    assert _poll(client) == response.json()
    (poll_job,) = jobs
    poll_job.result(timeout=5)
    fresh = _usage(client)
    assert len(fresh["sessions"]) > len(response.json()["sessions"])


def test_background_failure_backs_off_polls_but_not_fresh_requests(monkeypatch, changed_usage) -> None:
    client, before = changed_usage
    with _blocked_refresh(monkeypatch, error=RuntimeError("refresh failed in test")) as (started, release):
        assert _poll(client) == before
        assert started.wait(timeout=5)
        job = _refresh_job()
        release.set()
        job.exception(timeout=5)

    submit = Mock(wraps=app_module._USAGE_REFRESH_POOL.submit)
    monkeypatch.setattr(app_module._USAGE_REFRESH_POOL, "submit", submit)
    assert _poll(client) == before
    submit.assert_not_called()
    assert len(_usage(client)["sessions"]) == len(before["sessions"]) + 1
    submit.assert_not_called()


@pytest.mark.parametrize(("query", "expected"), [
    ("", False), ("&allow_stale=true", True), ("&allow_stale=1", True), ("&allow_stale=false", False),
])
def test_allow_stale_query_param_parsed(monkeypatch, query, expected) -> None:
    get_usage = Mock(return_value=app_module._UsageBody(b"{}", '"etag"'))
    monkeypatch.setattr(app_module, "_get_usage_body", get_usage)
    with TestClient(app_module.app) as client:
        assert client.get(f"/api/usage?tool=codex{query}").status_code == 200
        assert get_usage.call_args.kwargs == {
            "allow_stale": expected, "include_sessions": True, "include_window_bounds": True,
        }
        assert client.get("/api/usage?allow_stale=maybe").status_code == 422


USAGE_URL = "/api/usage?tool=codex&time_range=all"


def test_etag_returns_empty_304_with_cache_headers(cached_usage) -> None:
    client, before = cached_usage
    first = client.get(USAGE_URL)
    assert first.status_code == 200
    assert first.json() == before
    etag = first.headers["etag"]
    assert etag.startswith('"') and etag.endswith('"')

    revalidated = client.get(USAGE_URL, headers={"If-None-Match": etag})
    assert revalidated.status_code == 304
    assert revalidated.content == b""
    assert revalidated.headers["etag"] == etag
    assert revalidated.headers["cache-control"].startswith("no-store")


def test_etag_uses_weak_list_and_wildcard_comparison(cached_usage) -> None:
    client, _ = cached_usage
    etag = client.get(USAGE_URL).headers["etag"]

    def status(if_none_match: str) -> int:
        return client.get(USAGE_URL, headers={"If-None-Match": if_none_match}).status_code

    assert status(f"W/{etag}") == 304
    assert status(f'"other", W/{etag}') == 304
    assert status(f'"a,b", {etag}') == 304
    assert status("*") == 304
    assert status('"a,b"') == 200
    assert status('W/"unrelated"') == 200
    assert status("") == 200


def test_stale_304_still_rebuilds_and_fresh_request_gets_new_etag(monkeypatch, changed_usage) -> None:
    client, _ = changed_usage
    old_etag = _cached_entry().etag
    with _blocked_refresh(monkeypatch) as (started, release):
        poll = client.get(f"{USAGE_URL}&allow_stale=true", headers={"If-None-Match": old_etag})
        assert poll.status_code == 304
        assert poll.content == b""
        assert poll.headers["etag"] == old_etag
        assert started.wait(timeout=5)
        job = _refresh_job()
        release.set()
        job.result(timeout=5)

    fresh = client.get(USAGE_URL)
    assert fresh.status_code == 200
    assert len(fresh.json()["sessions"]) == 2
    assert fresh.headers["etag"] != old_etag


def test_etag_hash_computed_once_per_build(monkeypatch, changed_usage) -> None:
    client, _ = changed_usage
    hashes = Mock(wraps=app_module._usage_etag)
    monkeypatch.setattr(app_module, "_usage_etag", hashes)
    etag = client.get(USAGE_URL).headers["etag"]
    assert hashes.call_count == 1

    assert client.get(USAGE_URL).headers["etag"] == etag
    assert client.get(USAGE_URL, headers={"If-None-Match": etag}).status_code == 304
    assert hashes.call_count == 1


def test_request_after_local_midnight_does_not_join_previous_day_job(monkeypatch, aggregation_clock) -> None:
    zone = ZoneInfo("Asia/Kolkata")
    aggregation_clock.current = datetime(2026, 7, 31, 23, 59, 30, tzinfo=zone)
    write_usage_sessions("codex", [_session_at("july", datetime(2026, 7, 20, 12, 0, tzinfo=zone))])
    query = "tool=codex&time_range=month&view=summary&include_window_bounds=false"
    started, release = Event(), Event()
    real_usage = app_module.get_tool_usage

    def hold_after_computing(*args, **kwargs):
        data = real_usage(*args, **kwargs)
        if not started.is_set():
            started.set()
            assert release.wait(timeout=5), "Timed out waiting to release the first build"
        return data

    monkeypatch.setattr(app_module, "get_tool_usage", hold_after_computing)
    client = TestClient(app_module.app)
    with _count_result_waiters(monkeypatch) as (_waiters, reached):
        with ThreadPoolExecutor(max_workers=2) as workers:
            july = workers.submit(_usage, client, query)
            assert started.wait(timeout=5)
            aggregation_clock.current += timedelta(seconds=40)  # 00:00:10 on Aug 1
            august = workers.submit(_usage, client, query)
            assert reached.wait(timeout=5)
            release.set()
            july.result(timeout=5)
            august_body = august.result(timeout=5)

    # The July session is outside the August month view; joining the earlier job's
    # July body would have reported its 1,100 tokens.
    assert august_body["summary"]["total_tokens"] == 0


def test_today_stale_poll_uses_new_local_day(monkeypatch, aggregation_clock):
    zone = ZoneInfo("Asia/Kolkata")
    aggregation_clock.current = datetime(2026, 7, 15, 23, 59, tzinfo=zone)
    write_usage_sessions("codex", [
        _session_at("yesterday", datetime(2026, 7, 15, 22, 0, tzinfo=zone)),
        _session_at("midnight", datetime(2026, 7, 16, 0, 0, tzinfo=zone)),
    ])
    client = TestClient(app_module.app)
    query = "tool=codex&time_range=today&allow_stale=true"
    before = _usage(client, query)
    assert [session["id"] for session in before["sessions"]] == ["yesterday"]

    aggregation_clock.current += timedelta(minutes=2)
    after = _usage(client, query)
    assert [session["id"] for session in after["sessions"]] == ["midnight"]
    assert after["analytics"]["window_start"] == "2026-07-16T00:00:00+05:30"


def test_today_cached_events_follow_instants_during_repeated_hour(monkeypatch, aggregation_clock):
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "America/New_York")
    zone = ZoneInfo("America/New_York")
    aggregation_clock.current = datetime(2026, 11, 1, 1, 15, tzinfo=zone, fold=0)
    write_usage_sessions("codex", [
        _session_at("earlier-first-hour", datetime(2026, 11, 1, 1, 45, tzinfo=zone, fold=0)),
        _session_at("earlier-second-hour", datetime(2026, 11, 1, 1, 10, tzinfo=zone, fold=1)),
        _session_at("future", datetime(2026, 11, 1, 1, 30, tzinfo=zone, fold=1)),
    ])
    client = TestClient(app_module.app)
    query = "tool=codex&time_range=today"
    before = _usage(client, query)
    assert before["sessions"] == []

    aggregation_clock.current = datetime(2026, 11, 1, 1, 15, tzinfo=zone, fold=1)
    repeated = _usage(client, query)
    assert {session["id"] for session in repeated["sessions"]} == {
        "earlier-first-hour", "earlier-second-hour",
    }

    aggregation_clock.current = datetime(2026, 11, 1, 1, 35, tzinfo=zone, fold=1)
    after = _usage(client, query)
    assert {session["id"] for session in after["sessions"]} == {
        "earlier-first-hour", "earlier-second-hour", "future",
    }


def test_today_compact_session_excludes_future_repeated_hour_event(monkeypatch, aggregation_clock):
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "America/New_York")
    zone = ZoneInfo("America/New_York")
    aggregation_clock.current = datetime(2026, 11, 1, 1, 15, tzinfo=zone, fold=1)
    session = _session_at("repeated-hour", datetime(2026, 11, 1, 1, 45, tzinfo=zone, fold=0))
    session.events.append(_session_at("second", datetime(2026, 11, 1, 1, 10, tzinfo=zone, fold=1)).events[0])
    session.events.append(_session_at("future", datetime(2026, 11, 1, 1, 30, tzinfo=zone, fold=1)).events[0])
    write_usage_sessions("codex", [session])
    client = TestClient(app_module.app)
    query = "tool=codex&time_range=today"

    before = _usage(client, query)
    assert before["summary"]["call_count"] == 2
    aggregation_clock.current = datetime(2026, 11, 1, 1, 35, tzinfo=zone, fold=1)
    after = _usage(client, query)
    assert after["summary"]["call_count"] == 3
