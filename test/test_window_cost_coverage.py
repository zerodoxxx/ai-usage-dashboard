"""The bill, Insights and Sessions must price the same selected calls."""

from datetime import datetime, timezone

import pytest

from src import app
from src.parsers import aggregator
from src.parsers.contracts import TokenUsage, UsageEvent, UsageSession
from src.usage_store import write_usage_sessions
from test_store_read_path import TestClient


@pytest.fixture
def client(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 10, 20, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setenv("AI_USAGE_TIMEZONE", "UTC")
    monkeypatch.setattr(aggregator, "datetime", Clock)
    monkeypatch.setattr(app, "refresh_pricing", lambda: None)
    return TestClient(app.app)


def _call(day, *, model="gpt-6-luna", tier="default"):
    return UsageEvent(
        timestamp=datetime(2026, 10, day, tzinfo=timezone.utc),
        model=model, usage=TokenUsage(input_tokens=1_000_000),
        metadata={"service_tier": tier}, event_id=f"call-{day}",
    )


def _store(*events):
    write_usage_sessions("codex", [UsageSession(
        id="usage", tool="codex", model="gpt-6-luna", created_at=events[0].timestamp,
        activity_at=events[-1].timestamp, events=list(events),
    )])


@pytest.mark.parametrize("missing", [_call(3, tier="unknown"), _call(3, model="no-such-model")])
def test_month_bill_and_insights_keep_the_same_partial_cost(client, missing):
    _store(_call(2), missing)
    bill = client.get("/api/usage?time_range=month&view=bill").json()
    full = client.get("/api/usage?time_range=month&include_cost_breakdown=true").json()
    assert bill["summary"] == full["summary"]
    assert bill["summary"]["cost_complete"] is False
    assert bill["summary"]["unpriced_models"] == [missing.model]
    assert bill["summary"]["cost_cached_usd"] == 0.1
    [top] = full["analytics"]["top_sessions"]
    assert (top["cost_cached_usd"], top["cost_available"], top["cost_partial"]) == (0.1, True, True)


@pytest.mark.parametrize(("dates", "cost", "available", "partial"), [
    ("all", 0.1, True, True),
    ("custom&start=2026-10-02&end=2026-10-02", 0.1, True, False),
    ("custom&start=2026-10-03&end=2026-10-03", 0, False, False),
])
def test_session_group_coverage_is_scoped_to_selected_calls(client, dates, cost, available, partial):
    _store(_call(2), _call(3, tier="unknown"))
    url = f"/api/usage/sessions?time_range={dates}"
    [group] = client.get(url + "&grouped=true").json()["sessions"]
    assert (group["cost_cached_usd"], group["cost_available"], group["cost_partial"]) == (cost, available, partial)
    [row] = client.get(url).json()["sessions"]
    assert row["total_cost_usd"] == row["cost_cached_usd"] == cost
    assert row["cost_available"] is (available and not partial)
