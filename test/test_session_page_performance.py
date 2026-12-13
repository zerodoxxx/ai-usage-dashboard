"""Grouped session paging reuses only valid, isolated time-window rows."""

from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

from src.parsers import aggregator, session_lineage
from src.parsers.contracts import TokenUsage, UsageEvent, UsageSession
from src.usage_store import write_usage_sessions


def _session(session_id, timestamp):
    usage = TokenUsage(input_tokens=100, output_tokens=10)
    return UsageSession(
        id=session_id, tool="claude-code", model="claude-opus-4-6", title=session_id,
        created_at=timestamp, activity_at=timestamp, usage=usage,
        events=[UsageEvent(timestamp=timestamp, model="claude-opus-4-6", usage=usage)],
        call_count=1,
    )


def test_grouped_pages_reuse_window_and_refresh_boundaries_and_store(monkeypatch):
    now = datetime(2026, 10, 1, 12, tzinfo=timezone.utc)
    clock = [now]
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    monkeypatch.setattr(aggregator, "_resolve_now", lambda now=None: now or clock[0])
    monkeypatch.setattr(session_lineage, "_PARENTS_CACHE", None)
    write_usage_sessions("claude-code", [
        _session("old", now - timedelta(days=7) + timedelta(seconds=5)),
        _session("recent", now - timedelta(days=1)),
    ])
    slice_session = Mock(wraps=aggregator._slice_session)
    monkeypatch.setattr(aggregator, "_slice_session", slice_session)

    first = aggregator.get_tool_sessions("claude-code", time_range="7d", grouped=True, limit=1)
    calls = slice_session.call_count
    second = aggregator.get_tool_sessions("claude-code", time_range="7d", grouped=True, offset=1, limit=1)
    found = aggregator.get_tool_sessions("claude-code", time_range="7d", grouped=True, q="old")
    assert calls > 0
    assert slice_session.call_count == calls
    assert first["total"] == second["total"] == 2
    assert [row["id"] for row in found["sessions"]] == ["old"]
    first["sessions"][0]["title"] = "mutated"
    repeated = aggregator.get_tool_sessions("claude-code", time_range="7d", grouped=True)
    assert repeated["sessions"][0]["title"] != "mutated"

    clock[0] += timedelta(seconds=10)
    expired = aggregator.get_tool_sessions("claude-code", time_range="7d", grouped=True)
    assert expired["total"] == 1
    assert slice_session.call_count > calls
    write_usage_sessions("claude-code", [_session("new", clock[0])])
    refreshed = aggregator.get_tool_sessions("claude-code", time_range="7d", grouped=True)
    assert {row["id"] for row in refreshed["sessions"]} == {"new", "recent"}


def test_grouped_pages_reload_lineage(monkeypatch, tmp_path):
    now_fixed = datetime(2026, 10, 1, 12, tzinfo=timezone.utc)
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    monkeypatch.setattr(aggregator, "_resolve_now", lambda now=None: now or now_fixed)
    monkeypatch.setattr(session_lineage, "_PARENTS_CACHE", None)
    write_usage_sessions("claude-code", [
        _session("driver", now_fixed - timedelta(days=1)),
        _session("agent-child", now_fixed - timedelta(days=1)),
    ])
    before = aggregator.get_tool_sessions("claude-code", time_range="7d", grouped=True)
    path = (tmp_path / ".isolated-home" / ".claude" / "projects" / "p" / "driver"
            / "subagents" / "agent-child.jsonl")
    path.parent.mkdir(parents=True)
    path.touch()
    monkeypatch.setattr(session_lineage, "_PARENTS_CACHE", None)
    after = aggregator.get_tool_sessions("claude-code", time_range="7d", grouped=True)
    assert before["total"] == 2
    assert after["total"] == 1
    assert after["sessions"][0]["id"] == "driver"


def test_grouped_window_changes_match_fresh_results(monkeypatch):
    clock = [datetime(2026, 9, 30, 23, 59, 58, tzinfo=timezone.utc)]
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    monkeypatch.setattr(aggregator, "_resolve_now", lambda now=None: now or clock[0])
    monkeypatch.setattr(session_lineage, "_PARENTS_CACHE", None)
    write_usage_sessions("claude-code", [
        _session("september", datetime(2026, 9, 30, 12, tzinfo=timezone.utc)),
        _session("october", datetime(2026, 10, 1, 0, 0, 1, tzinfo=timezone.utc)),
    ])

    def check(options, expected):
        cached = aggregator.get_tool_sessions("claude-code", grouped=True, **options)
        assert {row["id"] for row in cached["sessions"]} == expected
        assert aggregator.get_tool_sessions("claude-code", grouped=True, **options) == cached
        aggregator._SESSION_CACHE.clear()
        assert aggregator.get_tool_sessions("claude-code", grouped=True, **options) == cached

    check({"time_range": "month"}, {"september"})
    clock[0] += timedelta(seconds=4)
    check({"time_range": "month"}, {"october"})
    check({"time_range": "custom", "start": "2026-09-30", "end": "2026-09-30"}, {"september"})
    check({"time_range": "custom", "start": "2026-10-01", "end": "2026-10-01"}, {"october"})
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "America/New_York")
    check({"time_range": "month"}, {"september", "october"})


def test_first_grouped_month_page_reuses_bill_window(monkeypatch):
    now_fixed = datetime(2026, 10, 15, 12, tzinfo=timezone.utc)
    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    monkeypatch.setattr(aggregator, "_resolve_now", lambda now=None: now or now_fixed)
    monkeypatch.setattr(session_lineage, "_PARENTS_CACHE", None)
    write_usage_sessions("claude-code", [
        _session("tied-first", now_fixed - timedelta(days=1)),
        _session("tied-second", now_fixed - timedelta(days=1)),
        _session("older", now_fixed - timedelta(days=2)),
    ])
    aggregator.get_tool_usage(
        time_range="month", include_sessions=False, include_cost_breakdown=True,
        defer=("heatmap", "comparison", "session_groups"), now=now_fixed,
    )
    slice_session = Mock(wraps=aggregator._slice_session)
    monkeypatch.setattr(aggregator, "_slice_session", slice_session)
    first = aggregator.get_tool_sessions(time_range="month", grouped=True)
    calls = slice_session.call_count
    aggregator._SESSION_CACHE.clear()
    fresh = aggregator.get_tool_sessions(time_range="month", grouped=True)
    assert first == fresh
    assert first["total"] == 3
    assert calls == 0
