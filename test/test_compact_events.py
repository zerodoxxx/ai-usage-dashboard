"""Compact per-call storage in priced sessions must not change any aggregate."""

from __future__ import annotations

import json
import sys
from array import array
from base64 import b64decode, b64encode
from datetime import datetime, timezone

import pytest

import src.parsers.aggregator as aggregator
from src.parsers.compact_events import CompactUsageEvents
from src.parsers.contracts import CostEstimate, TokenUsage, UsageEvent, UsageSession

START = datetime(2026, 9, 16, 1, tzinfo=timezone.utc)
DAY = datetime(2026, 9, 16, tzinfo=timezone.utc)


@pytest.mark.parametrize("tier", ["default", "priority", "fast", "ultrafast", "unknown"])
def test_service_tier_survives_compaction_and_restart_cache(tier) -> None:
    row = {"input_tokens": 10, "output_tokens": 5,
           "token_source": "reported", "metadata": {"service_tier": tier}}
    packed = CompactUsageEvents.pack([(row, 2, (5, 2.0), (0.5, "turn"))], fallback_time=None)
    restored = CompactUsageEvents._from_cache_state(packed._cache_state(None, None), None, None)
    for event in (packed[0], restored[0]):
        assert event["metadata"]["service_tier"] == tier
        assert event["metadata"]["call_count"] == 2
        assert event["metadata"]["tps_duration_seconds"] == 2.0
        assert event["metadata"]["ttft_kind"] == "turn"
        assert event["token_source"] == "reported"


def test_restart_cache_rejects_unknown_tier_flag() -> None:
    packed = CompactUsageEvents.pack([({}, 1, None, None)], fallback_time=None)._cache_state(None, None)
    ints = array("q")
    ints.frombytes(b64decode(packed["ints"]))
    ints[-1] |= 7 << 10
    packed["ints"] = b64encode(ints.tobytes()).decode("ascii")
    with pytest.raises(ValueError, match="invalid event flags"):
        CompactUsageEvents._from_cache_state(packed, None, None)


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


def _window_session(*, missing: bool = False, mixed_cost: bool = False,
                    malformed: bool = False, negative: bool = False) -> dict:
    catalog = aggregator.PRICING_CATALOG
    rows = []
    for hour, model, reported in ((2, "gpt-5.6-sol", False), (3, "deepseek-v4-flash", True)):
        timestamp = _at(hour).isoformat()
        cost = {"cost_cached_usd": 0.123456, "cost_uncached_usd": 0.234567,
                "savings_usd": 0.111111, "reported": reported,
                "_cost_split_usd": (0.01, 0.02, 0.03, 0.063456)}
        row = {"model": model, "input_tokens": 100,
               "cached_input_tokens": 20, "output_tokens": 10,
               "total_tokens": 110}
        if not (missing and hour == 3):
            row["timestamp"] = "bad+00:00" if malformed and hour == 3 else timestamp
        if negative and hour == 3:
            row["input_tokens"] = -1
        if not (mixed_cost and hour == 3):
            row["_priced_cost"] = (catalog, catalog.version, (timestamp,), cost)
        rows.append((row, 1, None, None))
    return {"id": "window", "tool": "codex", "provider": "codex", "model": "mixed",
            "created_at": _at(1).isoformat(), "_usage_bounds": (_at(1), _at(3)),
            "usage_events": CompactUsageEvents.pack(rows, fallback_time=None)}


def test_fully_covered_compact_slice_matches_generic_without_materializing(monkeypatch) -> None:
    session = _window_session()
    plain = {**session, "usage_events": list(session["usage_events"])}
    expected_models = set()
    expected_membership = aggregator._WindowMembership(_at(0), _at(4))
    expected = aggregator._slice_session(plain, _at(0), _at(4), True,
                                         membership=expected_membership, unreported_models=expected_models)
    actual_models = set()
    actual_membership = aggregator._WindowMembership(_at(0), _at(4))
    with monkeypatch.context() as patch:
        def refuse(*_args, **_kwargs):
            raise AssertionError("the full-window slice materialized an event")
        patch.setattr(CompactUsageEvents, "_event", refuse)
        actual = aggregator._slice_session(session, _at(0), _at(4), True,
                                           membership=actual_membership, unreported_models=actual_models)
    assert aggregator._strip_usage_events(actual, keep_cost_split=True) == aggregator._strip_usage_events(expected, keep_cost_split=True)
    assert list(actual["usage_events"]) == list(expected["usage_events"])
    assert actual_membership == expected_membership
    assert actual_models == expected_models


