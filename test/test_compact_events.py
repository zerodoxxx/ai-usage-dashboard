"""Compact per-call storage in priced sessions must not change any aggregate."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

import src.parsers.aggregator as aggregator
from src.parsers.compact_events import CompactUsageEvents
from src.parsers.contracts import CostEstimate, TokenUsage, UsageEvent, UsageSession

START = datetime(2026, 9, 16, 1, tzinfo=timezone.utc)
DAY = datetime(2026, 9, 16, tzinfo=timezone.utc)


def _at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 9, 16, hour, minute, tzinfo=timezone.utc)


def _session(*, reported: bool = False) -> UsageSession:
    def event(event_id, timestamp, model, output=400, **fields) -> UsageEvent:
        return UsageEvent(
            event_id=event_id,
            timestamp=timestamp,
            model=model,
            usage=TokenUsage(input_tokens=1_000, cached_input_tokens=300, output_tokens=output),
            **fields,
        )

    events = [
        # Peak and off-peak events of a time-tiered model price differently.
        event("peak", _at(2), "deepseek-v4-flash", metadata={
            "tps_trustworthy": True, "tps_duration_seconds": 4, "tps_output_tokens": 400,
            "ttft_seconds": 0.5, "ttft_kind": "recorded", "source_hash": "x" * 64,
        }),
        event("off-peak", _at(14), "deepseek-v4-flash", metadata={"ttft_seconds": 1.5, "ttft_kind": "turn"}),
        event("other-model", _at(15), "gpt-5.6-sol", metadata={"call_count": 3}),
        event("synthetic", _at(16), "gpt-5.6-sol", metadata={
            "synthetic": "reported-call", "tps_trustworthy": True,
            "tps_duration_seconds": 4, "tps_output_tokens": 400,
        }),
        event("undated", None, "deepseek-v4-flash"),
    ]
    if reported:
        events[2].cost = CostEstimate(cached_usd=0.2, reported_usd=0.2, source="reported")
    return UsageSession(
        id="compact-parity",
        tool="codex",
        provider="codex",
        model="mixed",
        created_at=_at(1),
        usage=TokenUsage(input_tokens=6_000, cached_input_tokens=1_800, output_tokens=2_400),
        events=events,
        call_count=7,
    )


def _serialize(monkeypatch, *, compact: bool, reported: bool = False) -> dict:
    if not compact:
        def refuse(*_args, **_kwargs):
            raise ValueError("keep plain rows")

        monkeypatch.setattr(CompactUsageEvents, "pack", refuse)
    return aggregator._serialize_extracted_session(_session(reported=reported))


def _assert_same_events(compact: dict, plain: dict) -> None:
    """Every field the aggregation helpers read, event by event and in order."""
    for compact_event, plain_event in zip(compact["usage_events"], plain["usage_events"], strict=True):
        uncached, cached, writes, output, *_ = aggregator._event_metrics(plain_event)
        assert aggregator._event_metrics(compact_event) == aggregator._event_metrics(plain_event)
        assert aggregator._event_call_count(compact_event) == aggregator._event_call_count(plain_event)
        assert aggregator._event_timing(compact, compact_event) == aggregator._event_timing(plain, plain_event)
        assert aggregator._event_ttft(compact, compact_event) == aggregator._event_ttft(plain, plain_event)
        assert compact_event.get("timestamp") == plain_event.get("timestamp")
        assert compact_event.get("model") == plain_event.get("model")
        assert aggregator._event_cost(compact, compact_event, uncached, cached, output, writes) == (
            aggregator._event_cost(plain, plain_event, uncached, cached, output, writes)
        )


@pytest.mark.parametrize("reported", [False, True])
def test_compact_session_matches_plain_rows_in_every_aggregation(monkeypatch, reported) -> None:
    with monkeypatch.context() as patch:
        plain = _serialize(patch, compact=False, reported=reported)
    compact = _serialize(monkeypatch, compact=True, reported=reported)
    assert isinstance(compact["usage_events"], CompactUsageEvents)
    assert isinstance(plain["usage_events"], list)

    for tool in ("codex", "all"):
        assert aggregator._build_usage_data([compact], tool) == aggregator._build_usage_data([plain], tool)
    for start, end, include_end in [
        (_at(0), _at(3), False), (_at(14), _at(23), True), (_at(0), _at(23, 59), True),
    ]:
        sliced_compact = aggregator._slice_session(compact, start, end, include_end)
        sliced_plain = aggregator._slice_session(plain, start, end, include_end)
        assert aggregator._strip_usage_events(sliced_compact or {}) == aggregator._strip_usage_events(sliced_plain or {})
        if sliced_plain is not None:
            _assert_same_events(sliced_compact, sliced_plain)
    _assert_same_events(compact, plain)


def test_compact_event_prices_follow_a_pricing_refresh(monkeypatch) -> None:
    compact = _serialize(monkeypatch, compact=True)
    event = next(item for item in compact["usage_events"] if item.get("model") == "gpt-5.6-sol")
    memoized = aggregator._event_cost(compact, event, 700, 300, 400)
    assert event["_priced_cost"][3] == memoized

    # register() replaces the entries; this restores them for later tests.
    monkeypatch.setattr(aggregator.PRICING_CATALOG, "_entries", aggregator.PRICING_CATALOG._entries)
    provider = aggregator._model_provider("gpt-5.6-sol", "codex")
    aggregator.PRICING_CATALOG.register(
        provider, "gpt-5.6-sol", {"uncached_input": 100.0, "cached_input": 10.0, "output": 500.0},
    )

    # The memo predates the new rates, so the event is priced again from its own fields.
    refreshed = aggregator._event_cost(compact, event, 700, 300, 400)
    unmemoized = {key: value for key, value in event.items() if key != "_priced_cost"}
    assert refreshed != memoized
    assert refreshed == aggregator._event_cost(compact, unmemoized, 700, 300, 400)


def test_time_dependent_memo_of_an_undated_event_keeps_the_session_time(monkeypatch) -> None:
    # Without the session fallback the memo would never match, silently repricing every pass.
    compact = _serialize(monkeypatch, compact=True)
    undated = next(
        event for event in compact["usage_events"]
        if "timestamp" not in event and event.get("model") == "deepseek-v4-flash"
    )
    assert undated["_priced_cost"][2] == (compact["created_at"],)


def test_compact_events_behave_as_a_sequence(monkeypatch) -> None:
    events = _serialize(monkeypatch, compact=True)["usage_events"]
    everything = list(events)
    count = len(events)
    assert count == len(everything) >= 5 and events
    assert [event.get("model") for event in events[1:3]] == ["deepseek-v4-flash", "gpt-5.6-sol"]
    assert events[0]["input_tokens"] == 1_000
    assert events[count - 1] == everything[-1]
    assert events[-1] == everything[-1] and events[-count] == everything[0]
    for outside in (count, -count - 1):
        with pytest.raises(IndexError):
            events[outside]
