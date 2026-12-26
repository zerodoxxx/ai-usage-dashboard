"""The model ledger and the calendar consume the same usage records."""

from datetime import datetime, timezone

import pytest

from src.parsers.aggregator import get_tool_usage
from src.parsers.compact_events import CompactUsageEvents
from src.parsers.contracts import CostEstimate, TokenUsage, UsageEvent, UsageSession
from src.usage_store import write_usage_sessions

NOW = datetime(2026, 10, 22, 12, tzinfo=timezone.utc)


def test_history_decodes_each_compact_event_once(monkeypatch):
    # Count actual decodes, independent of the speed of the test machine.
    events = [
        UsageEvent(timestamp=NOW, model=model, usage=TokenUsage(input_tokens=100), event_id=str(i))
        for i, model in enumerate(["gpt-6-luna", "gpt-6-sol"] * 25)
    ]
    write_usage_sessions("codex", [UsageSession(id="calls", tool="codex", events=events)])
    decoded = 0
    decode = CompactUsageEvents._event

    def count(self, *args):
        nonlocal decoded
        decoded += 1
        return decode(self, *args)

    monkeypatch.setattr(CompactUsageEvents, "_event", count)
    data = get_tool_usage(time_range="all", now=NOW)
    assert data["summary"]["call_count"] == len(events)
    assert sum(row["call_count"] for row in data["models"]) == len(events)
    assert sum(row["call_count"] for row in data["timeline"]) == len(events)
    assert decoded == len(events)


@pytest.mark.parametrize("time_range", ["all", "month"])
def test_reported_session_without_call_detail_keeps_usage_in_every_bucket(monkeypatch, time_range):
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    write_usage_sessions("codex", [UsageSession(
        id="aggregate", tool="codex", model="gpt-6-luna", created_at=NOW, activity_at=NOW,
        usage=TokenUsage(input_tokens=800, cached_input_tokens=500, output_tokens=200),
        cost=CostEstimate(cached_usd=5, reported_usd=5, source="reported"), call_count=20,
    )])
    data = get_tool_usage(time_range=time_range, now=NOW)
    assert data["summary"]["total_tokens"] == 1_000
    assert data["models"][0]["total_tokens"] == 1_000
    for key in ("timeline", "heatmap_daily", "hourly_timeline"):
        assert sum(row["total_tokens"] for row in data[key]) == 1_000
        assert sum(row["call_count"] for row in data[key]) == 20
        assert sum(row["cost_cached_usd"] for row in data[key]) == 5


def test_undated_call_uses_the_session_end_for_time_dependent_prices(monkeypatch):
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    end = datetime(2026, 9, 16, 14, tzinfo=timezone.utc)
    write_usage_sessions("codex", [UsageSession(
        id="undated", tool="codex", model="deepseek-v4-flash", end_time=end,
        events=[UsageEvent(model="deepseek-v4-flash", usage=TokenUsage(input_tokens=1_000_000))],
    )])
    data = get_tool_usage(time_range="all", now=end)
    assert data["summary"]["cost_cached_usd"] == 0.15
    assert data["models"][0]["est_cost_cached_usd"] == 0.15
    assert data["timeline"][0]["cost_cached_usd"] == 0.15
