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


def _dated_session(session_id: str, when_iso: str, model: str = "gpt-6-luna", tokens: int = 1_000):
    from datetime import datetime

    ts = datetime.fromisoformat(when_iso)
    sess = _make_session(
        "codex", session_id, session_id, model,
        input_tokens=tokens, cached_tokens=0, output_tokens=100,
    )
    sess.created_at = sess.start_time = sess.end_time = sess.activity_at = ts
    sess.events[0].timestamp = ts
    return sess


def test_bounded_incremental_read_matches_full_minus_old() -> None:
    from datetime import datetime, timezone
    from src.parsers.store_source import codex_store_source

    write_usage_sessions("codex", [
        _dated_session("old-1", "2025-05-01T10:00:00+00:00", tokens=500),
        _dated_session("old-2", "2026-01-10T10:00:00+00:00", tokens=600),
        _dated_session("recent-1", "2026-09-10T10:00:00+00:00", tokens=700),
        _dated_session("recent-2", "2026-09-25T10:00:00+00:00", tokens=800),
    ])
    source = codex_store_source()
    coverage = datetime(2026, 9, 5, 0, 0, tzinfo=timezone.utc)
    bounded = aggregator._read_priced_sessions_incremental([source], coverage_start=coverage)
    assert bounded is not None

    aggregator._SESSION_ENTRY_CACHE.clear()
    full = aggregator._read_priced_sessions_incremental([source])
    assert full is not None

    expected = [item for item in full if item["id"] in {"recent-1", "recent-2"}]
    assert [item["id"] for item in bounded] == [item["id"] for item in expected]
    assert json.dumps(bounded, sort_keys=True, default=str) == json.dumps(expected, sort_keys=True, default=str)


def test_complete_read_after_bounded_fetches_only_out_of_window_sessions(monkeypatch) -> None:
    from datetime import datetime, timezone
    from src.parsers.store_source import codex_store_source

    write_usage_sessions("codex", [
        _dated_session("old-only-1", "2025-05-01T10:00:00+00:00"),
        _dated_session("old-only-2", "2026-01-10T10:00:00+00:00"),
        _dated_session("recent-only", "2026-09-25T10:00:00+00:00"),
    ])
    source = codex_store_source()
    coverage = datetime(2026, 9, 5, 0, 0, tzinfo=timezone.utc)
    aggregator._read_priced_sessions_incremental([source], coverage_start=coverage)

    fetched_ids: list[str] = []
    real = StoreUsageSource.extract_sessions_by_ids

    def spy(self, stored_ids):
        fetched_ids.extend(stored_ids)
        return real(self, stored_ids)

    monkeypatch.setattr(StoreUsageSource, "extract_sessions_by_ids", spy)
    complete = aggregator._read_priced_sessions_incremental([source])
    assert complete is not None
    assert sorted(fetched_ids) == sorted([_stored_id("old-only-1"), _stored_id("old-only-2")])
    assert {item["id"] for item in complete} == {"old-only-1", "old-only-2", "recent-only"}


def test_bounded_read_after_write_keeps_old_entries_and_evicts_deleted(monkeypatch) -> None:
    from datetime import datetime, timezone
    from src.parsers.store_source import codex_store_source

    write_usage_sessions("codex", [
        _dated_session("old-keep", "2025-05-01T10:00:00+00:00"),
        _dated_session("old-gone", "2025-05-02T10:00:00+00:00"),
        _dated_session("recent-keep", "2026-09-20T10:00:00+00:00", tokens=1_000),
        _dated_session("recent-gone", "2026-09-21T10:00:00+00:00"),
    ])
    source = codex_store_source()
    aggregator._read_priced_sessions_incremental([source])

    write_usage_sessions("codex", [
        _dated_session("recent-keep", "2026-09-20T10:00:00+00:00", tokens=9_000),
        _dated_session("recent-new", "2026-09-28T10:00:00+00:00", tokens=2_000),
    ])
    gone_ids = [_stored_id("old-gone"), _stored_id("recent-gone")]
    with sqlite3.connect(os.environ["AI_USAGE_DB_PATH"]) as connection:
        for gone in gone_ids:
            connection.execute("DELETE FROM token_events WHERE provider = 'codex' AND session_id = ?", (gone,))
            connection.execute("DELETE FROM sessions WHERE provider = 'codex' AND session_id = ?", (gone,))
        connection.commit()

    fetched_ids: list[str] = []
    real = StoreUsageSource.extract_sessions_by_ids

    def spy(self, stored_ids):
        fetched_ids.extend(stored_ids)
        return real(self, stored_ids)

    monkeypatch.setattr(StoreUsageSource, "extract_sessions_by_ids", spy)
    coverage = datetime(2026, 9, 5, 0, 0, tzinfo=timezone.utc)
    bounded = aggregator._read_priced_sessions_incremental([source], coverage_start=coverage)
    assert bounded is not None
    assert sorted(fetched_ids) == sorted([_stored_id("recent-keep"), _stored_id("recent-new")])

    cached_ids = {key[2] for key in aggregator._SESSION_ENTRY_CACHE}
    assert "old-keep" in cached_ids
    assert "old-gone" not in cached_ids
    assert "recent-gone" not in cached_ids

    fetched_ids.clear()
    complete = aggregator._read_priced_sessions_incremental([source])
    assert complete is not None
    assert fetched_ids == []
    assert {item["id"] for item in complete} == {"old-keep", "recent-keep", "recent-new"}