@pytest.mark.parametrize("case", ["partial", "missing", "stale", "mixed_cost", "malformed", "negative", "view"])
def test_compact_slice_falls_back_for_unsupported_inputs(monkeypatch, case) -> None:
    session = _window_session(missing=case == "missing", mixed_cost=case == "mixed_cost",
                              malformed=case == "malformed", negative=case == "negative")
    events = session["usage_events"]
    start, end = _at(0), _at(4)
    if case == "partial":
        end = _at(2)
    elif case == "stale":
        events._pricing_version -= 1
    elif case == "view":
        events = session["usage_events"] = events.select(range(len(events)))
    plain = {**session, "usage_events": list(events)}
    expected_models = set()
    expected_membership = aggregator._WindowMembership(start, end)
    expected = aggregator._slice_session(plain, start, end, True,
                                         membership=expected_membership, unreported_models=expected_models)
    calls = []
    original = CompactUsageEvents._event
    def count(self, *args):
        calls.append(1)
        return original(self, *args)
    monkeypatch.setattr(CompactUsageEvents, "_event", count)
    models = set()
    membership = aggregator._WindowMembership(start, end)
    result = aggregator._slice_session(session, start, end, True, membership=membership, unreported_models=models)
    assert result is not None
    assert calls
    assert aggregator._strip_usage_events(result, keep_cost_split=True) == aggregator._strip_usage_events(expected, keep_cost_split=True)
    assert membership == expected_membership
    assert models == expected_models


@pytest.mark.parametrize("include_end", [False, True])
def test_compact_slice_end_boundary_matches_plain(monkeypatch, include_end) -> None:
    session = _window_session()
    plain = {**session, "usage_events": list(session["usage_events"])}
    start, end = _at(0), _at(3)
    expected_membership = aggregator._WindowMembership(start, end, include_end)
    membership = aggregator._WindowMembership(start, end, include_end)
    expected = aggregator._slice_session(plain, start, end, include_end, membership=expected_membership)
    actual = aggregator._slice_session(session, start, end, include_end, membership=membership)
    assert aggregator._strip_usage_events(actual, keep_cost_split=True) == aggregator._strip_usage_events(expected, keep_cost_split=True)
    assert membership == expected_membership
    assert len(actual["usage_events"]) == (2 if include_end else 1)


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


def test_history_and_heatmap_resolve_repeated_models_once_per_build(monkeypatch) -> None:
    session = _serialize(monkeypatch, compact=True)
    session["usage_events"] = list(session["usage_events"]) * 10
    resolve = aggregator.PRICING_CATALOG.resolve
    calls = []

    def counted(model, provider=None):
        calls.append((model, provider))
        return resolve(model, provider)

    monkeypatch.setattr(aggregator.PRICING_CATALOG, "resolve", counted)
    history = aggregator._aggregate_usage_history([session], "all", _at(23))
    assert len(history.data["models"]) == 3
    assert len(calls) <= 8
    calls.clear()
    models = {}
    aggregator._build_heatmap_daily([session], DAY.date(), DAY.date(), timezone.utc, _at(23), model_days=models)
    assert len(models) == 3
    assert len(calls) <= 4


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


