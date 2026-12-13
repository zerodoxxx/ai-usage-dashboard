"""Bucket cache rates remain weighted while event counts grow."""

from datetime import datetime, timezone
from unittest.mock import Mock

from src.parsers import aggregator


def test_bucket_cache_rates_do_not_recalculate_for_every_event(monkeypatch):
    now = datetime(2026, 9, 16, 23, tzinfo=timezone.utc)
    timestamp = datetime(2026, 9, 16, 10, tzinfo=timezone.utc).isoformat()
    events = [
        {"timestamp": timestamp, "model": "gpt-5.6-sol", "input_tokens": 100,
         "cached_input_tokens": 20, "cache_write_tokens": 40, "output_tokens": 10},
        {"timestamp": timestamp, "model": "gpt-5.6-sol", "input_tokens": 200,
         "cached_input_tokens": 100, "cache_write_tokens": 10, "output_tokens": 20},
    ]

    def measure(repetitions):
        session = {
            "id": "one", "tool": "codex", "model": "gpt-5.6-sol",
            "created_at": timestamp, "usage_events": events * repetitions,
            "uncached_input": 180 * repetitions, "cached_input": 120 * repetitions,
            "cache_write": 50 * repetitions, "output": 30 * repetitions,
            "total_tokens": 380 * repetitions, "call_count": 2 * repetitions,
        }
        spy = Mock(wraps=original)
        monkeypatch.setattr(aggregator, "cache_hit_rate", spy)
        data = aggregator._build_usage_data([session], "codex", window_start=now.replace(hour=0), window_end=now)
        heatmap = aggregator._build_heatmap_daily([session], now.date(), now.date(), timezone.utc, now)
        assert data["timeline"][0]["cache_hit_rate"] == 34.29
        assert data["hourly_timeline"][10]["cache_hit_rate"] == 34.29
        assert heatmap[0]["cache_hit_rate"] == 34.29
        return spy.call_count

    original = aggregator.cache_hit_rate
    few_calls = measure(1)
    many_calls = measure(100)
    assert many_calls <= few_calls + 2
