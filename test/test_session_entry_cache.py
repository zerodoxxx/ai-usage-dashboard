"""Per-session cache: incremental reads must match a full recompute."""

from __future__ import annotations

import copy
import json
import os
import sqlite3

import pytest

from src.parsers import aggregator
from src.parsers.store_source import StoreUsageSource
from src.pricing import PRICING_CATALOG
from src.usage_store import read_usage_session_markers, write_usage_sessions
from test_store_read_path import _make_session

_VOLATILE_ANALYTICS = ("window_start", "window_end", "monthly_projection_usd", "projected_30d_usd")


@pytest.fixture(autouse=True)
def _reset_session_caches():
    aggregator._SESSION_CACHE.clear()
    aggregator._SESSION_ENTRY_CACHE.clear()
    yield
    aggregator._SESSION_CACHE.clear()
    aggregator._SESSION_ENTRY_CACHE.clear()


def _comparable(usage: dict) -> str:
    usage = copy.deepcopy(usage)
    for key in _VOLATILE_ANALYTICS:
        usage["analytics"].pop(key, None)
    return json.dumps(usage, sort_keys=True, default=str)


def _full_recompute() -> str:
    aggregator._SESSION_CACHE.clear()
    aggregator._SESSION_ENTRY_CACHE.clear()
    return _comparable(aggregator.get_tool_usage("all"))


def _stored_id(original_id: str) -> str:
    return next(stored for stored, original, _ in read_usage_session_markers("codex") if original == original_id)


def test_rewritten_session_matches_full_recompute() -> None:
    write_usage_sessions("codex", [
        _make_session("codex", "inc-a", "A", "gpt-6-luna", input_tokens=1_000, cached_tokens=0, output_tokens=100),
        _make_session("codex", "inc-b", "B", "gpt-6-luna", input_tokens=2_000, cached_tokens=0, output_tokens=200),
    ])
    warm = _comparable(aggregator.get_tool_usage("all"))
    write_usage_sessions("codex", [
        _make_session("codex", "inc-a", "A", "gpt-6-luna", input_tokens=5_000, cached_tokens=0, output_tokens=900),
    ])
    incremental = _comparable(aggregator.get_tool_usage("all"))

    assert incremental != warm
    assert incremental == _full_recompute()


def test_only_changed_session_is_reread(monkeypatch) -> None:
    write_usage_sessions("codex", [
        _make_session("codex", "spy-a", "A", "gpt-6-luna", input_tokens=1_000, cached_tokens=0, output_tokens=100),
        _make_session("codex", "spy-b", "B", "gpt-6-luna", input_tokens=2_000, cached_tokens=0, output_tokens=200),
    ])
    aggregator.get_tool_usage("all")
    aggregator._SESSION_CACHE.clear()

    requests = []
    real = StoreUsageSource.extract_sessions_by_ids

    def spy(self, stored_ids):
        requests.append((self.key, sorted(stored_ids)))
        return real(self, stored_ids)

    monkeypatch.setattr(StoreUsageSource, "extract_sessions_by_ids", spy)
    write_usage_sessions("codex", [
        _make_session("codex", "spy-a", "A", "gpt-6-luna", input_tokens=5_000, cached_tokens=0, output_tokens=900),
    ])
    aggregator.get_tool_usage("all")

    assert [request for request in requests if request[1]] == [("codex", [_stored_id("spy-a")])]


def test_added_and_deleted_sessions_match_full_recompute() -> None:
    write_usage_sessions("codex", [
        _make_session("codex", "add-keep", "K", "gpt-6-luna", input_tokens=1_000, cached_tokens=0, output_tokens=100),
        _make_session("codex", "add-gone", "G", "gpt-6-luna", input_tokens=2_000, cached_tokens=0, output_tokens=200),
    ])
    warm = _comparable(aggregator.get_tool_usage("all"))
    write_usage_sessions("codex", [
        _make_session("codex", "add-new", "N", "gpt-6-luna", input_tokens=3_000, cached_tokens=0, output_tokens=300),
    ])
    gone = _stored_id("add-gone")
    connection = sqlite3.connect(os.environ["AI_USAGE_DB_PATH"])
    try:
        connection.execute("DELETE FROM token_events WHERE provider = 'codex' AND session_id = ?", (gone,))
        connection.execute("DELETE FROM sessions WHERE provider = 'codex' AND session_id = ?", (gone,))
        connection.commit()
    finally:
        connection.close()
    incremental = _comparable(aggregator.get_tool_usage("all"))

    assert incremental != warm
    assert "add-new" in incremental and "add-gone" not in incremental
    assert incremental == _full_recompute()