def test_old_only_model_appears_in_pricing_and_unpriced_models(monkeypatch, tmp_path) -> None:
    from datetime import datetime, timezone
    import src.pricing as pricing_module

    orig_entries = dict(pricing_module.PRICING_CATALOG._entries)
    orig_model_pricing = dict(pricing_module.MODEL_PRICING)
    orig_pricing_states = {k: dict(v) for k, v in pricing_module._PRICING_STATES.items()}
    orig_index_by_key = {k: dict(v) for k, v in pricing_module._PRICING_INDEX_BY_KEY.items()}
    orig_active_key = pricing_module._ACTIVE_PRICING_CACHE_KEY
    orig_used_models = set(pricing_module._USED_MODELS)
    orig_applied_pairs = dict(pricing_module._APPLIED_PAIRS_VERSION)
    orig_version = pricing_module._PRICING_INDEX_VERSION

    try:
        from test_pricing_refresh import make_feed_fixture

        cache_file = tmp_path / "pricing.json"
        monkeypatch.setenv("AI_USAGE_PRICING_CACHE", str(cache_file))
        feed = make_feed_fixture()
        pricing_module.refresh_pricing(force=True, cache_path=cache_file, fetcher=lambda: feed)

        write_usage_sessions("codex", [
            _dated_session("old-priced", "2025-05-01T10:00:00+00:00", model="gpt-6.1-sol"),
            _dated_session("old-unpriced", "2025-05-02T10:00:00+00:00", model="old-only-unpriced"),
            _dated_session("recent-known", "2026-09-29T10:00:00+00:00", model="gpt-6-luna"),
        ])
        now = datetime(2026, 10, 1, 12, 0, tzinfo=timezone.utc)
        monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
        bounded_7d = aggregator.get_tool_usage("codex", time_range="7d", now=now)
        pricing_payload = pricing_module.active_pricing_payload(refresh=False, cache_path=cache_file)
        assert "gpt-6.1-sol" in pricing_payload
        assert "gpt-6.1-sol" in pricing_payload["__meta__"]["models"]

        aggregator._SESSION_CACHE.clear()
        aggregator._SESSION_ENTRY_CACHE.clear()
        monkeypatch.setattr(aggregator, "_BOUNDED_READS", False)
        unbounded_7d = aggregator.get_tool_usage("codex", time_range="7d", now=now)
        assert bounded_7d["unpriced_models"] == unbounded_7d["unpriced_models"]

        monkeypatch.setattr(aggregator, "_BOUNDED_READS", True)
        all_usage = aggregator.get_tool_usage("codex", time_range="all", now=now)
        assert [row["model"] for row in all_usage["unpriced_models"]] == ["old-only-unpriced"]
    finally:
        pricing_module.PRICING_CATALOG._entries = orig_entries
        pricing_module.MODEL_PRICING.clear()
        pricing_module.MODEL_PRICING.update(orig_model_pricing)
        pricing_module._PRICING_STATES.clear()
        pricing_module._PRICING_STATES.update(orig_pricing_states)
        pricing_module._PRICING_INDEX_BY_KEY.clear()
        pricing_module._PRICING_INDEX_BY_KEY.update(orig_index_by_key)
        pricing_module._ACTIVE_PRICING_CACHE_KEY = orig_active_key
        pricing_module._USED_MODELS.clear()
        pricing_module._USED_MODELS.update(orig_used_models)
        pricing_module._APPLIED_PAIRS_VERSION.clear()
        pricing_module._APPLIED_PAIRS_VERSION.update(orig_applied_pairs)
        pricing_module._PRICING_INDEX_VERSION = orig_version
