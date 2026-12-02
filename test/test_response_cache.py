"""Response/session caching and pricing-resolution memoization."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier, Event
from unittest.mock import Mock

import pytest

import src.app as app_module
from src.parsers import aggregator
from src.pricing import PricingCatalog, PricingRates
from src.usage_store import write_usage_sessions
from test_store_read_path import TestClient, _make_session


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