def test_pricing_change_reprices_cached_sessions(monkeypatch) -> None:
    # register() swaps in a new entries dict, so restoring the saved reference undoes the rate change for later tests.
    monkeypatch.setattr(PRICING_CATALOG, "_entries", PRICING_CATALOG._entries)
    write_usage_sessions("codex", [
        _make_session("codex", "price-a", "P", "price-probe-model",
                      input_tokens=1_000_000, cached_tokens=0, output_tokens=100_000),
    ])
    before = _comparable(aggregator.get_tool_usage("all"))
    PRICING_CATALOG.register("codex", "price-probe-model", {"uncached_input": 3.0, "cached_input": 0.3, "output": 15.0})
    incremental = _comparable(aggregator.get_tool_usage("all"))

    assert incremental != before
    assert incremental == _full_recompute()


def _write_probe_sessions() -> None:
    write_usage_sessions("codex", [
        _make_session("codex", f"chunk-{index}", f"C{index}", "gpt-6-luna" if index % 2 else "chunk-probe-model",
                      input_tokens=1_000 * (index + 1), cached_tokens=0, output_tokens=100 * (index + 1))
        for index in range(5)
    ])


def test_chunked_cold_read_matches_full_recompute(monkeypatch) -> None:
    monkeypatch.setattr(aggregator, "_STALE_FETCH_CHUNK", 2)
    _write_probe_sessions()
    requests = []
    real = StoreUsageSource.extract_sessions_by_ids

    def spy(self, stored_ids):
        requests.append(len(stored_ids))
        return real(self, stored_ids)

    monkeypatch.setattr(StoreUsageSource, "extract_sessions_by_ids", spy)
    chunked = _comparable(aggregator.get_tool_usage("all"))

    assert [count for count in requests if count] == [2, 2, 1]
    assert chunked == _full_recompute()


def test_rates_discovered_mid_read_reprice_finished_chunks(monkeypatch) -> None:
    # Learning the second model changes the first model's rates, so a chunk
    # priced before that must be priced again.
    monkeypatch.setattr(PRICING_CATALOG, "_entries", PRICING_CATALOG._entries)
    monkeypatch.setattr(aggregator, "_STALE_FETCH_CHUNK", 1)
    monkeypatch.setattr(StoreUsageSource, "extract_used_models", lambda self: None)
    real_apply = aggregator.apply_used_model_rates
    seen: list[str] = []

    def apply_and_shift_rates(models):
        for _provider, model in sorted(models):
            if model in ("gpt-6-luna", "chunk-probe-model") and model not in seen:
                if seen:
                    PRICING_CATALOG.register("codex", seen[0], {"uncached_input": 9.0, "cached_input": 0.9, "output": 45.0})
                seen.append(model)
        real_apply(models)

    monkeypatch.setattr(aggregator, "apply_used_model_rates", apply_and_shift_rates)
    _write_probe_sessions()
    chunked = _comparable(aggregator.get_tool_usage("all"))

    assert len(seen) == 2
    assert chunked == _full_recompute()


def test_stored_models_cover_sessions_and_events_of_one_provider() -> None:
    from src.parsers.contracts import TokenUsage, UsageEvent
    from src.usage_store import read_usage_models

    mixed = _make_session("codex", "models-a", "A", "gpt-6-luna", input_tokens=10, cached_tokens=0, output_tokens=1)
    mixed.events.append(UsageEvent(
        timestamp=mixed.events[0].timestamp, model="event-only-model", event_id="models-a-extra",
        usage=TokenUsage(input_tokens=1, total_tokens=1),
    ))
    write_usage_sessions("codex", [
        mixed,
        _make_session("codex", "models-b", "B", "chunk-probe-model", input_tokens=10, cached_tokens=0, output_tokens=1),
    ])
    write_usage_sessions("claude-code", [
        _make_session("claude-code", "models-c", "C", "other-provider-model", input_tokens=10, cached_tokens=0, output_tokens=1),
    ])

    assert read_usage_models("codex") == {"gpt-6-luna", "chunk-probe-model", "event-only-model"}
