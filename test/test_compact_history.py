"""History aggregation retains compact call semantics without decoding each row."""

from datetime import datetime, timezone

import pytest

from src.parsers import aggregator
from src.parsers.compact_events import CompactUsageEvents
from src.parsers.contracts import TokenUsage, UsageEvent, UsageSession


def test_compact_history_matches_unpacked_events():
    now = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)
    events = [
        UsageEvent(timestamp=datetime(2026, 12, 14, hour, tzinfo=timezone.utc), model="gpt-6-luna",
                   usage=TokenUsage(input_tokens=900, cached_input_tokens=600, output_tokens=100),
                   metadata={"service_tier": tier, "request_input_tokens": 900,
                             "tps_trustworthy": True, "tps_duration_seconds": 4,
                             "tps_output_tokens": 100, "ttft_seconds": 0.4, "ttft_kind": "turn"})
        for hour, tier in [(8, "default"), (9, "priority")]
    ]
    session = UsageSession(id="s", tool="codex", model="gpt-6-luna", created_at=events[0].timestamp,
                           usage=TokenUsage(input_tokens=1800, cached_input_tokens=1200, output_tokens=200),
                           events=events, call_count=2)
    packed = aggregator._serialize_extracted_session(session)
    plain = {**packed, "usage_events": list(packed["usage_events"])}
    expected = aggregator._aggregate_usage_history([plain], "all", now)
    expected_tiers = aggregator._aggregate_models([plain], "all", include_tier_details=True)

    # The same single decode can serve the model ledger and timeline without
    # constructing a full event dict (including the memo and token columns).
    catalog = aggregator.PRICING_CATALOG
    projected = list(packed["usage_events"]._priced_contributions(catalog, catalog.version))
    assert len(projected) == len(events)
    for row in projected:
        event, model, metrics, calls, cost = row
        assert set(event) == {"timestamp", "metadata"}
        assert model == "gpt-6-luna" and calls == 1
        assert metrics == (300, 600, 0, 100, 0, 1000)
        assert cost["cost_cached_usd"] > 0
    actual = aggregator._aggregate_usage_history([packed], "all", now)
    tiers = aggregator._aggregate_models([packed], "all", include_tier_details=True)
    assert actual == expected
    assert tiers == expected_tiers


@pytest.mark.parametrize("variant", ["selection", "placed", "unpriced", "old-catalog"])
def test_compact_history_falls_back_for_nonreusable_prices(variant):
    now = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)
    timestamp = datetime(2026, 12, 14, 8, tzinfo=timezone.utc)
    event = UsageEvent(timestamp=timestamp, model="gpt-6-luna",
                       usage=TokenUsage(input_tokens=900, cached_input_tokens=600, output_tokens=100),
                       metadata={"ttft_seconds": 0.4, "ttft_kind": "turn"})
    session = UsageSession(id="s", tool="codex", model="gpt-6-luna", created_at=timestamp,
                           usage=TokenUsage(input_tokens=900, cached_input_tokens=600, output_tokens=100),
                           events=[event], call_count=1)
    packed = aggregator._serialize_extracted_session(session)
    calls = packed["usage_events"]
    if variant == "selection":
        calls = calls.select([0])
    elif variant == "placed":
        calls = calls.select([0], {0: datetime(2026, 12, 13, 8, tzinfo=timezone.utc).isoformat()})
    elif variant == "unpriced":
        calls = CompactUsageEvents.from_state(calls.to_state())
    else:
        calls._pricing_version -= 1
    packed["usage_events"] = calls
    plain = {**packed, "usage_events": list(calls)}
    assert aggregator._aggregate_usage_history([packed], "all", now) == aggregator._aggregate_usage_history(
        [plain], "all", now,
    )
    assert aggregator._aggregate_models([packed], "all", include_tier_details=True) == aggregator._aggregate_models(
        [plain], "all", include_tier_details=True,
    )
