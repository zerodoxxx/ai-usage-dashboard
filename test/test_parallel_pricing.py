"""Isolated workers preserve dashboard results and safely retry changes."""

import concurrent.futures
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.parsers import aggregator, restart_cache
from src.pricing import PRICING_CATALOG
from test_bill_first_coverage import _seed_parity_fixture


_NOW = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
_HAS_INTERPRETERS = hasattr(concurrent.futures, "InterpreterPoolExecutor")


def _clear_caches():
    aggregator._SESSION_CACHE.clear()
    aggregator._SESSION_ENTRY_CACHE.clear()


@pytest.fixture
def parallel_fixture(monkeypatch):
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    _seed_parity_fixture(Path(os.environ["AI_USAGE_DB_PATH"]), _NOW)
    monkeypatch.setattr(restart_cache, "_supports_private_cache", lambda: False)
    monkeypatch.setattr(aggregator, "_STALE_FETCH_CHUNK", 1)
    monkeypatch.setattr(aggregator, "_PARALLEL_MIN_EVENTS", 1)
    monkeypatch.setattr(aggregator, "_PARALLEL_MIN_CHUNKS", 2)
    monkeypatch.setattr(os, "cpu_count", lambda: 2)
    _clear_caches()
    yield
    _clear_caches()


def _bill():
    return aggregator.get_tool_usage("all", time_range="month", now=_NOW, _bill_only=True)


def _staged_requests():
    results = []
    for deferred, bill_only in (
        (("comparison", "heatmap", "session_groups"), True),
        (("comparison", "session_groups"), False),
        ((), False),
    ):
        results.append(aggregator.get_tool_usage(
            "all", time_range="month", now=_NOW, include_sessions=False,
            include_cost_breakdown=True, defer=deferred, _bill_only=bill_only,
        ))
    return results


@pytest.mark.skipif(not _HAS_INTERPRETERS, reason="isolated interpreters unavailable")
def test_parallel_bill_and_charts_match_serial(monkeypatch, parallel_fixture):
    monkeypatch.setattr(PRICING_CATALOG, "_entries", PRICING_CATALOG._entries)
    PRICING_CATALOG.register(
        "codex", "gpt-6-luna", {"uncached_input": 17, "cached_input": 3, "output": 51},
    )
    parallel = aggregator._parallel_price_chunks
    monkeypatch.setattr(aggregator, "_parallel_price_chunks", lambda *args: None)
    serial = _staged_requests()
    _clear_caches()
    calls = []

    def record(*args):
        result = parallel(*args)
        calls.append(result is not None)
        return result

    monkeypatch.setattr(aggregator, "_parallel_price_chunks", record)
    actual = _staged_requests()
    assert calls and all(calls)
    assert actual == serial


@pytest.mark.skipif(not _HAS_INTERPRETERS, reason="isolated interpreters unavailable")
def test_parallel_executor_failure_falls_back(monkeypatch, parallel_fixture):
    with monkeypatch.context() as serial_patch:
        serial_patch.setattr(aggregator, "_parallel_price_chunks", lambda *args: None)
        serial = _bill()
    _clear_caches()
    attempts = []

    def unavailable(*args, **kwargs):
        attempts.append(True)
        raise RuntimeError("worker unavailable")

    monkeypatch.setattr(concurrent.futures, "InterpreterPoolExecutor", unavailable)
    assert _bill() == serial
    assert attempts


@pytest.mark.skipif(not _HAS_INTERPRETERS, reason="isolated interpreters unavailable")
def test_single_cpu_uses_serial_path(monkeypatch, parallel_fixture):
    with monkeypatch.context() as serial_patch:
        serial_patch.setattr(aggregator, "_parallel_price_chunks", lambda *args: None)
        serial = _bill()
    _clear_caches()
    monkeypatch.setattr(os, "cpu_count", lambda: 1)

    def unexpected_executor(*args, **kwargs):
        pytest.fail("Executor must not start on one CPU")

    monkeypatch.setattr(concurrent.futures, "InterpreterPoolExecutor", unexpected_executor)
    assert _bill() == serial


@pytest.mark.skipif(not _HAS_INTERPRETERS, reason="isolated interpreters unavailable")
@pytest.mark.parametrize("change", ["pricing", "store"])
def test_change_during_parallel_read_retries(monkeypatch, parallel_fixture, change):
    monkeypatch.setattr(PRICING_CATALOG, "_entries", PRICING_CATALOG._entries)
    parallel = aggregator._parallel_price_chunks
    calls = []
    serial_fetches = []
    fetch = aggregator._fetch_stale_sessions

    def record_fetch(*args):
        serial_fetches.append(True)
        return fetch(*args)

    def mutate_after_read(*args):
        rows = parallel(*args)
        assert rows is not None
        calls.append(True)
        if change == "pricing":
            PRICING_CATALOG.register(
                "codex", "gpt-6-luna", {"uncached_input": 17, "cached_input": 3, "output": 51},
            )
        else:
            source, targets = args[0][0]
            with sqlite3.connect(os.environ["AI_USAGE_DB_PATH"]) as connection:
                connection.execute(
                    "UPDATE token_events SET input_tokens = input_tokens + 777 "
                    "WHERE provider = ? AND session_id = ?",
                    (source.store_provider, targets[0][1]),
                )
        return rows

    monkeypatch.setattr(aggregator, "_fetch_stale_sessions", record_fetch)
    monkeypatch.setattr(aggregator, "_parallel_price_chunks", mutate_after_read)
    actual = _bill()
    assert calls and serial_fetches
    _clear_caches()
    monkeypatch.setattr(aggregator, "_parallel_price_chunks", lambda *args: None)
    assert actual == _bill()
