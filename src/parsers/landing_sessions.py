"""Prepare priced sessions from the landing reader's complete normalized calls."""

from __future__ import annotations

from copy import copy
from datetime import datetime
from typing import Any

from . import aggregator as ag
from .compact_events import CompactUsageEvents
from .contracts import CostEstimate, UsageSession


def materialize(session: UsageSession, calls: list[tuple]) -> tuple[dict[str, Any], frozenset, str] | None:
    """Return the regular serialized session when the call set needs no reconciliation.

    The caller checks rates, row provenance, and timestamps while reading the
    store. This helper refuses incomplete snapshots so the normal reader can
    account for residual usage and reported costs.
    """
    if (not calls or session.events or session.call_count != len(calls)
            or session.usage.total_tokens <= 0
            or (session.cost and (session.cost.source == "reported" or session.cost.reported_usd is not None))):
        return None

    usage = session.usage
    counters = [sum(call[index] for call in calls) for index in range(2, 9)]
    expected = (usage.uncached_input_tokens, usage.cached_input_tokens, usage.output_tokens,
                usage.reasoning_output_tokens, usage.cache_write_tokens)
    if (any(actual < target for actual, target in zip(counters, expected))
            or counters[4] != usage.cache_write_tokens
            or sum(counters[:3]) + counters[4] < usage.total_tokens):
        return None

    saved_sort = ag.session_sort_key(session)
    header = copy(session)
    names = {str(name).strip() for name in (header.model, *(call[0] for call in calls))
             if name and str(name).strip().lower() not in {"mixed", "unknown"}}
    if len(names) > 1:
        header.model = "mixed"
    elif names:
        header.model = next(iter(names))

    total_cost = sum(call[10] for call in calls)
    baseline = sum(call[11] for call in calls)
    savings = sum(call[12] for call in calls)
    header.cost = CostEstimate(cached_usd=total_cost, uncached_usd=baseline, savings_usd=savings,
                               source="estimated")
    cost_split = [0.0] * 4
    for call in calls:
        ag._add_cost_split(cost_split, call[13])
    serialized = ag._session_fields(header, tuple(cost_split), include_events=False)
    serialized["cost_available"] = True
    serialized["cost_source"] = "estimated"
    serialized["pricing_status"] = "estimated"
    local_tz = ag.local_timezone()
    fallback = ag._session_timestamp(serialized, local_tz)
    times = [fallback] if fallback is not None else []
    used: set[tuple[str | None, str]] = set()
    hint = str(header.provider or header.tool or "") or None
    if header.model:
        used.add((ag._model_provider(str(header.model), hint), str(header.model)))

    def rows():
        for (model, stamp, uncached, cached, output, reasoning, writes, short, long,
             metadata, cost, no_cache, saved, split) in calls:
            times.append(datetime.fromisoformat(stamp).astimezone(local_tz))
            event_model = model or (header.model if header.model != "mixed" else None)
            model_used = event_model or header.model
            if model_used:
                used.add((ag._model_provider(str(model_used), hint), str(model_used)))
            row = {
                "input_tokens": uncached + cached, "cached_input_tokens": cached,
                "uncached_input_tokens": uncached, "output_tokens": output,
                "reasoning_output_tokens": reasoning,
                "total_tokens": uncached + cached + output + writes,
                "cache_write_tokens": writes, "cache_write_5m_tokens": short,
                "cache_write_1h_tokens": long, "timestamp": stamp,
                "metadata": metadata,
                "_priced_cost": (ag.PRICING_CATALOG, ag.PRICING_CATALOG.version, None, {
                    "cost_cached_usd": cost, "cost_uncached_usd": no_cache,
                    "savings_usd": saved, "reported": False, "_cost_split_usd": split,
                }),
            }
            if event_model is not None:
                row["model"] = event_model
            yield row, ag._event_call_count(row), ag._event_timing(serialized, row), ag._event_ttft(serialized, row)

    try:
        packed = CompactUsageEvents.pack(rows(), fallback_time=ag._price_time(serialized, {}))
    except (OverflowError, TypeError, ValueError):
        return None
    if any(timestamp.fold for timestamp in times):
        from datetime import timezone
        bounds = (min(times, key=lambda value: value.astimezone(timezone.utc)),
                  max(times, key=lambda value: value.astimezone(timezone.utc)))
    else:
        bounds = (min(times), max(times))
    # UsageSession inserts the events after its cost and before metadata and
    # provider. Keep the same order for stable serialized responses.
    ordered: dict[str, Any] = {}
    for key, value in serialized.items():
        ordered[key] = value
        if key == "cost_source":
            ordered["usage_events"] = packed
    ordered["_usage_bounds"] = bounds
    return ordered, frozenset(used), saved_sort