def test_private_cache_round_trip_rebinds_prices_and_preserves_event_data(monkeypatch) -> None:
    events = _serialize(monkeypatch, compact=True, reported=True)["usage_events"]
    catalog = aggregator.PRICING_CATALOG
    encoded = json.dumps(events._cache_state(catalog, catalog.version), allow_nan=False)
    assert "source_hash" not in encoded
    rebound_catalog = object()
    rebound_version = 99
    loaded = CompactUsageEvents._from_cache_state(json.loads(encoded), rebound_catalog, rebound_version)

    assert len(loaded) == len(events)
    assert any("_priced_cost" in event for event in events)
    for original, restored in zip(events, loaded, strict=True):
        if "_priced_cost" in original:
            _, _, cost_time, cost = original["_priced_cost"]
            original["_priced_cost"] = (rebound_catalog, rebound_version, cost_time, cost)
        assert restored == original


def test_only_unsliced_events_with_current_price_memos_can_be_cached(monkeypatch) -> None:
    events = _serialize(monkeypatch, compact=True)["usage_events"]
    catalog = aggregator.PRICING_CATALOG
    with pytest.raises(ValueError):
        events.select(range(len(events)))._cache_state(catalog, catalog.version)
    with pytest.raises(ValueError):
        events._cache_state(object(), catalog.version)
    with pytest.raises(ValueError):
        events._cache_state(catalog, catalog.version + 1)

    unmemoized = CompactUsageEvents.from_state(events.to_state())
    packed = unmemoized._cache_state(catalog, catalog.version)
    restored = CompactUsageEvents._from_cache_state(packed, catalog, catalog.version)
    assert list(restored) == [
        {key: value for key, value in event.items() if key != "_priced_cost"} for event in events
    ]


def test_private_cache_rejects_inconsistent_columns(monkeypatch) -> None:
    events = _serialize(monkeypatch, compact=True)["usage_events"]
    catalog = aggregator.PRICING_CATALOG
    packed = events._cache_state(catalog, catalog.version)
    ints = array("q")
    ints.frombytes(b64decode(packed["ints"]))
    ints[12] |= 1 << 20
    for changes in (
        {"byteorder": "big" if sys.byteorder == "little" else "little"},
        {"count": len(events) + 1},
        {"ints": "not-valid-base64!"},
        {"ints": b64encode(ints.tobytes()).decode("ascii")},
        {"floats": b64encode(b"\x00").decode("ascii")},
        {"models": [True] * len(events)},
        {"reported": [[len(events), [1.0, 2.0, 3.0]]]},
        {"selection": [0]},
    ):
        with pytest.raises(ValueError):
            CompactUsageEvents._from_cache_state(packed | changes, catalog, catalog.version)


def test_packing_refuses_memos_from_different_revisions() -> None:
    catalog = object()
    cost = {"cost_cached_usd": 1.0, "cost_uncached_usd": 2.0, "savings_usd": 1.0}
    rows = [({"_priced_cost": (catalog, version, None, cost)}, 1, None, None) for version in (1, 2)]
    with pytest.raises(ValueError, match="pricing context"):
        CompactUsageEvents.pack(rows, fallback_time=None)


@pytest.mark.parametrize(
    ("column", "bad_value"), [(0, float("inf")), (1, float("inf")), (2, float("nan")), (5, float("inf"))],
)
def test_private_cache_rejects_nonfinite_active_float_columns(monkeypatch, column, bad_value) -> None:
    events = _serialize(monkeypatch, compact=True)["usage_events"]
    catalog = aggregator.PRICING_CATALOG
    packed = events._cache_state(catalog, catalog.version)
    floats = array("d")
    floats.frombytes(b64decode(packed["floats"]))
    floats[column] = bad_value
    corrupted = packed | {"floats": b64encode(floats.tobytes()).decode("ascii")}
    with pytest.raises(ValueError, match="nonfinite"):
        CompactUsageEvents._from_cache_state(corrupted, catalog, catalog.version)


def test_private_cache_rejects_nonfinite_reported_costs(monkeypatch) -> None:
    events = _serialize(monkeypatch, compact=True, reported=True)["usage_events"]
    catalog = aggregator.PRICING_CATALOG
    packed = events._cache_state(catalog, catalog.version)
    corrupted = packed | {"reported": [[0, [float("nan"), None, None]]]}
    with pytest.raises(ValueError, match="nonfinite"):
        CompactUsageEvents._from_cache_state(corrupted, catalog, catalog.version)
