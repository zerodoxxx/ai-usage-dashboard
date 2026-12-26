"""Aggregator for multi-tool AI usage metrics."""

from __future__ import annotations

import hashlib
import logging
import math
import os
from calendar import monthrange
from collections import OrderedDict, defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field, fields
from datetime import date, datetime, timedelta, timezone
_REAL_DATETIME = datetime
from decimal import Decimal
from itertools import count
from pathlib import Path
from statistics import median
from threading import Lock, RLock
from typing import Any, Callable, Collection, Iterable, Iterator, Mapping, NamedTuple, Sequence

from ..pricing import (
    MODEL_PRICING,
    PRICING_CATALOG,
    apply_used_model_rates,
    calculate_event_cost_strict,
    calculate_cost_strict,
    codex_context_rates,
    codex_tier_multiplier,
)
from ..timezones import local_timezone, timezone_name
from .compact_events import CompactUsageEvents
from .contracts import CostEstimate, TokenUsage, UsageEvent, UsageSession, UsageSource, cache_hit_rate
from .estimate_coverage import build_estimate_coverage
from .restart_cache import MonthCache
from .spend_decomposition import decompose_spend
from .source_registry import SOURCE_REGISTRY, SourceRegistry, normalize_source_key
from .store_source import (
    StoreUsageSource, antigravity_store_source, claude_store_source, codex_store_source, session_sort_key,
)

_CANONICAL_MODELS: dict[str, str] = {k.lower(): k for k in MODEL_PRICING}
_TIME_RANGES = {"all", "month", "today", "30d", "7d", "24h", "custom"}
# Priced sessions hold events compactly; sliced and hand-built sessions hold dict lists.
_EVENT_SEQUENCES = (list, CompactUsageEvents)
_WEEKDAY_LABELS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_SESSION_CACHE: OrderedDict[tuple[Any, ...], _PricedSessions] = OrderedDict()
_SESSION_CACHE_LOCK = RLock()
_SESSION_CACHE_LIMIT = 6
_FIXED_RANGE_CACHE_LIMIT = 2
_ROLLING_RANGE_CACHE_LIMIT = 2
_BOUNDED_READS = True
_DEFER_VALUES = frozenset({"heatmap", "comparison", "session_groups"})
_COST_SPLIT_KEYS = ("cache_read", "cache_write", "input", "output")
_CostSplit = tuple[float, ...]


class _SessionEntry(NamedTuple):
    marker: tuple
    ctx: tuple[Any, ...]
    serialized: dict[str, Any]
    used_models: frozenset[tuple[str | None, str]]
    sort_key: str
    database_identity: tuple[Any, ...] = ()
    store_revision: str | None = None
    usage_fingerprint: str | None = None


_SESSION_ENTRY_CACHE: dict[tuple[str, str, str], _SessionEntry] = {}
_LOGGER = logging.getLogger(__name__)
DEFAULT_SOURCE_REGISTRY = SOURCE_REGISTRY
# The dashboard reads only the shared SQLite usage store; it never parses
# provider transcripts or logs. Writers import the parsers separately.
_BUILTIN_STORE_SOURCES = (codex_store_source(), antigravity_store_source(), claude_store_source())
for _builtin_source in _BUILTIN_STORE_SOURCES:
    if DEFAULT_SOURCE_REGISTRY.lookup(_builtin_source.key) is None:
        DEFAULT_SOURCE_REGISTRY.register(_builtin_source)


def _normalize_time_range(time_range: str | None) -> str:
    """Normalize and validate a usage time-range identifier."""
    normalized = str(time_range or "all").strip().lower()
    if normalized not in _TIME_RANGES:
        raise ValueError(
            f"Unsupported time range: {time_range!r}. Expected one of: all, month, today, 30d, 7d, 24h, custom."
        )
    return normalized


def _normalize_defer(defer: Iterable[str]) -> frozenset[str]:
    """Validate and normalize requested deferred payload sections."""
    if isinstance(defer, (str, bytes)):
        raise ValueError(
            f"Unsupported defer argument: {defer!r}. "
            "Expected an iterable of 'comparison', 'heatmap', or 'session_groups'."
        )
    normalized: set[str] = set()
    for item in defer:
        if not isinstance(item, str) or item not in _DEFER_VALUES:
            raise ValueError(
                f"Unsupported defer value: {item!r}. Expected one of: comparison, heatmap, session_groups."
            )
        normalized.add(item)
    return frozenset(normalized)


def _resolve_now(now: datetime | None = None) -> datetime:
    """Resolve an optional reference clock once in the dashboard timezone."""
    dashboard_tz = local_timezone()
    if now is None:
        return datetime.now(dashboard_tz)
    if now.tzinfo is None:
        return now.replace(tzinfo=dashboard_tz)
    return now.astimezone(dashboard_tz)


def _parse_custom_range(
    start: str | None,
    end: str | None,
    now: datetime | None = None,
    local_tz=None,
) -> tuple[datetime, datetime]:
    """Parse local-calendar bounds, defaulting a missing end to now."""
    if not start:
        raise ValueError("Custom time range requires a 'start' query parameter (YYYY-MM-DD).")
    try:
        start_date = datetime.strptime(str(start).strip(), "%Y-%m-%d")
    except (TypeError, ValueError):
        raise ValueError(
            f"Invalid custom start date: {start!r}. Expected format YYYY-MM-DD."
        )
    dashboard_tz = local_tz or local_timezone()
    start_dt = start_date.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=dashboard_tz)
    if end:
        try:
            end_date = datetime.strptime(str(end).strip(), "%Y-%m-%d")
        except (TypeError, ValueError):
            raise ValueError(
                f"Invalid custom end date: {end!r}. Expected format YYYY-MM-DD."
            )
        end_dt = end_date.replace(
            hour=23, minute=59, second=59, microsecond=999999, tzinfo=dashboard_tz
        )
    else:
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        end_dt = current.astimezone(dashboard_tz)
    if start_dt > end_dt:
        if end:
            raise ValueError(
                f"Invalid custom range: start date {start!r} is after end date {end!r}."
            )
        raise ValueError(f"Invalid custom range: start date {start!r} is after the current time.")
    return start_dt, end_dt


def _coerce_timestamp(value: Any, local_tz) -> datetime | None:
    """Parse an epoch or ISO timestamp and normalize it to ``local_tz``."""
    if value is None or isinstance(value, bool):
        return None

    if isinstance(value, (int, float)):
        try:
            seconds = float(value)
            if seconds > 1e11:
                seconds /= 1000.0
            return _REAL_DATETIME.fromtimestamp(seconds, timezone.utc).astimezone(local_tz)
        except (TypeError, ValueError, OSError, OverflowError):
            return None

    raw = str(value).strip()
    if not raw:
        return None

    # Some local data sources serialize epoch values as strings.
    try:
        seconds = float(raw)
        if seconds > 1e11:
            seconds /= 1000.0
        return _REAL_DATETIME.fromtimestamp(seconds, timezone.utc).astimezone(local_tz)
    except (TypeError, ValueError, OSError, OverflowError):
        pass

    try:
        iso_value = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
        parsed = _REAL_DATETIME.fromisoformat(iso_value)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=local_tz)
        return parsed.astimezone(local_tz)
    except (TypeError, ValueError, OverflowError):
        return None


def _time_range_cutoff(
    time_range: str,
    now: datetime | None = None,
    start: str | None = None,
    end: str | None = None,
) -> tuple[datetime | None, datetime]:
    """Return the inclusive lower bound and current time for a range.

    Today, calendar-month and custom-date boundaries use the dashboard's DST-aware
    local timezone. Relative ranges are measured back from the current instant.
    """
    normalized = _normalize_time_range(time_range)
    dashboard_tz = local_timezone()
    if now is None:
        current = datetime.now(dashboard_tz)
    elif now.tzinfo is None:
        current = now.replace(tzinfo=dashboard_tz)
    else:
        current = now.astimezone(dashboard_tz)

    if normalized == "custom":
        custom_start, custom_end = _parse_custom_range(
            start,
            end,
            current,
            local_tz=dashboard_tz,
        )
        return custom_start, custom_end
    if normalized == "all":
        return None, current
    if normalized == "month":
        cutoff = current.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    elif normalized == "today":
        cutoff = current.replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
    elif normalized == "30d":
        cutoff = (current.astimezone(timezone.utc) - timedelta(days=30)).astimezone(current.tzinfo)
    elif normalized == "7d":
        cutoff = (current.astimezone(timezone.utc) - timedelta(days=7)).astimezone(current.tzinfo)
    else:  # 24h
        cutoff = (current.astimezone(timezone.utc) - timedelta(hours=24)).astimezone(current.tzinfo)
    return cutoff, current


def _session_timestamp(session: dict[str, Any], local_tz) -> datetime | None:
    """Get the best available timestamp for a session."""
    for key in ("created_at", "start_time", "end_time", "activity_at"):
        parsed = _coerce_timestamp(session.get(key), local_tz)
        if parsed is not None:
            return parsed
    return None


def _as_int(value: Any) -> int:
    """Convert a metric value to a non-negative integer."""
    if type(value) is int:
        return value if value >= 0 else 0
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def _strip_usage_events(session: dict[str, Any], *, keep_cost_split: bool = False) -> dict[str, Any]:
    """Return a response-safe session without internal per-call records."""
    public_session = dict(session)
    public_session.pop("usage_events", None)
    public_session.pop("_usage_bounds", None)
    if not keep_cost_split:
        public_session.pop("_cost_split_usd", None)
    return public_session


def _add_cost_split(total: list[float], split: _CostSplit | None) -> None:
    if split is not None:
        for index, dollars in enumerate(split):
            total[index] += dollars


def _session_response_sort_key(session: dict[str, Any]) -> str:
    return str(session.get("activity_at") or session.get("created_at") or session.get("start_time") or "")


def _event_metrics(event: dict[str, Any]) -> tuple[int, int, int, int, int, int]:
    """Read normalized token metrics from one usage event."""
    input_tokens = _as_int(event.get("input_tokens"))
    cached_input = _as_int(event.get("cached_input_tokens") or event.get("cached_input"))
    if input_tokens == 0:
        input_tokens = _as_int(event.get("uncached_input_tokens") or event.get("uncached_input")) + cached_input
    cached_input = min(input_tokens, cached_input)
    uncached_input = max(0, input_tokens - cached_input)
    cache_write = _as_int(
        event.get("cache_write_tokens")
        or event.get("cache_creation_tokens")
        or event.get("cache_write_input_tokens")
    )
    output = _as_int(event.get("output_tokens") or event.get("output"))
    reasoning_output = _as_int(event.get("reasoning_output_tokens") or event.get("reasoning_output"))
    component_total = input_tokens + cache_write + output
    # Contract reconciliation may inflate an event's provider total to cover a
    # session residual. Dashboard model/timeline rows must use the same
    # component-derived basis as the merged session aggregate, while preserving
    # a source total for events that provide no component fields at all.
    total_tokens = component_total or _as_int(event.get("total_tokens"))
    return uncached_input, cached_input, cache_write, output, reasoning_output, total_tokens


def _event_call_count(event: Mapping[str, Any]) -> int:
    """Read an event's represented call count, defaulting ordinary events to one."""
    metadata = event.get("metadata")
    if (type(metadata) is dict or isinstance(metadata, Mapping)) and "call_count" in metadata:
        return _as_int(metadata.get("call_count"))
    if "call_count" in event:
        return _as_int(event.get("call_count"))
    return 1


def _single_request_input_tokens(metadata: Any, call_count: int) -> int | None:
    """Use context size only when this event represents one request."""
    if not isinstance(metadata, Mapping) or metadata.get("synthetic") or call_count != 1:
        return None
    size = metadata.get("request_input_tokens")
    return size if type(size) is int and size >= 0 else None


def _event_timestamp(event: dict[str, Any], local_tz) -> datetime | None:
    """Parse the timestamp attached to a per-call usage event."""
    for key in ("timestamp", "created_at", "start_time"):
        timestamp = _coerce_timestamp(event.get(key), local_tz)
        if timestamp is not None:
            return timestamp
    return None


def _event_cost(
    session: Mapping[str, Any],
    event: Mapping[str, Any],
    uncached_input: int,
    cached_input: int,
    output: int,
    cache_write: int = 0,
) -> dict[str, Any]:
    """Use reported/estimated event cost, or price tokens without fallback."""
    memo = event.get("_priced_cost")
    if memo is not None:
        catalog, version, cost_time, cost = memo
        event_time = event.get("timestamp") or session.get("created_at") or session.get("start_time")
        if catalog is PRICING_CATALOG and version == catalog.version and (cost_time is None or cost_time == (event_time,)):
            return cost
    if event.get("reported_cost_usd") is not None:
        actual = float(event.get("reported_cost_usd") or 0.0)
        baseline = float(event.get("cost_uncached_usd") or actual)
        return {
            "cost_cached_usd": actual,
            "cost_uncached_usd": baseline,
            "savings_usd": float(
                event.get("savings_usd")
                if event.get("savings_usd") is not None
                else baseline - actual
            ),
            "reported": True,
        }
    if session.get("reported_cost_usd") is not None:
        total_tokens = _as_int(session.get("total_tokens"))
        if total_tokens > 0:
            weight = _as_int(event.get("total_tokens")) / total_tokens
        else:
            total_calls = max(1, _as_int(session.get("call_count")))
            weight = min(1.0, _event_call_count(event) / total_calls)
        actual = float(session.get("reported_cost_usd") or 0.0) * weight
        baseline = float(session.get("cost_uncached_usd") or actual) * weight
        return {
            "cost_cached_usd": actual,
            "cost_uncached_usd": baseline,
            "savings_usd": float(session.get("savings_usd") or 0.0) * weight,
            "reported": True,
        }
    event_model = str(event.get("model") or session.get("model") or "")
    event_provider = _model_provider(
        event_model,
        str(session.get("provider") or session.get("tool") or "") or None,
    )
    event_ts = event.get("timestamp") or session.get("created_at") or session.get("start_time")
    metadata = event.get("metadata") or {}
    codex = str(session.get("tool") or session.get("provider") or "").lower() == "codex"
    request_size = _single_request_input_tokens(metadata, _event_call_count(event)) if codex else None
    result = calculate_event_cost_strict(
        event_model,
        uncached_input,
        cached_input,
        output,
        provider=event_provider,
        cache_write=cache_write,
        cache_write_5m=_as_int(
            event.get("cache_write_5m_tokens")
            or event.get("ephemeral_5m_input_tokens")
        ),
        cache_write_1h=_as_int(
            event.get("cache_write_1h_tokens")
            or event.get("ephemeral_1h_input_tokens")
        ),
        timestamp=event_ts,
        service_tier=metadata.get("service_tier") if codex else None,
        request_input_tokens=request_size,
        include_cost_breakdown=True,
    )
    cost: dict[str, Any] = {
        "cost_cached_usd": float(result.get("cost_cached_usd") or 0.0),
        "cost_uncached_usd": float(result.get("cost_uncached_usd") or 0.0),
        "savings_usd": float(result.get("savings_usd") or 0.0),
        "reported": False,
    }
    tier = (event.get("metadata") or {}).get("service_tier")
    if codex and tier in ("unknown", "ultrafast", "fast", "priority") and result.get("status") == "unpriced":
        cost["pricing_status"] = result.get("status")
    if "_cost_split_usd" in result:
        cost["_cost_split_usd"] = result["_cost_split_usd"]
    return cost


def _materialize_reported_call_events(session: UsageSession) -> None:
    """Add deterministic zero-token events for authoritative call counts."""
    cost = session.cost
    if cost is None or cost.source != "reported" or cost.reported_usd is None:
        return
    represented_calls = sum(
        _event_call_count(event.to_legacy_dict())
        for event in session.events
    )
    missing_calls = max(0, session.call_count - represented_calls)
    if missing_calls <= 0:
        return
    timestamp = (
        session.created_at
        or session.start_time
        or session.end_time
        or session.activity_at
        or (session.events[-1].timestamp if session.events else None)
    )
    for index in range(missing_calls):
        session.events.append(UsageEvent(
            timestamp=timestamp,
            model=session.model,
            event_id=f"{session.id}:reported-call-{represented_calls + index + 1}",
            metadata={"synthetic": "reported-call", "call_count": 1},
        ))


def _allocate_reported_cost_to_events(session: UsageSession) -> None:
    """Allocate a session-level reported cost across retained events."""
    cost = session.cost
    if cost is None or cost.source != "reported" or cost.reported_usd is None or not session.events:
        return
    total_tokens = sum(event.usage.total_tokens for event in session.events)
    total_calls = sum(
        _event_call_count(event.to_legacy_dict())
        for event in session.events
    )
    if total_tokens <= 0 and total_calls <= 0:
        return
    for event in session.events:
        if event.cost is not None:
            continue
        if total_tokens > 0:
            share = Decimal(event.usage.total_tokens) / Decimal(total_tokens)
        else:
            share = Decimal(_event_call_count(event.to_legacy_dict())) / Decimal(total_calls)
        event.cost = CostEstimate(
            cached_usd=cost.cached_usd * share,
            uncached_usd=cost.uncached_usd * share,
            savings_usd=cost.savings_usd * share,
            reported_usd=cost.reported_usd * share,
            currency=cost.currency,
            source="reported",
        )


def _refresh_estimated_session_cost(session: UsageSession) -> tuple[_CostSplit | None, dict[int, _CostSplit]]:
    """Reprice estimated data against the current catalog.

    Parser snapshots can outlive a pricing refresh. Repricing here keeps the
    dashboard current while preserving provider-reported costs verbatim.
    Return the session and event cost splits for the in-process price memo.
    """
    event_cost_splits: dict[int, _CostSplit] = {}
    reported_session_cost = None
    if session.cost is not None and (
        session.cost.source == "reported" or session.cost.reported_usd is not None
    ):
        reported_session_cost = session.cost
        _materialize_reported_call_events(session)
        _allocate_reported_cost_to_events(session)
        all_events_reported = bool(session.events) and all(
            event.cost is not None and event.cost.reported_usd is not None
            for event in session.events
        )
        if not session.events or all_events_reported:
            return None, event_cost_splits
        # A mixed session still needs its non-reported event costs repriced;
        # the event aggregate below will retain the reported subtotal.
        session.cost = None

    provider = _model_provider(
        str(session.model or ""),
        str(session.provider or session.tool or "") or None,
    )
    usage = session.usage
    event_fallback_time = (
        session.created_at or session.start_time or session.end_time or session.activity_at
    )
    resolved = calculate_cost_strict(
        session.model,
        usage.uncached_input_tokens,
        usage.cached_input_tokens,
        usage.output_tokens,
        provider=provider,
        cache_write=usage.cache_write_tokens,
        cache_write_5m=usage.cache_write_5m_tokens,
        cache_write_1h=usage.cache_write_1h_tokens,
        timestamp=session.created_at or session.start_time or session.activity_at,
        include_cost_breakdown=not session.events,
    )
    if resolved.get("status") == "known":
        session.cost = CostEstimate(
            cached_usd=resolved.get("cost_cached_usd") or 0.0,
            uncached_usd=resolved.get("cost_uncached_usd") or 0.0,
            savings_usd=resolved.get("savings_usd") or 0.0,
            source="estimated",
        )
    else:
        # Keep unknown models explicitly unpriced instead of retaining an old
        # legacy fallback amount (historically Luna).
        session.cost = None

    for event_index, event in enumerate(session.events):
        if event.cost is not None and (
            event.cost.source == "reported" or event.cost.reported_usd is not None
        ):
            continue
        event_model = event.model or session.model
        event_usage = event.usage
        event_provider = _model_provider(
            str(event_model or ""),
            provider,
        )
        event_call_count = _as_int(event.metadata.get("call_count")) if "call_count" in event.metadata else 1
        event_request_size = (
            _single_request_input_tokens(event.metadata, event_call_count)
            if str(session.tool or session.provider or "").lower() == "codex" else None
        )
        event_result = calculate_event_cost_strict(
            event_model,
            event_usage.uncached_input_tokens,
            event_usage.cached_input_tokens,
            event_usage.output_tokens,
            provider=event_provider,
            cache_write=event_usage.cache_write_tokens,
            cache_write_5m=event_usage.cache_write_5m_tokens,
            cache_write_1h=event_usage.cache_write_1h_tokens,
            timestamp=event.timestamp or event_fallback_time,
            service_tier=event.metadata.get("service_tier")
            if str(session.tool or session.provider or "").lower() == "codex" else None,
            request_input_tokens=event_request_size,
            include_cost_breakdown=True,
        )
        if "_cost_split_usd" in event_result:
            event_cost_splits[event_index] = event_result["_cost_split_usd"]
        if event_result.get("status") == "known":
            event.cost = CostEstimate(
                cached_usd=event_result.get("cost_cached_usd") or 0.0,
                uncached_usd=event_result.get("cost_uncached_usd") or 0.0,
                savings_usd=event_result.get("savings_usd") or 0.0,
                source="estimated",
            )
        else:
            event.cost = None

    # Time-dependent pricing (for example, DeepSeek peak/off-peak rates) must
    # be applied to each call at its own timestamp. Reuse those event costs for
    # the session total so all-time totals match the same calls when a range is
    # sliced later. Pricing the whole session at its start time can materially
    # understate usage spread across multiple pricing windows.
    if session.events and not (
        session.cost is not None
        and (session.cost.source == "reported" or session.cost.reported_usd is not None)
    ):
        event_uncached = sum(event.usage.uncached_input_tokens for event in session.events)
        event_cached = sum(event.usage.cached_input_tokens for event in session.events)
        event_output = sum(event.usage.output_tokens for event in session.events)
        event_reasoning = sum(event.usage.reasoning_output_tokens for event in session.events)
        event_total = sum(event.usage.total_tokens for event in session.events)
        event_cache_write = sum(event.usage.cache_write_tokens for event in session.events)
        event_cache_write_5m = sum(event.usage.cache_write_5m_tokens for event in session.events)
        event_cache_write_1h = sum(event.usage.cache_write_1h_tokens for event in session.events)

        # Some providers retain authoritative session totals when only part of
        # a transcript can be converted into timestamped usage events. Keep
        # that residual as an event at the best available session timestamp so
        # all-time and bounded ranges account for it consistently.
        residual_uncached = max(0, usage.uncached_input_tokens - event_uncached)
        residual_cached = max(0, usage.cached_input_tokens - event_cached)
        residual_output = max(0, usage.output_tokens - event_output)
        residual_reasoning = max(0, usage.reasoning_output_tokens - event_reasoning)
        residual_total = max(0, usage.total_tokens - event_total)
        residual_cache_write = max(0, usage.cache_write_tokens - event_cache_write)
        residual_cache_write_5m = max(0, usage.cache_write_5m_tokens - event_cache_write_5m)
        residual_cache_write_1h = max(0, usage.cache_write_1h_tokens - event_cache_write_1h)
        residual_cost_data: dict[str, Any] = {
            "status": "unknown",
            "cost_cached_usd": 0.0,
            "cost_uncached_usd": 0.0,
            "savings_usd": 0.0,
        }
        has_residual = any((
            residual_uncached,
            residual_cached,
            residual_output,
            residual_reasoning,
            residual_total,
            residual_cache_write,
        ))
        represented_call_count = sum(
            _as_int(event.metadata.get("call_count"))
            if "call_count" in event.metadata else 1
            for event in session.events
        )
        residual_call_count = max(0, session.call_count - represented_call_count)
        if has_residual or residual_call_count:
            residual_cost_data = calculate_cost_strict(
                session.model,
                residual_uncached,
                residual_cached,
                residual_output,
                provider=provider,
                cache_write=residual_cache_write,
                cache_write_5m=residual_cache_write_5m,
                cache_write_1h=residual_cache_write_1h,
                timestamp=event_fallback_time,
                include_cost_breakdown=True,
            )
            if "_cost_split_usd" in residual_cost_data:
                event_cost_splits[len(session.events)] = residual_cost_data["_cost_split_usd"]
            residual_cost = (
                CostEstimate(
                    cached_usd=residual_cost_data.get("cost_cached_usd") or 0.0,
                    uncached_usd=residual_cost_data.get("cost_uncached_usd") or 0.0,
                    savings_usd=residual_cost_data.get("savings_usd") or 0.0,
                    source="estimated",
                )
                if residual_cost_data.get("status") == "known" else None
            )
            residual_input = residual_uncached + residual_cached
            session.events.append(UsageEvent(
                timestamp=event_fallback_time,
                usage=TokenUsage(
                    input_tokens=residual_input,
                    cached_input_tokens=residual_cached,
                    output_tokens=residual_output,
                    reasoning_output_tokens=residual_reasoning,
                    total_tokens=residual_total,
                    cache_write_tokens=residual_cache_write,
                    cache_write_5m_tokens=residual_cache_write_5m,
                    cache_write_1h_tokens=residual_cache_write_1h,
                ),
                model=session.model,
                cost=residual_cost,
                event_id=f"{session.id}:session-residual",
                metadata={
                    "synthetic": "session-residual",
                    "call_count": 1 if residual_call_count else 0,
                },
            ))
            # The authoritative call count can exceed both timestamped and
            # untimestamped event records; retain those calls as zero-token
            # placeholders at the same fallback time.
            for index in range(max(0, residual_call_count - 1)):
                session.events.append(UsageEvent(
                    timestamp=event_fallback_time,
                    model=session.model,
                    cost=CostEstimate() if residual_cost_data.get("status") == "known" else None,
                    event_id=f"{session.id}:session-residual-call-{index + 2}",
                    metadata={"synthetic": "session-residual-call", "call_count": 1},
                ))

        event_costs = [event.cost for event in session.events if event.cost is not None]
        if not event_costs and reported_session_cost is not None:
            session.cost = reported_session_cost
            return None, event_cost_splits
        if not event_costs and str(session.tool or session.provider or "").lower() == "codex" and any(
            event.metadata.get("service_tier") in ("unknown", "ultrafast", "fast", "priority") for event in session.events
        ):
            session.cost = None
        if event_costs:
            all_reported = (
                len(event_costs) == len(session.events)
                and all(cost.reported_usd is not None for cost in event_costs)
                and not has_residual
            )
            has_reported = any(cost.reported_usd is not None for cost in event_costs)
            event_cached_cost = sum(float(cost.total_usd) for cost in event_costs)
            event_uncached_cost = sum(float(cost.uncached_usd) for cost in event_costs)
            event_savings = sum(float(cost.savings_usd) for cost in event_costs)
            session.cost = CostEstimate(
                cached_usd=event_cached_cost,
                uncached_usd=event_uncached_cost,
                savings_usd=event_savings,
                reported_usd=(
                    sum(float(cost.reported_usd or 0.0) for cost in event_costs)
                    if all_reported else None
                ),
                currency=event_costs[0].currency if event_costs else "USD",
                source=(
                    "reported" if all_reported
                    else "mixed" if has_reported
                    else "estimated"
                ),
            )

    if not session.events:
        return resolved.get("_cost_split_usd"), event_cost_splits
    session_split = [0.0] * len(_COST_SPLIT_KEYS)
    for split in event_cost_splits.values():
        _add_cost_split(session_split, split)
    return tuple(session_split), event_cost_splits


def _timestamp_before(left: datetime, right: datetime) -> bool:
    """Compare instants when a local clock repeats an hour."""
    if left.tzinfo is right.tzinfo and left.fold != right.fold:
        return left.astimezone(timezone.utc) < right.astimezone(timezone.utc)
    return left < right


def _timestamp_in_bounds(
    timestamp: datetime,
    start: datetime,
    end: datetime,
    include_end: bool,
) -> bool:
    """Check a timestamp against a half-open or closed interval."""
    if _timestamp_before(timestamp, start):
        return False
    return not _timestamp_before(end, timestamp) if include_end else _timestamp_before(timestamp, end)


@dataclass
class _WindowMembership:
    """Nearest timestamps on each side of a window's inclusion boundaries."""

    start: datetime
    end: datetime
    include_end: bool = True
    last_before: datetime | None = None
    first_inside: datetime | None = None
    last_inside: datetime | None = None
    first_after: datetime | None = None

    def includes(self, timestamp: datetime) -> bool:
        if _timestamp_before(timestamp, self.start):
            if self.last_before is None or _timestamp_before(self.last_before, timestamp):
                self.last_before = timestamp
            return False
        if _timestamp_before(self.end, timestamp) or (
            not self.include_end and not _timestamp_before(timestamp, self.end)
        ):
            if self.first_after is None or _timestamp_before(timestamp, self.first_after):
                self.first_after = timestamp
            return False
        if self.first_inside is None or _timestamp_before(timestamp, self.first_inside):
            self.first_inside = timestamp
        if self.last_inside is None or _timestamp_before(self.last_inside, timestamp):
            self.last_inside = timestamp
        return True

    def matches(self, start: datetime, end: datetime) -> bool:
        return (
            (self.last_before is None or _timestamp_before(self.last_before, start))
            and (self.first_inside is None or not _timestamp_before(self.first_inside, start))
            and (self.last_inside is None or _timestamp_in_bounds(self.last_inside, start, end, self.include_end))
            and (
                self.first_after is None
                or _timestamp_before(end, self.first_after)
                or (not self.include_end and not _timestamp_before(self.first_after, end))
            )
        )


def _slice_session(
    session: dict[str, Any],
    start: datetime,
    end: datetime,
    include_end: bool,
    *,
    membership: _WindowMembership | None = None,
    unreported_models: set[tuple[str, str | None, str]] | None = None,
) -> dict[str, Any] | None:
    """Slice a session to usage events inside a time interval."""
    local_tz = start.tzinfo
    raw_events = session.get("usage_events")
    has_events = isinstance(raw_events, _EVENT_SEQUENCES) and bool(raw_events)

    def record_models(models: set[str]) -> None:
        if unreported_models is not None and models:
            tool = str(session.get("tool") or "").strip()
            provider = str(session.get("provider") or tool or "").strip() or None
            unreported_models.update((model, provider, tool) for model in models)

    if has_events and isinstance(raw_events, CompactUsageEvents):
        bounds = session.get("_usage_bounds")
        if bounds is not None and _timestamp_in_bounds(bounds[0], start, end, include_end) and (
            _timestamp_in_bounds(bounds[1], start, end, include_end)
        ):
            full_start, full_end = start, end
            if start.fold or end.fold or bounds[0].fold or bounds[1].fold:
                full_start, full_end = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
            full = raw_events._full_window_totals(
                full_start, full_end, include_end, PRICING_CATALOG, PRICING_CATALOG.version,
                str(session.get("model") or ""), unreported_models is not None,
            )
            if full is not None:
                if membership is not None:
                    membership.includes(full.first)
                    membership.includes(full.last)
                record_models(full.unreported_models)
                sliced = dict(session)
                sliced.update({
                    "call_count": full.calls, "uncached_input": full.uncached, "cached_input": full.cached,
                    "total_input": full.uncached + full.cached + full.cache_write,
                    "cache_write": full.cache_write, "cache_write_5m": full.cache_write_5m,
                    "cache_write_1h": full.cache_write_1h, "output": full.output,
                    "reasoning_output": full.reasoning, "total_tokens": full.total,
                    "cache_hit_rate": cache_hit_rate(full.uncached, full.cached, full.cache_write),
                    "cost_cached_usd": round(full.cost, 6), "cost_uncached_usd": round(full.baseline, 6),
                    "savings_usd": round(full.savings, 6), "_cost_split_usd": full.split,
                    "activity_at": full.last.astimezone(local_tz).isoformat(),
                })
                if session.get("reported_cost_usd") is not None:
                    sliced["reported_cost_usd"] = round(full.cost, 6)
                return sliced

    def includes(timestamp: datetime) -> bool:
        return membership.includes(timestamp) if membership is not None else _timestamp_in_bounds(
            timestamp, start, end, include_end,
        )

    if not has_events:
        session_timestamp = _session_timestamp(session, local_tz)
        if session_timestamp is None or not includes(session_timestamp):
            return None
        sliced = _strip_usage_events(session, keep_cost_split=True)
        sliced["activity_at"] = session_timestamp.isoformat()
        if unreported_models is not None and session.get("reported_cost_usd") is None:
            record_models({str(session.get("model") or "unknown")})
        return sliced

    selected_events: list[tuple[dict[str, Any], datetime]] = []
    selected_positions: list[int] = []
    placed_timestamps: dict[int, str] = {}
    unplaced_events: list[tuple[int, dict[str, Any]]] = []
    timestamped_event_count = 0
    for position, event in enumerate(raw_events):
        if not isinstance(event, dict):
            continue
        event_timestamp = _event_timestamp(event, local_tz)
        if event_timestamp is None:
            unplaced_events.append((position, event))
            continue
        timestamped_event_count += 1
        if includes(event_timestamp):
            selected_events.append((event, event_timestamp))
            selected_positions.append(position)

    # When only part of a session has per-call timestamps, place the remaining
    # records at the session fallback timestamp if it falls in this range.
    # This keeps the full-session residual used by all-time totals visible in
    # the matching bounded range.
    fallback_timestamp = _session_timestamp(session, local_tz)
    if timestamped_event_count and unplaced_events and fallback_timestamp is not None and includes(fallback_timestamp):
        for position, event in unplaced_events:
            placed_event = dict(event)
            placed_event["timestamp"] = fallback_timestamp.isoformat()
            selected_events.append((placed_event, fallback_timestamp))
            selected_positions.append(position)
            placed_timestamps[position] = placed_event["timestamp"]

    # If a source gave us events but no usable event timestamps, retain the
    # session-level fallback rather than silently dropping otherwise valid data.
    if not selected_events:
        if timestamped_event_count:
            return None
        session_timestamp = _session_timestamp(session, local_tz)
        if session_timestamp is None or not includes(session_timestamp):
            return None
        sliced = _strip_usage_events(session, keep_cost_split=True)
        sliced["activity_at"] = session_timestamp.isoformat()
        if unreported_models is not None and session.get("reported_cost_usd") is None:
            record_models({str(session.get("model") or "unknown")})
        return sliced

    uncached_input = 0
    cached_input = 0
    cache_write = 0
    cache_write_5m = 0
    cache_write_1h = 0
    output = 0
    reasoning_output = 0
    total_tokens = 0
    cost_cached = 0.0
    cost_uncached = 0.0
    savings = 0.0
    cost_split = [0.0] * len(_COST_SPLIT_KEYS)
    models: set[str] = set()
    for event, _event_time in selected_events:
        event_uncached, event_cached, event_cache_write, event_output, event_reasoning, event_total = _event_metrics(event)
        uncached_input += event_uncached
        cached_input += event_cached
        cache_write += event_cache_write
        cache_write_5m += _as_int(event.get("cache_write_5m_tokens") or event.get("ephemeral_5m_input_tokens"))
        cache_write_1h += _as_int(event.get("cache_write_1h_tokens") or event.get("ephemeral_1h_input_tokens"))
        output += event_output
        reasoning_output += event_reasoning
        total_tokens += event_total
        event_cost = _event_cost(
            session,
            event,
            event_uncached,
            event_cached,
            event_output,
            event_cache_write,
        )
        if unreported_models is not None and not event_cost.get("reported"):
            models.add(str(event.get("model") or session.get("model") or "unknown"))
        cost_cached += event_cost["cost_cached_usd"]
        cost_uncached += event_cost["cost_uncached_usd"]
        savings += event_cost["savings_usd"]
        _add_cost_split(cost_split, event_cost.get("_cost_split_usd"))
    record_models(models)

    sliced = dict(session)
    if isinstance(raw_events, CompactUsageEvents):
        # A view over the shared columns, not a second copy of every selected call.
        sliced["usage_events"] = raw_events.select(selected_positions, placed_timestamps)
    else:
        sliced["usage_events"] = [event for event, _event_time in selected_events]
    sliced.update({
        "call_count": sum(_event_call_count(event) for event, _event_time in selected_events),
        "uncached_input": uncached_input,
        "cached_input": cached_input,
        "total_input": uncached_input + cached_input + cache_write,
        "cache_write": cache_write,
        "cache_write_5m": cache_write_5m,
        "cache_write_1h": cache_write_1h,
        "output": output,
        "reasoning_output": reasoning_output,
        "total_tokens": total_tokens,
        "cache_hit_rate": cache_hit_rate(uncached_input, cached_input, cache_write),
        "cost_cached_usd": round(cost_cached, 6),
        "cost_uncached_usd": round(cost_uncached, 6),
        "savings_usd": round(savings, 6),
        "_cost_split_usd": tuple(cost_split),
        "activity_at": max(timestamp for _event, timestamp in selected_events).isoformat(),
    })
    if session.get("reported_cost_usd") is not None:
        sliced["reported_cost_usd"] = round(cost_cached, 6)
    return sliced


def _filter_sessions_between(
    sessions: list[dict[str, Any]],
    start: datetime,
    end: datetime,
    include_end: bool = True,
    *,
    membership: _WindowMembership | None = None,
    unreported_models: set[tuple[str, str | None, str]] | None = None,
) -> list[dict[str, Any]]:
    """Return session aggregates sliced to a specific interval."""
    filtered: list[dict[str, Any]] = []
    for session in sessions:
        if not isinstance(session, dict):
            continue
        bounds = session.get("_usage_bounds")
        if bounds is not None and (
            _timestamp_before(bounds[1], start)
            or _timestamp_before(end, bounds[0])
            or (not include_end and not _timestamp_before(bounds[0], end))
        ):
            if membership is not None:
                membership.includes(bounds[1] if _timestamp_before(bounds[1], start) else bounds[0])
            continue
        if unreported_models is None:
            sliced = _slice_session(session, start, end, include_end, membership=membership)
        else:
            sliced = _slice_session(
                session, start, end, include_end, membership=membership, unreported_models=unreported_models,
            )
        if sliced is not None:
            filtered.append(sliced)
    return filtered


def _filter_sessions(
    sessions: list[dict[str, Any]],
    time_range: str,
    now: datetime | None = None,
    start: str | None = None,
    end: str | None = None,
) -> list[dict[str, Any]]:
    """Filter sessions by per-call activity when available."""
    cutoff, current = _time_range_cutoff(time_range, now, start, end)
    if cutoff is None:
        return list(sessions)

    return _filter_sessions_between(sessions, cutoff, current)


def _session_date(session: dict[str, Any], local_tz) -> str:
    """Return a YYYY-MM-DD timeline key for a session, if available."""
    for key in ("activity_at", "created_at", "start_time", "end_time"):
        raw = session.get(key)
        parsed = _coerce_timestamp(raw, local_tz)
        if parsed is not None:
            return parsed.date().isoformat()
        if isinstance(raw, str):
            value = raw.strip()
            if len(value) >= 10 and value[4] == "-" and value[7] == "-":
                return value[:10]
    return "unknown"


def _session_activity_time(session: dict[str, Any], local_tz) -> datetime | None:
    """Best timestamp for bucketing a session when it has no usage events."""
    for key in ("activity_at", "created_at", "start_time", "end_time"):
        parsed = _coerce_timestamp(session.get(key), local_tz)
        if parsed is not None:
            return parsed
    return None


def _blank_day_row(date_key: str = "") -> dict[str, Any]:
    """Zeroed daily timeline row used for quiet days in a selected window."""
    return {
        "date": date_key,
        "uncached_input": 0,
        "cached_input": 0,
        "total_input": 0,
        "cache_write": 0,
        "output": 0,
        "reasoning_output": 0,
        "total_tokens": 0,
        "cache_hit_rate": 0.0,
        "call_count": 0,
        "session_count": 0,
        "cost_cached_usd": 0.0,
        "cost_uncached_usd": 0.0,
        "savings_usd": 0.0,
    }


def _blank_hour_row(hour: int) -> dict[str, Any]:
    """Zeroed local-hour bucket; the hourly chart always receives 24 rows."""
    return {
        "hour": hour,
        "label": f"{hour:02d}:00",
        "uncached_input": 0,
        "cached_input": 0,
        "total_input": 0,
        "cache_write": 0,
        "output": 0,
        "reasoning_output": 0,
        "total_tokens": 0,
        "cache_hit_rate": 0.0,
        "call_count": 0,
        "session_count": 0,
        "cost_cached_usd": 0.0,
        "cost_uncached_usd": 0.0,
        "savings_usd": 0.0,
    }


def _blank_weekday_hour_row(weekday: int, hour: int) -> dict[str, Any]:
    """Zeroed weekday×hour cell (Monday=0) for the activity heatmap."""
    return {
        "weekday": weekday,
        "weekday_label": _WEEKDAY_LABELS[weekday],
        "hour": hour,
        "total_tokens": 0,
        "call_count": 0,
        "cost_cached_usd": 0.0,
        "session_count": 0,
    }


def _round_cost_fields(row: dict[str, Any]) -> dict[str, Any]:
    """Round monetary fields on an aggregate row to the dashboard precision."""
    for key in ("cost_cached_usd", "cost_uncached_usd", "savings_usd"):
        if key in row:
            row[key] = round(float(row.get(key) or 0.0), 6)
    return row


def _finalize_token_bucket(row: dict[str, Any]) -> dict[str, Any]:
    row["cache_hit_rate"] = cache_hit_rate(row["uncached_input"], row["cached_input"], row["cache_write"])
    return _round_cost_fields(row)


def _add_token_metrics(
    row: dict[str, Any],
    uncached_input: int,
    cached_input: int,
    cache_write: int,
    output: int,
    reasoning_output: int,
    total_tokens: int,
    call_count: int,
    cost: Mapping[str, float],
) -> None:
    """Add one usage point into a daily, hourly, or weekday-hour bucket."""
    row["total_tokens"] += total_tokens
    row["call_count"] += call_count
    row["cost_cached_usd"] += float(cost.get("cost_cached_usd") or 0.0)
    if "uncached_input" in row:
        row["uncached_input"] += uncached_input
        row["cached_input"] += cached_input
        row["cache_write"] += cache_write
        row["total_input"] += uncached_input + cached_input + cache_write
        row["output"] += output
        row["reasoning_output"] += reasoning_output
        row["cost_uncached_usd"] += float(cost.get("cost_uncached_usd") or 0.0)
        row["savings_usd"] += float(cost.get("savings_usd") or 0.0)


def _local_calendar_date(value: datetime, local_tz) -> date:
    """Normalize a timestamp to the aggregator's local calendar date."""
    if value.tzinfo is None:
        localized = value.replace(tzinfo=local_tz)
    else:
        localized = value.astimezone(local_tz)
    return localized.date()


def _iter_dates(start_day: date, end_day: date) -> Iterator[date]:
    """Yield inclusive calendar dates from ``start_day`` through ``end_day``."""
    cursor = start_day
    while cursor <= end_day:
        yield cursor
        cursor += timedelta(days=1)


def _timeline_span(
    timeline_map: Mapping[str, Any],
    window_start: datetime | None,
    window_end: datetime | None,
    local_tz,
) -> tuple[date, date] | None:
    """Choose the inclusive local date range that the daily timeline should cover."""
    activity_dates: list[date] = []
    for key in timeline_map:
        try:
            activity_dates.append(date.fromisoformat(str(key)))
        except ValueError:
            continue

    if window_start is not None and window_end is not None:
        start_day = _local_calendar_date(window_start, local_tz)
        end_day = _local_calendar_date(window_end, local_tz)
        if start_day > end_day:
            start_day, end_day = end_day, start_day
        return start_day, end_day

    if not activity_dates:
        return None
    start_day = min(activity_dates)
    end_day = (
        _local_calendar_date(window_end, local_tz) if window_end is not None else max(activity_dates)
    )
    if start_day > end_day:
        end_day = max(activity_dates)
    return start_day, end_day


def _day_has_usage(day: Mapping[str, Any]) -> bool:
    """True when a timeline day contains tokens, calls, or spend."""
    return (
        _as_int(day.get("total_tokens")) > 0
        or _as_int(day.get("call_count")) > 0
        or float(day.get("cost_cached_usd") or 0.0) > 0.0
    )


def _model_provider(model_name: str, fallback: str | None) -> str | None:
    """Infer the pricing provider from an explicit model identifier."""
    normalized = str(model_name or "").strip().casefold()
    if normalized.startswith("deepseek"):
        return "deepseek"
    if normalized.startswith("gemini"):
        return "antigravity"
    if normalized.startswith(("claude", "sonnet", "opus", "haiku")):
        return "claude"
    if normalized.startswith(("gpt-", "o1", "o3", "o4")):
        return "codex"
    return fallback


def _usage_model_key(
    session: Mapping[str, Any], event: Mapping[str, Any], tool: str = "all",
    cache: dict[tuple[str, str, str | None], str] | None = None,
) -> str:
    """Serialize the same provider/model grouping used by model rows."""
    tool_value = str(session.get("tool") or (tool if tool != "all" else "")).strip()
    raw_model = str(event.get("model") or session.get("model") or "unknown")
    provider_hint = str(session.get("provider") or tool_value or "").strip() or None
    cache_key = (tool_value, raw_model, provider_hint)
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    provider = _model_provider(raw_model, provider_hint)
    resolved = PRICING_CATALOG.resolve(raw_model, provider)
    canonical_model = resolved.canonical_model or _canonical_model_name(raw_model)
    result = f"{provider or tool_value or 'unknown'}|{canonical_model}"
    if cache is not None:
        cache[cache_key] = result
    return result


def _blank_tool_day() -> dict[str, Any]:
    return {"total_tokens": 0, "call_count": 0, "cost_cached_usd": 0.0}


def _blank_model_day() -> dict[str, Any]:
    return {**_blank_tool_day(), "cached_input": 0}


def _add_series_day(
    series: dict[str, dict[str, dict[str, Any]]],
    key: str,
    date_key: str,
    total_tokens: int,
    call_count: int,
    cost: Mapping[str, float],
    *,
    cached_input: int | None = None,
) -> None:
    """Attribute an accepted daily point before rounding the aggregate cost."""
    days = series.setdefault(key, {})
    row = days.get(date_key)
    if row is None:
        row = days[date_key] = _blank_tool_day() if cached_input is None else _blank_model_day()
    row["total_tokens"] += total_tokens
    row["call_count"] += call_count
    row["cost_cached_usd"] += float(cost.get("cost_cached_usd") or 0.0)
    if cached_input is not None:
        row["cached_input"] += cached_input


def _aligned_series_days(
    daily: list[dict[str, Any]],
    series: dict[str, dict[str, dict[str, Any]]],
    keys: Iterable[str],
    blank_day: Callable[[], dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    # Keep series costs at full precision so the daily total rounds only once.
    return {
        key: [series.get(key, {}).get(row["date"]) or blank_day() for row in daily]
        for key in keys
    }


def _heatmap_series_from_timeline(
    daily: list[dict[str, Any]],
    timeline_dates: dict[str, int],
    series: dict[str, list[dict[str, Any]]],
    blank_day: Callable[[], dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    return {
        key: [cells[timeline_dates[row["date"]]] if row["date"] in timeline_dates else blank_day() for row in daily]
        for key, cells in series.items()
    }


def _add_model_metadata(
    model_index: dict[str, dict[str, str]], model_key: str, tool: str,
) -> None:
    """Retain display metadata for keys outside the selected model window."""
    model = model_index.setdefault(model_key, {
        "tool": tool, "model": model_key.split("|", 1)[1],
    })
    if model["tool"] != tool:
        model["tool"] = "all"


def _session_model_contributions(
    session: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Split one session into model-specific usage and cost contributions."""
    raw_events = session.get("usage_events")
    events = [event for event in raw_events if isinstance(event, dict)] if isinstance(raw_events, _EVENT_SEQUENCES) else []
    contributions: list[dict[str, Any]] = []

    if not events:
        uncached = _as_int(session.get("uncached_input"))
        cached = _as_int(session.get("cached_input"))
        cache_write = _as_int(session.get("cache_write"))
        output = _as_int(session.get("output"))
        reasoning = _as_int(session.get("reasoning_output"))
        return [{
            "model": str(session.get("model") or "unknown"),
            "uncached_input": uncached,
            "cached_input": cached,
            "cache_write": cache_write,
            "output": output,
            "reasoning_output": reasoning,
            "total_tokens": _as_int(session.get("total_tokens")),
            "call_count": _as_int(session.get("call_count")),
            "cost": {
                "cost_cached_usd": float(session.get("cost_cached_usd") or 0.0),
                "cost_uncached_usd": float(session.get("cost_uncached_usd") or 0.0),
                "savings_usd": float(session.get("savings_usd") or 0.0),
                "reported": session.get("reported_cost_usd") is not None,
            },
        }]

    for event in events:
        uncached, cached, cache_write, output, reasoning, total = _event_metrics(event)
        contributions.append({
            "model": str(event.get("model") or session.get("model") or "unknown"),
            "uncached_input": uncached,
            "cached_input": cached,
            "cache_write": cache_write,
            "output": output,
            "reasoning_output": reasoning,
            "total_tokens": total,
            "call_count": _event_call_count(event),
            "cost": _event_cost(session, event, uncached, cached, output, cache_write),
            "_tier": (event.get("metadata") or {}).get("service_tier"),
            "_request_input_tokens": _single_request_input_tokens(event.get("metadata"), _event_call_count(event)),
            "_timestamp": event.get("timestamp") or session.get("created_at") or session.get("start_time"),
            "timing": _event_timing(session, event),
            "ttft": _event_ttft(session, event),
        })

    event_calls = sum(contribution["call_count"] for contribution in contributions)
    residual_uncached = max(0, _as_int(session.get("uncached_input")) - sum(c["uncached_input"] for c in contributions))
    residual_cached = max(0, _as_int(session.get("cached_input")) - sum(c["cached_input"] for c in contributions))
    residual_cache_write = max(0, _as_int(session.get("cache_write")) - sum(c["cache_write"] for c in contributions))
    residual_output = max(0, _as_int(session.get("output")) - sum(c["output"] for c in contributions))
    residual_reasoning = max(0, _as_int(session.get("reasoning_output")) - sum(c["reasoning_output"] for c in contributions))
    residual_total = max(0, _as_int(session.get("total_tokens")) - sum(c["total_tokens"] for c in contributions))
    residual_calls = max(0, _as_int(session.get("call_count")) - event_calls)
    if any((residual_uncached, residual_cached, residual_cache_write, residual_output,
            residual_reasoning, residual_total, residual_calls)):
        event_cost = {
            key: sum(float(contribution["cost"].get(key) or 0.0) for contribution in contributions)
            for key in ("cost_cached_usd", "cost_uncached_usd", "savings_usd")
        }
        contributions.append({
            "model": str(session.get("model") or "unknown"),
            "uncached_input": residual_uncached,
            "cached_input": residual_cached,
            "cache_write": residual_cache_write,
            "output": residual_output,
            "reasoning_output": residual_reasoning,
            "total_tokens": residual_total,
            "call_count": residual_calls,
            "cost": {
                "cost_cached_usd": float(session.get("cost_cached_usd") or 0.0) - event_cost["cost_cached_usd"],
                "cost_uncached_usd": float(session.get("cost_uncached_usd") or 0.0) - event_cost["cost_uncached_usd"],
                "savings_usd": float(session.get("savings_usd") or 0.0) - event_cost["savings_usd"],
                "reported": session.get("reported_cost_usd") is not None,
            },
        })
    return contributions


def _event_timing(
    session: Mapping[str, Any], event: Mapping[str, Any]
) -> tuple[int, float] | None:
    """Read a trustworthy completed call, excluding unsupported sources."""
    metadata = event.get("metadata")
    if not (type(metadata) is dict or isinstance(metadata, Mapping)) or not metadata.get("tps_trustworthy") or metadata.get("synthetic"):
        return None
    if normalize_source_key(str(session.get("tool") or "")) not in ("codex", "claude-code", "antigravity"):
        return None
    if _event_call_count(event) != 1:
        return None
    duration = metadata.get("tps_duration_seconds")
    if isinstance(duration, bool) or not isinstance(duration, (int, float)):
        return None
    output = _as_int(metadata.get("tps_output_tokens"))
    if not math.isfinite(duration) or not 1.0 <= duration <= 300.0 or output < 32:
        return None
    return output, float(duration)


def _event_ttft(
    session: Mapping[str, Any], event: Mapping[str, Any]
) -> tuple[float, str] | None:
    """Read the time to first token for one measured call."""
    metadata = event.get("metadata")
    if not (type(metadata) is dict or isinstance(metadata, Mapping)) or metadata.get("synthetic") or _event_call_count(event) != 1:
        return None
    seconds = metadata.get("ttft_seconds")
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
        return None
    if normalize_source_key(str(session.get("tool") or "")) not in ("codex", "claude-code", "antigravity"):
        return None
    kind = metadata.get("ttft_kind")
    if not 0 < seconds <= 300 or not isinstance(kind, str) or kind not in ("recorded", "derived", "turn"):
        return None
    return float(seconds), kind


def _tps_percentile(values: list[float], fraction: float) -> float:
    """Interpolate a percentile from sorted per-call samples."""
    position = (len(values) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(values) - 1)
    return values[lower] + (values[upper] - values[lower]) * (position - lower)


@dataclass
class _UsageTimeBounds:
    """Track the timestamps closest to changing plausibility."""

    first_accepted: datetime | None = None
    last_accepted: datetime | None = None
    last_expired: datetime | None = None
    first_future: datetime | None = None

    def record(self, when: datetime, current: datetime, accepted: bool) -> None:
        if accepted:
            if self.first_accepted is None or when < self.first_accepted:
                self.first_accepted = when
            if self.last_accepted is None or when > self.last_accepted:
                self.last_accepted = when
        elif when.year >= _MIN_PLAUSIBLE_USAGE_YEAR:
            if when > current:
                if self.first_future is None or when < self.first_future:
                    self.first_future = when
            elif self.last_expired is None or when > self.last_expired:
                self.last_expired = when

    def is_current(self, current: datetime) -> bool:
        return (
            (self.first_accepted is None or _is_plausible_usage_time(self.first_accepted, current))
            and (self.last_accepted is None or _is_plausible_usage_time(self.last_accepted, current))
            and (self.last_expired is None or (current - self.last_expired).days > _MAX_USAGE_AGE_DAYS)
            and (self.first_future is None or self.first_future > current + timedelta(days=1))
        )


class _UsageHistory(NamedTuple):
    data: dict[str, Any]
    days: dict[str, dict[str, Any]]
    model_days: dict[str, dict[str, dict[str, Any]]]
    tool_days: dict[str, dict[str, dict[str, Any]]]


class _RollingUsage(NamedTuple):
    membership: _WindowMembership
    plausibility: _UsageTimeBounds
    history: _UsageHistory


_MONTH_HISTORY_KEY = ("all", "month", None)
_MONTH_HISTORY_DATA = frozenset({
    "tool", "timezone", "summary", "_cost_split_usd", "models",
    "hourly_timeline", "weekday_hour", "unpriced_models",
})


class _HeatmapUsage(NamedTuple):
    daily: list[dict[str, Any]]
    model_days: dict[str, dict[str, dict[str, Any]]]
    model_index: dict[str, dict[str, str]]
    tool_days: dict[str, dict[str, dict[str, Any]]]


@dataclass
class _PricedSessions:
    sessions: list[dict[str, Any]]
    coverage_start: datetime | None = None
    restart_month: _RollingUsage | None = None
    all_time: tuple[str, _UsageHistory, _UsageTimeBounds] | None = None
    fixed_ranges: OrderedDict[tuple[str, datetime, datetime], tuple[dict[str, Any], dict[str, Any]]] = field(
        default_factory=OrderedDict,
    )
    rolling_ranges: OrderedDict[tuple[str, str, str | None], _RollingUsage] = field(default_factory=OrderedDict)
    comparison_ranges: OrderedDict[
        tuple[str, str, str | None], tuple[_WindowMembership, dict[str, Any]]
    ] = field(default_factory=OrderedDict)
    comparison_models: OrderedDict[
        tuple[str, str, str | None], tuple[_WindowMembership, list[dict[str, Any]]]
    ] = field(default_factory=OrderedDict)
    month_bill: tuple[_WindowMembership, dict[str, Any]] | None = None
    session_window: tuple[
        tuple[str, str, str | None, str | None, str], _WindowMembership, list[dict[str, Any]]
    ] | None = None
    heatmap: tuple[str, date, _HeatmapUsage] | None = None
    history_lock: RLock = field(default_factory=RLock)


def _build_usage_data(
    sessions: list[dict[str, Any]],
    tool: str,
    *,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
) -> dict[str, Any]:
    """Build dashboard aggregates and align them to the selected date window."""
    local_tz = (
        window_end.tzinfo
        if window_end is not None and window_end.tzinfo is not None
        else window_start.tzinfo
        if window_start is not None and window_start.tzinfo is not None
        else local_timezone()
    )
    reference_now = window_end if window_end is not None else datetime.now(local_tz)
    if reference_now.tzinfo is None:
        reference_now = reference_now.replace(tzinfo=local_tz)
    history = _aggregate_usage_history(sessions, tool, reference_now)
    return _render_usage_history(history, window_start, window_end, local_tz)


def _blank_model_row(model_key: tuple[str, str], tool: str, provider: str) -> dict[str, Any]:
    _, model = model_key
    return {
        "key": "|".join(model_key),
        "model": model,
        "canonical_model": model,
        "tool": tool,
        "provider": provider,
        "call_count": 0,
        "session_ids": set(),
        "uncached_input": 0,
        "cached_input": 0,
        "cache_write": 0,
        "total_input": 0,
        "output": 0,
        "reasoning_output": 0,
        "total_tokens": 0,
        "cache_hit_rate": 0.0,
        "est_cost_cached_usd": 0.0,
        "est_cost_uncached_usd": 0.0,
        "est_savings_usd": 0.0,
        "tps": None,
        "tps_median": None,
        "tps_p10": None,
        "tps_p90": None,
        "tps_calls": 0,
        "tps_output_tokens": 0,
        "tps_duration_seconds": 0.0,
        "tps_status": "unavailable",
        "ttft_median_seconds": None,
        "ttft_p10_seconds": None,
        "ttft_p90_seconds": None,
        "ttft_samples": 0,
        "ttft_status": "unavailable",
        "ttft_kinds": set(),
    }


def _aggregate_models(sessions: list[dict[str, Any]], tool: str, *, include_tier_details: bool = False) -> list[dict[str, Any]]:
    """Build canonical model rows using the model contributions from each session."""
    models_map: dict[tuple[str, str], dict[str, Any]] = {}
    model_tools: dict[tuple[str, str], dict[str, dict[str, Any]]] = defaultdict(dict)
    model_statuses: dict[tuple[str, str], set[str]] = defaultdict(set)
    model_token_sources: dict[tuple[str, str], set[str]] = defaultdict(set)
    model_cost_sources: dict[tuple[str, str], set[str]] = defaultdict(set)
    model_tps_samples: dict[tuple[str, str], list[float]] = defaultdict(list)
    model_ttft_samples: dict[tuple[str, str], list[float]] = defaultdict(list)
    resolutions = {}
    for session_index, session in enumerate(sessions):
        session_key = f"{session.get('tool', '')}:{session.get('id', session_index)}"
        session_token_source = str(
            session.get("token_source")
            or ("estimated" if session.get("estimated") else "reported")
        )
        tool_value = str(session.get("tool") or (tool if tool != "all" else "")).strip()
        provider_hint = str(session.get("provider") or tool_value or "").strip() or None
        for contribution in _session_model_contributions(session):
            raw_model = str(contribution["model"] or "unknown")
            resolution_key = (raw_model, provider_hint, tool_value)
            cached_resolution = resolutions.get(resolution_key)
            if cached_resolution is None:
                contribution_provider = _model_provider(raw_model, provider_hint)
                resolved = PRICING_CATALOG.resolve(raw_model, contribution_provider)
                canonical_model = resolved.canonical_model or _canonical_model_name(raw_model)
                model_key = (contribution_provider or tool_value or "unknown", canonical_model)
                cached_resolution = resolutions[resolution_key] = (contribution_provider, resolved, model_key)
            contribution_provider, resolved, model_key = cached_resolution
            uncached_input = int(contribution["uncached_input"])
            cached_input = int(contribution["cached_input"])
            cache_write = int(contribution["cache_write"])
            total_input = uncached_input + cached_input + cache_write
            cost = contribution["cost"]
            if cost.get("reported"):
                contribution_cost_source = "reported"
            elif cost.get("pricing_status", resolved.status) == "known":
                contribution_cost_source = "estimated"
            else:
                contribution_cost_source = "unavailable"
            model = models_map.get(model_key)
            if model is None:
                model = models_map[model_key] = _blank_model_row(
                    model_key, tool_value, contribution_provider or tool_value,
                )
                if include_tier_details and tool_value == "codex":
                    model["_codex_rate_details"] = {"weighted": [0.0] * 4, "neutral": [0.0] * 4, "weight": 0, "uncached": 0.0, "valid": True}
            if model["tool"] != tool_value:
                model["tool"] = "all"
            calls = int(contribution["call_count"])
            tokens = int(contribution["total_tokens"])
            cached_cost = float(cost["cost_cached_usd"])
            if include_tier_details and "_codex_rate_details" in model:
                details = model["_codex_rate_details"]
                buckets = (uncached_input, cached_input, cache_write, int(contribution["output"]))
                weight = sum(buckets)
                tier = contribution.get("_tier")
                timestamp = contribution.get("_timestamp")
                multiplier = codex_tier_multiplier(model_key[1], tier, timestamp)
                resolved_at_time = PRICING_CATALOG.resolve(raw_model, contribution_provider, timestamp=timestamp)
                rates = resolved_at_time.rates
                request_size = contribution.get("_request_input_tokens")
                if (rates is not None and tool_value == "codex"
                        and type(request_size) is int and request_size >= 0):
                    rates = codex_context_rates(model_key[1], rates, request_size)
                split = cost.get("_cost_split_usd")
                if (tool_value != "codex" or cost.get("reported") or multiplier is None or rates is None
                        or not isinstance(split, (tuple, list)) or len(split) != 4):
                    details["valid"] = False
                else:
                    # Split order is cache read, cache write, input, output.
                    for i, value in enumerate((split[2], split[0], split[1], split[3])):
                        details["weighted"][i] += float(value)
                    details["uncached"] += float(cost.get("cost_uncached_usd") or 0.0)
                    write_rate = rates.cache_write if rates.cache_write is not None else (
                        rates.cache_creation if rates.cache_creation is not None else rates.uncached_input
                    )
                    for i, rate in enumerate((rates.uncached_input, rates.cached_input, write_rate, rates.output)):
                        details["neutral"][i] += rate * multiplier * weight / 1_000_000.0
                    details["weight"] += weight
            share = model_tools[model_key].setdefault(tool_value, {
                "tool": tool_value, "total_tokens": 0, "cost_cached_usd": 0.0, "call_count": 0,
            })
            share["total_tokens"] += tokens
            share["cost_cached_usd"] += cached_cost
            share["call_count"] += calls
            model["call_count"] += calls
            model["session_ids"].add(session_key)
            model["uncached_input"] += uncached_input
            model["cached_input"] += cached_input
            model["cache_write"] += cache_write
            model["total_input"] += total_input
            model["output"] += int(contribution["output"])
            model["reasoning_output"] += int(contribution["reasoning_output"])
            model["total_tokens"] += tokens
            model["est_cost_cached_usd"] += cached_cost
            model["est_cost_uncached_usd"] += float(cost["cost_uncached_usd"])
            model["est_savings_usd"] += float(cost["savings_usd"])
            model_cost_sources[model_key].add(contribution_cost_source)
            model_statuses[model_key].add(cost.get("pricing_status", resolved.status))
            model_token_sources[model_key].add(session_token_source)
            timing = contribution.get("timing")
            if timing is not None:
                timed_output, duration = timing
                model["tps_calls"] += 1
                model["tps_output_tokens"] += timed_output
                model["tps_duration_seconds"] += duration
                model_tps_samples[model_key].append(timed_output / duration)
            ttft = contribution.get("ttft")
            if ttft is not None:
                seconds, kind = ttft
                model_ttft_samples[model_key].append(seconds)
                model["ttft_kinds"].add(kind)

    models_list: list[dict[str, Any]] = []
    for model_key, model in models_map.items():
        rates = sorted(model_tps_samples[model_key])
        if rates:
            model["tps"] = round(model["tps_output_tokens"] / model["tps_duration_seconds"], 1)
            model["tps_median"] = round(median(rates), 1)
            model["tps_p10"] = round(_tps_percentile(rates, 0.1), 1)
            model["tps_p90"] = round(_tps_percentile(rates, 0.9), 1)
            model["tps_status"] = "approximate"
        model["tps_duration_seconds"] = round(model["tps_duration_seconds"], 6)
        ttft_values = sorted(model_ttft_samples.get(model_key, ()))
        kinds = sorted(model["ttft_kinds"])
        model["ttft_kinds"] = kinds
        if ttft_values:
            model["ttft_median_seconds"] = round(median(ttft_values), 3)
            model["ttft_p10_seconds"] = round(_tps_percentile(ttft_values, 0.1), 3)
            model["ttft_p90_seconds"] = round(_tps_percentile(ttft_values, 0.9), 3)
            model["ttft_samples"] = len(ttft_values)
            model["ttft_status"] = "recorded" if kinds == ["recorded"] else "approximate"
        model["session_count"] = len(model.pop("session_ids"))
        model["cache_hit_rate"] = cache_hit_rate(
            int(model["uncached_input"]),
            int(model["cached_input"]),
            int(model["cache_write"]),
        )
        model["est_cost_cached_usd"] = round(float(model["est_cost_cached_usd"]), 6)
        model["est_cost_uncached_usd"] = round(float(model["est_cost_uncached_usd"]), 6)
        model["est_savings_usd"] = round(float(model["est_savings_usd"]), 6)
        statuses = model_statuses[model_key]
        cost_sources = model_cost_sources[model_key]
        has_reported = "reported" in cost_sources
        has_estimated = "estimated" in cost_sources
        has_unavailable = "unavailable" in cost_sources
        priced = not has_unavailable
        unpriced = has_unavailable
        if unpriced and not (has_reported or has_estimated):
            model["est_cost_cached_usd"] = 0.0
            model["est_cost_uncached_usd"] = 0.0
            model["est_savings_usd"] = 0.0
        tools = sorted(model_tools[model_key].values(), key=lambda share: -share["total_tokens"])
        # Round cumulative cost so tool shares reconcile to the six-decimal model total.
        cumulative_cost = 0.0
        rounded_cost = 0.0
        for index, share in enumerate(tools):
            cumulative_cost += share["cost_cached_usd"]
            if unpriced and not (has_reported or has_estimated):
                next_cost = 0.0
            elif index == len(tools) - 1:
                next_cost = model["est_cost_cached_usd"]
            else:
                next_cost = round(cumulative_cost, 6)
            share["cost_cached_usd"] = round(next_cost - rounded_cost, 6)
            rounded_cost = next_cost
        model["tools"] = tools
        if (has_reported and has_estimated) or (has_unavailable and (has_reported or has_estimated)):
            pricing_status = "mixed"
        elif has_reported:
            pricing_status = "reported"
        elif has_estimated:
            pricing_status = "known"
        elif "ambiguous" in statuses:
            pricing_status = "ambiguous"
        elif "unpriced" in statuses:
            pricing_status = "unpriced"
        elif "unknown" in statuses:
            pricing_status = "unknown"
        else:
            pricing_status = "unavailable"
        model["pricing_status"] = pricing_status
        model["cost_source"] = (
            "mixed" if (has_reported and has_estimated) or (has_unavailable and (has_reported or has_estimated))
            else "reported" if has_reported
            else "estimated" if has_estimated
            else "unavailable"
        )
        model["cost_available"] = not has_unavailable
        model["priced"] = priced
        model["unpriced"] = unpriced
        token_sources = model_token_sources[model_key]
        model["token_source"] = (
            "estimated" if token_sources == {"estimated"}
            else "reported" if token_sources == {"reported"}
            else "mixed"
        )
        model["estimated"] = model["token_source"] == "estimated"
        models_list.append(model)
    models_list.sort(key=lambda model: int(model.get("total_tokens") or 0), reverse=True)
    return models_list


def _summarize_sessions(
    sessions_combined: list[dict[str, Any]], unpriced_models: list[str],
) -> tuple[dict[str, Any], list[float]]:
    uncached_input = sum(int(s.get("uncached_input") or 0) for s in sessions_combined)
    cached_input = sum(int(s.get("cached_input") or 0) for s in sessions_combined)
    cache_write = sum(int(s.get("cache_write") or 0) for s in sessions_combined)
    output = sum(int(s.get("output") or 0) for s in sessions_combined)
    reasoning_output = sum(int(s.get("reasoning_output") or 0) for s in sessions_combined)
    comparison_metrics = _sum_comparison_metrics(sessions_combined)
    cost_cached = comparison_metrics["cost_cached_usd"]
    cost_uncached = round(sum(float(s.get("cost_uncached_usd") or 0.0) for s in sessions_combined), 6)
    savings = round(sum(float(s.get("savings_usd") or 0.0) for s in sessions_combined), 6)
    cost_split = [0.0] * len(_COST_SPLIT_KEYS)
    for session in sessions_combined:
        _add_cost_split(cost_split, session.get("_cost_split_usd"))
    summary = {
        "total_tokens": comparison_metrics["total_tokens"],
        "uncached_input": uncached_input,
        "cached_input": cached_input,
        "total_input": uncached_input + cached_input + cache_write,
        "cache_write": cache_write,
        "output": output,
        "reasoning_output": reasoning_output,
        "cost_cached_usd": cost_cached,
        "cost_uncached_usd": cost_uncached,
        "savings_usd": savings,
        "total_cost_usd": cost_cached,
        "cache_hit_rate": cache_hit_rate(uncached_input, cached_input, cache_write),
        "session_count": comparison_metrics["session_count"],
        "call_count": comparison_metrics["call_count"],
        "unpriced_model_count": len(unpriced_models),
        "cost_complete": not unpriced_models,
        "unpriced_models": sorted(unpriced_models),
        "estimate_coverage": build_estimate_coverage(sessions_combined),
    }
    return summary, cost_split


def _aggregate_usage_history(
    sessions: list[dict[str, Any]],
    tool: str,
    reference_now: datetime,
    time_bounds: _UsageTimeBounds | None = None,
) -> _UsageHistory:
    """Accumulate session, model, and sparse calendar data from usage events."""
    local_tz = reference_now.tzinfo
    sessions_combined = [s for s in sessions if isinstance(s, dict)]
    sessions_combined.sort(key=_session_response_sort_key, reverse=True)
    models_list = _aggregate_models(sessions_combined, tool)
    model_key_cache = {}

    timeline_map: dict[str, dict[str, Any]] = defaultdict(_blank_day_row)
    model_days: dict[str, dict[str, dict[str, Any]]] = {}
    tool_days: dict[str, dict[str, dict[str, Any]]] = {}
    timeline_session_ids: dict[str, set[str]] = defaultdict(set)
    hourly_map = {hour: _blank_hour_row(hour) for hour in range(24)}
    hourly_session_ids: dict[int, set[str]] = defaultdict(set)
    weekday_hour_map = {
        (weekday, hour): _blank_weekday_hour_row(weekday, hour)
        for weekday in range(7)
        for hour in range(24)
    }
    weekday_session_ids: dict[tuple[int, int], set[str]] = defaultdict(set)

    def is_plausible(when: datetime) -> bool:
        accepted = _is_plausible_usage_time(when, reference_now)
        if time_bounds is not None:
            time_bounds.record(when, reference_now, accepted)
        return accepted

    def record_point(
        when: datetime,
        session_key: str,
        uncached_input: int,
        cached_input: int,
        cache_write: int,
        output: int,
        reasoning_output: int,
        total_tokens: int,
        call_count: int,
        cost: Mapping[str, float],
        model_key: str,
        session_tool: str,
    ) -> None:
        if not is_plausible(when):
            return
        date_key = when.date().isoformat()
        day = timeline_map[date_key]
        day["date"] = date_key
        _add_token_metrics(
            day,
            uncached_input,
            cached_input,
            cache_write,
            output,
            reasoning_output,
            total_tokens,
            call_count,
            cost,
        )
        timeline_session_ids[date_key].add(session_key)
        _add_series_day(model_days, model_key, date_key, total_tokens, call_count, cost, cached_input=cached_input)
        _add_series_day(tool_days, session_tool, date_key, total_tokens, call_count, cost)

        hour = when.hour
        weekday = when.weekday()
        _add_token_metrics(
            hourly_map[hour],
            uncached_input,
            cached_input,
            cache_write,
            output,
            reasoning_output,
            total_tokens,
            call_count,
            cost,
        )
        hourly_session_ids[hour].add(session_key)
        weekday_key = (weekday, hour)
        _add_token_metrics(
            weekday_hour_map[weekday_key],
            uncached_input,
            cached_input,
            cache_write,
            output,
            reasoning_output,
            total_tokens,
            call_count,
            cost,
        )
        weekday_session_ids[weekday_key].add(session_key)

    for session_index, session in enumerate(sessions_combined):
        session_key = f"{session.get('tool', '')}:{session.get('id', f'session-{session_index}')}"
        session_tool = str(session.get("tool") or (tool if tool != "all" else "")).strip()
        event_rows: list[tuple[dict[str, Any], datetime]] = []
        fallback_event_time = _session_timestamp(session, local_tz)
        raw_events = session.get("usage_events")
        if isinstance(raw_events, _EVENT_SEQUENCES):
            for event in raw_events:
                if not isinstance(event, dict):
                    continue
                event_time = _event_timestamp(event, local_tz)
                if event_time is None and fallback_event_time is not None:
                    event = dict(event)
                    event["timestamp"] = fallback_event_time.isoformat()
                    event_time = fallback_event_time
                if event_time is not None:
                    event_rows.append((event, event_time))

        if event_rows:
            for event, event_time in event_rows:
                event_uncached, event_cached, event_cache_write, event_output, event_reasoning, event_total = _event_metrics(event)
                event_cost = _event_cost(
                    session,
                    event,
                    event_uncached,
                    event_cached,
                    event_output,
                    event_cache_write,
                )
                record_point(
                    event_time,
                    session_key,
                    event_uncached,
                    event_cached,
                    event_cache_write,
                    event_output,
                    event_reasoning,
                    event_total,
                    _event_call_count(event),
                    event_cost,
                    _usage_model_key(session, event, tool, model_key_cache),
                    session_tool,
                )
            continue

        activity_time = _session_activity_time(session, local_tz)
        session_cost = {
            "cost_cached_usd": float(session.get("cost_cached_usd") or 0.0),
            "cost_uncached_usd": float(session.get("cost_uncached_usd") or 0.0),
            "savings_usd": float(session.get("savings_usd") or 0.0),
        }
        if activity_time is not None:
            record_point(
                activity_time,
                session_key,
                _as_int(session.get("uncached_input")),
                _as_int(session.get("cached_input")),
                _as_int(session.get("cache_write")),
                _as_int(session.get("output")),
                _as_int(session.get("reasoning_output")),
                _as_int(session.get("total_tokens")),
                _as_int(session.get("call_count")),
                session_cost,
                _usage_model_key(session, {}, tool, model_key_cache),
                session_tool,
            )
            continue

        date_key = _session_date(session, local_tz)
        if date_key == "unknown":
            continue
        try:
            parsed_day = date.fromisoformat(date_key)
            dated = datetime(parsed_day.year, parsed_day.month, parsed_day.day, tzinfo=local_tz)
        except ValueError:
            continue
        if not is_plausible(dated):
            continue
        day = timeline_map[date_key]
        day["date"] = date_key
        _add_token_metrics(
            day,
            _as_int(session.get("uncached_input")),
            _as_int(session.get("cached_input")),
            _as_int(session.get("cache_write")),
            _as_int(session.get("output")),
            _as_int(session.get("reasoning_output")),
            _as_int(session.get("total_tokens")),
            _as_int(session.get("call_count")),
            session_cost,
        )
        timeline_session_ids[date_key].add(session_key)
        tokens = _as_int(session.get("total_tokens"))
        calls = _as_int(session.get("call_count"))
        _add_series_day(
            model_days, _usage_model_key(session, {}, tool, model_key_cache), date_key, tokens, calls, session_cost,
            cached_input=_as_int(session.get("cached_input")),
        )
        _add_series_day(tool_days, session_tool, date_key, tokens, calls, session_cost)

    for date_key, day in timeline_map.items():
        day["date"] = date_key
        day["session_count"] = len(timeline_session_ids.get(date_key, set()))
        _finalize_token_bucket(day)

    hourly_timeline = []
    for hour in range(24):
        row = hourly_map[hour]
        row["session_count"] = len(hourly_session_ids.get(hour, set()))
        hourly_timeline.append(_finalize_token_bucket(row))

    weekday_hour = []
    for weekday in range(7):
        for hour in range(24):
            row = weekday_hour_map[(weekday, hour)]
            row["session_count"] = len(weekday_session_ids.get((weekday, hour), set()))
            weekday_hour.append(_round_cost_fields(row))

    summary, cost_split = _summarize_sessions(
        sessions_combined, [str(m.get("model") or "unknown") for m in models_list if m.get("unpriced")],
    )

    unpriced_models = [
        {
            "model": str(m.get("model") or "unknown"),
            "provider": str(m.get("provider") or m.get("tool") or ""),
            "pricing_status": str(m.get("pricing_status") or "unknown"),
        }
        for m in models_list
        if m.get("unpriced")
    ]

    model_keys = [model["key"] for model in models_list]
    unattributed = model_days.keys() - set(model_keys)
    if unattributed:
        _LOGGER.warning("Timeline usage has no corresponding model row: %s", sorted(unattributed))

    data = {
        "tool": tool,
        "timezone": timezone_name(local_tz),
        "summary": summary,
        "_cost_split_usd": tuple(cost_split),
        "models": models_list,
        "timeline": [],
        "timeline_by_model": {},
        "timeline_by_tool": {},
        "hourly_timeline": hourly_timeline,
        "weekday_hour": weekday_hour,
        "sessions": [_strip_usage_events(session) for session in sessions_combined],
        "unpriced_models": unpriced_models,
    }
    return _UsageHistory(data, timeline_map, model_days, tool_days)


def _render_usage_history(
    history: _UsageHistory,
    window_start: datetime | None,
    window_end: datetime | None,
    local_tz,
) -> dict[str, Any]:
    """Fill calendar gaps and align usage series through the current window end."""
    result = history.data.copy()
    timeline = []
    span = _timeline_span(history.days, window_start, window_end, local_tz)
    if span is not None:
        for day in _iter_dates(*span):
            date_key = day.isoformat()
            row = history.days.get(date_key)
            timeline.append(_round_cost_fields(row.copy()) if row is not None else _blank_day_row(date_key))

    result["timeline"] = timeline
    result["timeline_by_model"] = _aligned_series_days(
        timeline, history.model_days, [model["key"] for model in result["models"]], _blank_model_day,
    )
    result["timeline_by_tool"] = _aligned_series_days(
        timeline, history.tool_days, history.tool_days.keys(), _blank_tool_day,
    )
    return result


def _get_all_time_history(
    snapshot: _PricedSessions,
    tool: str,
    current: datetime,
) -> _UsageHistory:
    with snapshot.history_lock:
        cached = snapshot.all_time
        if cached is not None and cached[0] == tool and cached[2].is_current(current):
            return cached[1]
        time_bounds = _UsageTimeBounds()
        history = _aggregate_usage_history(snapshot.sessions, tool, current, time_bounds)
        snapshot.all_time = (tool, history, time_bounds)
        return history


def _get_rolling_history(
    snapshot: _PricedSessions,
    tool: str,
    time_range: str,
    start: str | None,
    cutoff: datetime,
    current: datetime,
) -> _UsageHistory:
    key = (tool, time_range, start)
    with snapshot.history_lock:
        cached = snapshot.rolling_ranges.get(key)
        if cached is None or not (
            # A reused month may have been computed without the extra older
            # sessions now in this snapshot. Only trust it at the same cutoff.
            (time_range != "month" or cached.membership.start == cutoff)
            and cached.membership.matches(cutoff, current)
            and cached.plausibility.is_current(current)
        ):
            membership = _WindowMembership(cutoff, current)
            selected = _filter_sessions_between(snapshot.sessions, cutoff, current, membership=membership)
            snapshot.session_window = (
                (tool, time_range, start, None, timezone_name(current.tzinfo)),
                membership,
                [_strip_usage_events(session) for session in selected],
            )
            restored = snapshot.restart_month if key == _MONTH_HISTORY_KEY else None
            if restored is not None:
                snapshot.restart_month = None
            if (
                restored is not None
                and restored.membership.start == cutoff
                and restored.membership.matches(cutoff, current)
                and restored.plausibility.is_current(current)
                and all(
                    getattr(restored.membership, bound) == getattr(membership, bound)
                    for bound in ("last_before", "first_inside", "last_inside", "first_after")
                )
                and restored.history.data["summary"]["session_count"] == len(selected)
            ):
                # Rebuild display rows from current data, keeping the same order
                # as fresh aggregation. They are never part of the disk record.
                selected.sort(key=_session_response_sort_key, reverse=True)
                restored.history.data["sessions"] = [_strip_usage_events(session) for session in selected]
                cached = restored
            else:
                plausibility = _UsageTimeBounds()
                history = _aggregate_usage_history(selected, tool, current, plausibility)
                cached = _RollingUsage(membership, plausibility, history)
            snapshot.rolling_ranges[key] = cached
        snapshot.rolling_ranges.move_to_end(key)
        if len(snapshot.rolling_ranges) > _ROLLING_RANGE_CACHE_LIMIT:
            snapshot.rolling_ranges.popitem(last=False)
        return cached.history


def _encode_month_history(rolling: _RollingUsage) -> dict[str, Any]:
    def encode_bounds(bounds: _WindowMembership | _UsageTimeBounds) -> dict[str, Any]:
        values = ((item.name, getattr(bounds, item.name)) for item in fields(bounds))
        return {name: value.isoformat() if isinstance(value, _REAL_DATETIME) else value for name, value in values}

    history = rolling.history
    return {
        "membership": encode_bounds(rolling.membership),
        "plausibility": encode_bounds(rolling.plausibility),
        "data": {name: value for name, value in history.data.items() if name in _MONTH_HISTORY_DATA},
        "days": history.days,
        "model_days": history.model_days,
        "tool_days": history.tool_days,
    }


def _decode_month_history(record: dict[str, Any] | None, local_tz) -> _RollingUsage | None:
    """Check cached shapes before installing history into a live snapshot."""
    if record is None:
        return None

    def bounds_values(bounds_type, values):
        if not isinstance(values, dict) or values.keys() != {item.name for item in fields(bounds_type)}:
            raise ValueError("Invalid month history bounds")
        decoded = {}
        for name, value in values.items():
            if name != "include_end" and value is not None:
                timestamp = _REAL_DATETIME.fromisoformat(value)
                if timestamp.tzinfo is None:
                    raise ValueError("Month history bounds need a timezone")
                value = timestamp.astimezone(local_tz)
            decoded[name] = value
        return decoded

    def valid_value(value, expected):
        if expected is None and value is None:
            return True
        if expected is None or type(expected) is float:
            return type(value) in (int, float)
        if isinstance(expected, dict):
            return valid_row(value, expected)
        return type(value) is type(expected)

    def valid_row(row, shape):
        return isinstance(row, dict) and row.keys() == shape.keys() and all(
            valid_value(row[key], expected) for key, expected in shape.items()
        )

    def valid_series(series, shape):
        return isinstance(series, dict) and all(
            isinstance(days, dict) and all(valid_row(row, shape) for row in days.values())
            for days in series.values()
        )

    try:
        membership = _WindowMembership(**bounds_values(_WindowMembership, record["membership"]))
        if (
            membership.include_end is not True or membership.start is None or membership.end is None
            or membership.end < membership.start or not membership.matches(membership.start, membership.end)
        ):
            return None
        plausibility = _UsageTimeBounds(**bounds_values(_UsageTimeBounds, record["plausibility"]))
        if not plausibility.is_current(membership.end):
            return None
        data = record["data"]
        if (
            not isinstance(data, dict) or data.keys() != _MONTH_HISTORY_DATA
            or data["tool"] != "all" or data["timezone"] != timezone_name(local_tz)
        ):
            return None
        summary_shape = _blank_day_row()
        del summary_shape["date"]
        summary_shape.update({
            "total_cost_usd": 0.0, "unpriced_model_count": 0, "cost_complete": False, "unpriced_models": [],
            "estimate_coverage": {"estimated_tokens": 0, "total_tokens": 0, "estimated_pct": None, "unknown_tokens": 0},
        })
        model_shape = _blank_model_row(("", ""), "", "")
        del model_shape["session_ids"]
        model_shape.update({
            "ttft_kinds": [], "session_count": 0, "tools": [], "pricing_status": "", "cost_source": "",
            "cost_available": False, "priced": False, "unpriced": False, "token_source": "", "estimated": False,
        })
        summary, models, unpriced = data["summary"], data["models"], data["unpriced_models"]
        tool_shape = {**_blank_tool_day(), "tool": ""}
        unpriced_shape = {"model": "", "provider": "", "pricing_status": ""}
        if (
            not valid_row(summary, summary_shape) or not all(type(name) is str for name in summary["unpriced_models"])
            or not isinstance(models, list) or not all(
                valid_row(row, model_shape)
                and all(type(kind) is str for kind in row["ttft_kinds"])
                and all(valid_row(tool, tool_shape) for tool in row["tools"])
                for row in models
            )
            or not isinstance(unpriced, list) or not all(valid_row(row, unpriced_shape) for row in unpriced)
        ):
            return None
        split = data["_cost_split_usd"]
        if not isinstance(split, list) or len(split) != len(_COST_SPLIT_KEYS) or any(type(x) is not float for x in split):
            return None
        hours, weekdays = data["hourly_timeline"], data["weekday_hour"]
        if (
            not isinstance(hours, list) or len(hours) != 24
            or not all(valid_row(row, _blank_hour_row(i)) for i, row in enumerate(hours))
            or not isinstance(weekdays, list) or len(weekdays) != 7 * 24
            or not all(valid_row(row, _blank_weekday_hour_row(*divmod(i, 24))) for i, row in enumerate(weekdays))
        ):
            return None
        days, model_days, tool_days = record["days"], record["model_days"], record["tool_days"]
        if (
            not isinstance(days, dict) or not all(valid_row(row, _blank_day_row()) for row in days.values())
            or not valid_series(model_days, _blank_model_day()) or not valid_series(tool_days, _blank_tool_day())
        ):
            return None
        restored_data = {
            "tool": data["tool"],
            "timezone": data["timezone"],
            "summary": data["summary"],
            "_cost_split_usd": tuple(split),
            "models": data["models"],
            "timeline": [],
            "timeline_by_model": {},
            "timeline_by_tool": {},
            "hourly_timeline": data["hourly_timeline"],
            "weekday_hour": data["weekday_hour"],
            "sessions": [],
            "unpriced_models": data["unpriced_models"],
        }
        return _RollingUsage(membership, plausibility, _UsageHistory(restored_data, days, model_days, tool_days))
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def _previous_time_bounds(
    time_range: str,
    now: datetime | None = None,
    start: str | None = None,
    end: str | None = None,
) -> tuple[datetime | None, datetime | None]:
    """Return the immediately preceding equivalent comparison window."""
    cutoff, current = _time_range_cutoff(time_range, now, start, end)
    if cutoff is None:
        return None, None
    normalized = _normalize_time_range(time_range)
    if normalized == "today":
        previous_end = current - timedelta(days=1)
        return previous_end.replace(hour=0, minute=0, second=0, microsecond=0), previous_end
    if normalized == "month":
        prev_year, prev_month = (current.year - 1, 12) if current.month == 1 else (current.year, current.month - 1)
        previous_month_start = datetime(prev_year, prev_month, 1, tzinfo=current.tzinfo)
        previous_month_days = monthrange(prev_year, prev_month)[1]
        if current.day > previous_month_days:
            previous_month_end = cutoff
        else:
            previous_month_end = datetime(
                prev_year,
                prev_month,
                current.day,
                current.hour,
                current.minute,
                current.second,
                current.microsecond,
                tzinfo=current.tzinfo,
            )
        return previous_month_start, previous_month_end

    window_length = current.astimezone(timezone.utc) - cutoff.astimezone(timezone.utc)
    previous_start = (cutoff.astimezone(timezone.utc) - window_length).astimezone(current.tzinfo)
    return previous_start, cutoff


def _sum_comparison_metrics(sessions: list[dict[str, Any]]) -> dict[str, int | float]:
    """Sum the period totals directly from sessions."""
    return {
        "total_tokens": sum(int(session.get("total_tokens") or 0) for session in sessions),
        "cost_cached_usd": round(sum(float(session.get("cost_cached_usd") or 0.0) for session in sessions), 6),
        "call_count": sum(int(session.get("call_count") or 0) for session in sessions),
        "session_count": len(sessions),
    }


def _previous_summary(
    sessions: list[dict[str, Any]],
    start: datetime,
    end: datetime,
    tool: str,
    membership: _WindowMembership | None = None,
) -> dict[str, Any]:
    selected = _filter_sessions_between(sessions, start, end, include_end=False, membership=membership)
    selected.sort(key=_session_response_sort_key, reverse=True)
    models = _aggregate_models(selected, tool, include_tier_details=tool in ("all", "codex"))
    return {
        **_sum_comparison_metrics(selected),
        "_models": models,
        "models": [
            {
                "key": model["key"],
                "model": model["model"],
                "tool": model["tool"],
                "cost_cached_usd": model["est_cost_cached_usd"],
                "total_tokens": model["total_tokens"],
                "call_count": model["call_count"],
                "tools": model["tools"],
            }
            for model in sorted(models, key=lambda model: -model["est_cost_cached_usd"])
            if model["est_cost_cached_usd"] or model["total_tokens"] or model["call_count"]
        ],
    }


def _get_rolling_comparison(
    snapshot: _PricedSessions,
    tool: str,
    time_range: str,
    start: str | None,
    previous_start: datetime,
    previous_end: datetime,
) -> dict[str, Any]:
    key = (tool, time_range, start)
    with snapshot.history_lock:
        cached = snapshot.comparison_ranges.get(key)
        if cached is None or not cached[0].matches(previous_start, previous_end):
            membership = _WindowMembership(previous_start, previous_end, include_end=False)
            summary = _previous_summary(snapshot.sessions, previous_start, previous_end, tool, membership)
            cached = snapshot.comparison_ranges[key] = (membership, summary)
        snapshot.comparison_ranges.move_to_end(key)
        if len(snapshot.comparison_ranges) > _ROLLING_RANGE_CACHE_LIMIT:
            snapshot.comparison_ranges.popitem(last=False)
        return cached[1]


def _get_current_comparison_models(
    snapshot: _PricedSessions,
    tool: str,
    time_range: str,
    start: str | None,
    cutoff: datetime,
    current: datetime,
) -> list[dict[str, Any]]:
    key = (tool, time_range, start)
    with snapshot.history_lock:
        cached = snapshot.comparison_models.get(key)
        if cached is None or not cached[0].matches(cutoff, current):
            membership = _WindowMembership(cutoff, current)
            selected = _filter_sessions_between(snapshot.sessions, cutoff, current, membership=membership)
            models = _aggregate_models(selected, tool, include_tier_details=True)
            cached = snapshot.comparison_models[key] = (membership, models)
        snapshot.comparison_models.move_to_end(key)
        if len(snapshot.comparison_models) > _ROLLING_RANGE_CACHE_LIMIT:
            snapshot.comparison_models.popitem(last=False)
        return cached[1]


def _percentage_change(current: float, previous: float) -> float | None:
    """Calculate a percentage delta, leaving zero baselines undefined."""
    if previous == 0:
        return None
    return round((current - previous) / previous * 100.0, 2)


def _comparison_period_bounds(
    start: datetime,
    end: datetime,
    local_tz,
    *,
    include_end: bool,
) -> tuple[str, str]:
    """Return inclusive local YYYY-MM-DD bounds for a comparison window."""
    start_date = _local_calendar_date(start, local_tz)
    if include_end:
        end_date = _local_calendar_date(end, local_tz)
    elif end > start:
        inclusive_end = (end.astimezone(timezone.utc) - timedelta(microseconds=1)).astimezone(local_tz)
        end_date = max(start_date, _local_calendar_date(inclusive_end, local_tz))
    else:
        end_date = start_date
    return start_date.isoformat(), end_date.isoformat()


def _comparison_period(
    summary: Mapping[str, Any],
    dates: tuple[str, str] | None = None,
) -> dict[str, Any]:
    """Normalize comparison metrics for one period."""
    session_count = _as_int(summary.get("session_count"))
    cost_cached_usd = round(float(summary.get("cost_cached_usd") or 0.0), 6)
    period: dict[str, Any] = {
        "total_tokens": _as_int(summary.get("total_tokens")),
        "cost_cached_usd": cost_cached_usd,
        "call_count": _as_int(summary.get("call_count")),
        "session_count": session_count,
        "cost_per_session_usd": round(cost_cached_usd / session_count, 6) if session_count > 0 else None,
    }
    if dates is not None:
        period["start_date"], period["end_date"] = dates
    return period


def _build_comparison(
    current_summary: dict[str, Any],
    previous_summary: dict[str, Any],
    label: str,
    *,
    current_dates: tuple[str, str] | None = None,
    previous_dates: tuple[str, str] | None = None,
    current_models: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build comparable current/previous period metrics."""
    current = _comparison_period(current_summary, current_dates)
    previous = {
        **_comparison_period(previous_summary, previous_dates),
        "models": previous_summary["models"],
    }
    curr_cps = current["cost_per_session_usd"]
    prev_cps = previous["cost_per_session_usd"]
    has_both_cps = curr_cps is not None and prev_cps is not None
    return {
        "label": label,
        "current": current,
        "previous": previous,
        "delta": {
            "total_tokens": current["total_tokens"] - previous["total_tokens"],
            "cost_cached_usd": round(current["cost_cached_usd"] - previous["cost_cached_usd"], 6),
            "call_count": current["call_count"] - previous["call_count"],
            "session_count": current["session_count"] - previous["session_count"],
            "cost_per_session_usd": round(curr_cps - prev_cps, 6) if has_both_cps else None,
        },
        "change_pct": {
            "total_tokens": _percentage_change(current["total_tokens"], previous["total_tokens"]),
            "cost_cached_usd": _percentage_change(current["cost_cached_usd"], previous["cost_cached_usd"]),
            "call_count": _percentage_change(current["call_count"], previous["call_count"]),
            "session_count": _percentage_change(current["session_count"], previous["session_count"]),
            "cost_per_session_usd": _percentage_change(curr_cps, prev_cps) if has_both_cps else None,
        },
        "decomposition": decompose_spend(
            previous,
            current,
            previous_summary.get("_models"),
            current_models,
        ),
    }


_MIN_PLAUSIBLE_USAGE_YEAR = 2020
_MAX_USAGE_AGE_DAYS = 3650


def _is_plausible_usage_time(parsed: datetime, current: datetime) -> bool:
    """Reject sentinel/corrupt timestamps that would distort all-time averages."""
    if parsed.year < _MIN_PLAUSIBLE_USAGE_YEAR:
        return False
    if parsed > current + timedelta(days=1):
        return False
    return (current - parsed).days <= _MAX_USAGE_AGE_DAYS


def _session_span_start(
    sessions: list[dict[str, Any]],
    local_tz,
    current: datetime,
) -> datetime | None:
    """Return the earliest plausible timestamp present on the filtered sessions."""
    earliest: datetime | None = None
    for session in sessions:
        if not isinstance(session, dict):
            continue
        for key in ("created_at", "start_time", "activity_at", "end_time"):
            parsed = _coerce_timestamp(session.get(key), local_tz)
            if parsed is None or not _is_plausible_usage_time(parsed, current):
                continue
            if earliest is None or parsed < earliest:
                earliest = parsed
    return earliest


def _filter_period_days(
    cutoff: datetime | None,
    current: datetime,
    sessions: list[dict[str, Any]],
) -> float:
    """Length of the selected filter in days, used for a 30-day run-rate.

    Bounded ranges use the filter window, including quiet days. All-time uses
    the span from the first plausible session to the end of the window so the
    average reflects actual history rather than an unbounded calendar.
    """
    start = cutoff
    if start is None:
        start = _session_span_start(
            sessions,
            current.tzinfo or local_timezone(),
            current,
        )
    if start is None:
        return 30.0 if sessions else 1.0
    elapsed = current.astimezone(timezone.utc) - start.astimezone(timezone.utc)
    return max(elapsed.total_seconds() / 86400.0, 1.0)


def _projected_cost(total_cost: float, period_days: float, target_days: float = 30.0) -> float:
    """Extrapolate filter spend to ``target_days`` from the average daily cost."""
    days = max(float(period_days), 1.0)
    return round(float(total_cost) / days * float(target_days), 6)


def _projected_30d_cost(total_cost: float, period_days: float) -> float:
    """Extrapolate filter spend to 30 days from the average daily cost."""
    return _projected_cost(total_cost, period_days, 30.0)


def _session_group_analytics(
    sessions: list[dict[str, Any]],
    summary: dict[str, Any],
) -> dict[str, Any]:
    """Compute Insights session metrics from current lineage and filtered usage."""
    grouped_sessions = sessions
    if sessions:
        try:
            from ..usage_store import read_session_identities
            from .session_groups import group_sessions
            from .session_lineage import read_session_parents

            grouped_sessions = group_sessions(sessions, read_session_parents(), read_session_identities)
        except Exception:
            # Session lineage is optional for rendering Insights.
            pass

    raw_by_key = {(str(s.get("tool") or ""), str(s.get("id") or "")): s for s in sessions}
    top_sessions: list[dict[str, Any]] = []
    for session in sorted(
        grouped_sessions,
        key=lambda item: float(item.get("cost_cached_usd") or 0.0),
        reverse=True,
    )[:5]:
        # Standalone rows keep the pricing provenance of their raw session.
        pricing = session if session.get("breakdown") else raw_by_key.get(
            (str(session.get("tool") or ""), str(session.get("id") or "")), session,
        )
        top_sessions.append({
            "id": str(session.get("id") or ""),
            "title": str(session.get("title") or "Untitled Session"),
            "tool": str(session.get("tool") or ""),
            "model": str(session.get("model") or "unknown"),
            "total_tokens": _as_int(session.get("total_tokens")),
            "call_count": _as_int(session.get("call_count")),
            "cost_cached_usd": round(float(session.get("cost_cached_usd") or 0.0), 6),
            "estimated": bool(session.get("estimated")),
            "token_source": str(session.get("token_source") or ("estimated" if session.get("estimated") else "reported")),
            "pricing_status": str(pricing.get("pricing_status") or pricing.get("cost_source") or "unknown"),
            "cost_source": str(pricing.get("cost_source") or pricing.get("pricing_status") or "unknown"),
            "cost_available": session.get("cost_available") is not False,
            "cost_partial": bool(session.get("cost_partial")),
            "breakdown": session.get("breakdown") or [],
            "activity_at": str(
                session.get("activity_at")
                or session.get("created_at")
                or session.get("start_time")
                or ""
            ),
        })

    current_cost = round(float(summary.get("cost_cached_usd") or 0.0), 6)
    return {
        "avg_tokens_per_session": round(
            _as_int(summary.get("total_tokens")) / len(grouped_sessions), 2
        ) if grouped_sessions else 0.0,
        "avg_cost_per_session_usd": round(
            current_cost / len(grouped_sessions), 6
        ) if grouped_sessions else 0.0,
        "top_sessions": top_sessions,
    }


def _build_analytics(
    data: dict[str, Any],
    time_range: str,
    source_sessions: list[dict[str, Any]],
    now: datetime | None = None,
    start: str | None = None,
    end: str | None = None,
    *,
    snapshot: _PricedSessions | None = None,
    include_comparison: bool = True,
    include_session_groups: bool = True,
) -> dict[str, Any]:
    """Build secondary analytics from the already-filtered dashboard data."""
    normalized = _normalize_time_range(time_range)
    resolved_now = _resolve_now(now)
    cutoff, current = _time_range_cutoff(normalized, resolved_now, start, end)
    summary = data.get("summary") if isinstance(data.get("summary"), dict) else {}
    timeline = [t for t in list(data.get("timeline") or []) if isinstance(t, dict)]
    sessions = [s for s in list(data.get("sessions") or []) if isinstance(s, dict)]

    usage_days = [day for day in timeline if _day_has_usage(day)]
    peak_day = None
    if usage_days:
        peak = max(usage_days, key=lambda item: float(item.get("cost_cached_usd") or 0.0))
        peak_day = {
            "date": str(peak.get("date") or ""),
            "cost_cached_usd": round(float(peak.get("cost_cached_usd") or 0.0), 6),
            "total_tokens": _as_int(peak.get("total_tokens")),
            "call_count": _as_int(peak.get("call_count")),
        }

    daily_calls = [
        {
            "date": str(day.get("date") or ""),
            "call_count": _as_int(day.get("call_count")),
        }
        for day in timeline
    ]

    current_cost = round(float(summary.get("cost_cached_usd") or 0.0), 6)
    period_days = _filter_period_days(cutoff, current, sessions)
    projection_days = monthrange(current.year, current.month)[1] if normalized == "month" else 30
    projected_30d = _projected_30d_cost(current_cost, period_days)
    monthly_projection = _projected_cost(current_cost, period_days, float(projection_days))
    if normalized == "all":
        projection_basis = "all_run_rate"
    elif normalized == "month":
        projection_basis = "current_month_run_rate"
    elif normalized == "custom":
        projection_basis = "custom_run_rate"
    else:
        projection_basis = f"{normalized}_run_rate"

    comparison = None
    if include_comparison:
        previous_start, previous_end = _previous_time_bounds(normalized, resolved_now, start, end)
        if previous_start is not None and previous_end is not None and cutoff is not None:
            tool = str(data.get("tool") or "all")
            previous_summary = (
                _previous_summary(source_sessions, previous_start, previous_end, tool)
                if snapshot is None else _get_rolling_comparison(
                    snapshot, tool, normalized, start, previous_start, previous_end,
                )
            )
            labels = {
                "month": "previous calendar month to date",
                "today": "same period yesterday",
                "30d": "previous 30 days",
                "7d": "previous 7 days",
                "24h": "previous 24 hours",
            }
            if normalized == "custom":
                inclusive_days = max((current.date() - cutoff.date()).days + 1, 1)
                unit = "day" if inclusive_days == 1 else "days"
                labels["custom"] = f"previous {inclusive_days} {unit}"
            local_tz = current.tzinfo or local_timezone()
            if tool in ("all", "codex"):
                current_models = (
                    _aggregate_models(
                        _filter_sessions_between(source_sessions, cutoff, current, include_end=True),
                        tool,
                        include_tier_details=True,
                    )
                    if snapshot is None else _get_current_comparison_models(
                        snapshot, tool, normalized, start, cutoff, current,
                    )
                )
            else:
                current_models = data.get("models") if isinstance(data.get("models"), Sequence) else ()
            comparison = _build_comparison(
                summary,
                previous_summary,
                labels[normalized],
                current_dates=_comparison_period_bounds(cutoff, current, local_tz, include_end=True),
                previous_dates=_comparison_period_bounds(previous_start, previous_end, local_tz, include_end=False),
                current_models=current_models,
            )

    return {
        "window_start": cutoff.isoformat() if cutoff is not None else None,
        "window_end": current.isoformat(),
        "active_days": len(usage_days),
        "daily_calls": daily_calls,
        **(_session_group_analytics(sessions, summary) if include_session_groups else {}),
        "peak_day": peak_day,
        "projected_30d_usd": projected_30d,
        "monthly_projection_usd": monthly_projection,
        "projection_days": projection_days,
        "projection_basis": projection_basis,
        "comparison": comparison,
    }


def _heatmap_rows_from_timeline(
    timeline: list[dict[str, Any]],
    start_day: date,
    end_day: date,
) -> list[dict[str, Any]]:
    """Select an exact local-date window from an already-built daily timeline."""
    rows_by_date = {
        str(row.get("date")): row
        for row in timeline
        if isinstance(row, dict) and row.get("date")
    }
    rows: list[dict[str, Any]] = []
    for day in _iter_dates(start_day, end_day):
        date_key = day.isoformat()
        existing = rows_by_date.get(date_key)
        rows.append(
            _round_cost_fields(dict(existing))
            if existing is not None
            else _blank_day_row(date_key)
        )
    return rows


def _build_heatmap_daily(
    sessions: list[dict[str, Any]],
    start_day: date,
    end_day: date,
    local_tz,
    reference_now: datetime,
    *,
    model_days: dict[str, dict[str, dict[str, Any]]] | None = None,
    model_index: dict[str, dict[str, str]] | None = None,
    tool_days: dict[str, dict[str, dict[str, Any]]] | None = None,
    tool: str = "all",
) -> list[dict[str, Any]]:
    """Aggregate only daily heatmap metrics for source sessions in the date window."""
    rows = {
        day.isoformat(): _blank_day_row(day.isoformat())
        for day in _iter_dates(start_day, end_day)
    }
    session_ids: dict[str, set[str]] = defaultdict(set)
    model_keys = {}

    def record_point(
        when: datetime,
        session_key: str,
        uncached_input: int,
        cached_input: int,
        cache_write: int,
        output: int,
        reasoning_output: int,
        total_tokens: int,
        call_count: int,
        cost: Mapping[str, float],
        model_key: str,
        session_tool: str,
    ) -> None:
        if not _is_plausible_usage_time(when, reference_now):
            return
        date_key = when.date().isoformat()
        row = rows.get(date_key)
        if row is None:
            return
        _add_token_metrics(
            row,
            uncached_input,
            cached_input,
            cache_write,
            output,
            reasoning_output,
            total_tokens,
            call_count,
            cost,
        )
        session_ids[date_key].add(session_key)
        if model_days is not None:
            _add_series_day(model_days, model_key, date_key, total_tokens, call_count, cost, cached_input=cached_input)
        if tool_days is not None:
            _add_series_day(tool_days, session_tool, date_key, total_tokens, call_count, cost)
        if model_index is not None:
            _add_model_metadata(model_index, model_key, session_tool)

    for session_index, session in enumerate(sessions):
        bounds = session.get("_usage_bounds")
        if bounds is not None and (bounds[1].astimezone(local_tz).date() < start_day or bounds[0].astimezone(local_tz).date() > end_day):
            continue
        session_key = f"{session.get('tool', '')}:{session.get('id', f'session-{session_index}')}"
        session_tool = str(session.get("tool") or (tool if tool != "all" else "")).strip()
        event_rows: list[tuple[dict[str, Any], datetime]] = []
        fallback_event_time = _session_timestamp(session, local_tz)
        raw_events = session.get("usage_events")
        if isinstance(raw_events, _EVENT_SEQUENCES):
            for event in raw_events:
                if not isinstance(event, dict):
                    continue
                event_time = _event_timestamp(event, local_tz)
                if event_time is None and fallback_event_time is not None:
                    event = dict(event)
                    event["timestamp"] = fallback_event_time.isoformat()
                    event_time = fallback_event_time
                if event_time is not None:
                    event_rows.append((event, event_time))

        if event_rows:
            for event, event_time in event_rows:
                if (
                    event_time.date() < start_day
                    or event_time.date() > end_day
                    or not _is_plausible_usage_time(event_time, reference_now)
                ):
                    continue
                event_uncached, event_cached, event_cache_write, event_output, event_reasoning, event_total = _event_metrics(event)
                event_cost = _event_cost(
                    session,
                    event,
                    event_uncached,
                    event_cached,
                    event_output,
                    event_cache_write,
                )
                record_point(
                    event_time,
                    session_key,
                    event_uncached,
                    event_cached,
                    event_cache_write,
                    event_output,
                    event_reasoning,
                    event_total,
                    _event_call_count(event),
                    event_cost,
                    _usage_model_key(session, event, tool, model_keys),
                    session_tool,
                )
            continue

        activity_time = _session_activity_time(session, local_tz)
        session_cost = {
            "cost_cached_usd": float(session.get("cost_cached_usd") or 0.0),
            "cost_uncached_usd": float(session.get("cost_uncached_usd") or 0.0),
            "savings_usd": float(session.get("savings_usd") or 0.0),
        }
        if activity_time is not None:
            record_point(
                activity_time,
                session_key,
                _as_int(session.get("uncached_input")),
                _as_int(session.get("cached_input")),
                _as_int(session.get("cache_write")),
                _as_int(session.get("output")),
                _as_int(session.get("reasoning_output")),
                _as_int(session.get("total_tokens")),
                _as_int(session.get("call_count")),
                session_cost,
                _usage_model_key(session, {}, tool, model_keys),
                session_tool,
            )
            continue

        date_key = _session_date(session, local_tz)
        if date_key == "unknown":
            continue
        try:
            parsed_day = date.fromisoformat(date_key)
            dated = datetime(parsed_day.year, parsed_day.month, parsed_day.day, tzinfo=local_tz)
        except ValueError:
            continue
        if start_day <= parsed_day <= end_day:
            record_point(
                dated,
                session_key,
                _as_int(session.get("uncached_input")),
                _as_int(session.get("cached_input")),
                _as_int(session.get("cache_write")),
                _as_int(session.get("output")),
                _as_int(session.get("reasoning_output")),
                _as_int(session.get("total_tokens")),
                _as_int(session.get("call_count")),
                session_cost,
                _usage_model_key(session, {}, tool, model_keys),
                session_tool,
            )

    for date_key, row in rows.items():
        row["session_count"] = len(session_ids.get(date_key, set()))
        _finalize_token_bucket(row)
    return list(rows.values())


def _get_fixed_range_usage(
    snapshot: _PricedSessions,
    tool: str,
    cutoff: datetime,
    current: datetime,
    start: str,
    end: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    key = (tool, cutoff, current)
    with snapshot.history_lock:
        cached = snapshot.fixed_ranges.get(key)
        if cached is None:
            selected = _filter_sessions_between(snapshot.sessions, cutoff, current)
            data = _build_usage_data(selected, tool, window_start=cutoff, window_end=current)
            analytics = _build_analytics(
                data, "custom", snapshot.sessions, start=start, end=end, include_session_groups=False,
            )
            cached = snapshot.fixed_ranges[key] = (data, analytics)
            if len(snapshot.fixed_ranges) > _FIXED_RANGE_CACHE_LIMIT:
                snapshot.fixed_ranges.popitem(last=False)
        snapshot.fixed_ranges.move_to_end(key)
        data = cached[0].copy()

    # Lineage can change independently of the cached usage snapshot.
    fresh = _session_group_analytics(data["sessions"], data["summary"])
    return data, {**cached[1], **fresh}


def _get_heatmap_usage(
    sessions: list[dict[str, Any]],
    tool: str,
    start: date,
    end: date,
    current: datetime,
    snapshot: _PricedSessions | None,
) -> _HeatmapUsage:
    def build() -> _HeatmapUsage:
        model_days: dict[str, dict[str, dict[str, Any]]] = {}
        model_index: dict[str, dict[str, str]] = {}
        tool_days: dict[str, dict[str, dict[str, Any]]] = {}
        daily = _build_heatmap_daily(
            sessions, start, end, current.tzinfo, current,
            model_days=model_days, model_index=model_index, tool_days=tool_days, tool=tool,
        )
        return _HeatmapUsage(daily, model_days, model_index, tool_days)

    if snapshot is None:
        return build()
    with snapshot.history_lock:
        cached = snapshot.heatmap
        if cached is None or cached[:2] != (tool, end):
            cached = snapshot.heatmap = (tool, end, build())
        return cached[2]


def _project_tool_costs(sessions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    totals: dict[tuple[str, str], tuple[float, int]] = {}
    for session in sessions:
        key = (str(session.get("tool") or ""), str(session.get("provider") or ""))
        raw_cost = session.get("cost_cached_usd")
        if raw_cost is None:
            raw_cost = session.get("est_cost_cached_usd")
        cost = float(raw_cost or 0.0)
        # The donut uses the last tool it encounters for each displayed group.
        prior_cost, prior_tokens = totals.pop(key, (0.0, 0))
        totals[key] = (
            prior_cost + (cost if math.isfinite(cost) else 0.0),
            prior_tokens + _as_int(session.get("total_tokens")),
        )
    return [
        {"tool": tool, "provider": provider, "cost_cached_usd": cost, "total_tokens": tokens}
        for (tool, provider), (cost, tokens) in totals.items()
    ]


def _filter_usage_data(
    data: dict[str, Any],
    time_range: str,
    now: datetime | None = None,
    start: str | None = None,
    end: str | None = None,
    *,
    snapshot: _PricedSessions | None = None,
    include_sessions: bool = True,
    include_cost_breakdown: bool = False,
    defer: Iterable[str] = (),
) -> dict[str, Any]:
    """Apply a time range and rebuild all derived metrics."""
    normalized = _normalize_time_range(time_range)
    normalized_defer = _normalize_defer(defer)
    if normalized == "all" or (normalized == "custom" and start and end):
        normalized_defer = frozenset()
    source_sessions = (
        snapshot.sessions if snapshot is not None
        else [s for s in (data.get("sessions") or []) if isinstance(s, dict)]
    )
    tool = str(data.get("tool") or "all")

    # The activity heatmap always describes the current local calendar date
    # and the 29 dates before it, regardless of the selected dashboard range.
    # Keep this reference separate from ``current`` below because custom
    # ranges can end on a historical date.
    heatmap_tz = local_timezone()
    heatmap_now = _resolve_now(now)
    heatmap_end_day = heatmap_now.date()
    heatmap_start_day = heatmap_end_day - timedelta(days=29)
    cutoff, current = _time_range_cutoff(normalized, heatmap_now, start, end)
    analytics = None
    uses_cache = False
    if normalized == "all":
        if snapshot is None:
            result = _build_usage_data(source_sessions, tool, window_end=current)
        else:
            history = _get_all_time_history(snapshot, tool, current)
            result = _render_usage_history(history, None, current, heatmap_tz)
            uses_cache = True
    elif snapshot is not None and normalized == "custom" and start and end and cutoff is not None:
        result, analytics = _get_fixed_range_usage(snapshot, tool, cutoff, current, start, end)
        uses_cache = True
    elif snapshot is not None and cutoff is not None:
        history = _get_rolling_history(snapshot, tool, normalized, start, cutoff, current)
        result = _render_usage_history(history, cutoff, current, heatmap_tz)
        uses_cache = True
    else:
        filtered_sessions = _filter_sessions(source_sessions, normalized, heatmap_now, start, end)
        result = _build_usage_data(
            filtered_sessions,
            tool,
            window_start=cutoff,
            window_end=current,
        )

    heatmap_model_index: dict[str, dict[str, str]] = {}
    if "heatmap" not in normalized_defer:
        if normalized == "all":
            result["heatmap_daily"] = _heatmap_rows_from_timeline(
                result["timeline"],
                heatmap_start_day,
                heatmap_end_day,
            )
            timeline_dates = {row["date"]: index for index, row in enumerate(result["timeline"])}
            result["heatmap_by_model"] = _heatmap_series_from_timeline(
                result["heatmap_daily"], timeline_dates, result["timeline_by_model"], _blank_model_day,
            )
            result["heatmap_by_tool"] = _heatmap_series_from_timeline(
                result["heatmap_daily"], timeline_dates, result["timeline_by_tool"], _blank_tool_day,
            )
        else:
            heatmap = _get_heatmap_usage(
                source_sessions, tool, heatmap_start_day, heatmap_end_day, heatmap_now, snapshot,
            )
            result["heatmap_daily"] = heatmap.daily
            heatmap_model_index = heatmap.model_index
            keys = list(dict.fromkeys([model["key"] for model in result["models"]] + list(heatmap.model_days)))
            result["heatmap_by_model"] = _aligned_series_days(
                result["heatmap_daily"], heatmap.model_days, keys, _blank_model_day,
            )
            result["heatmap_by_tool"] = _aligned_series_days(
                result["heatmap_daily"], heatmap.tool_days, heatmap.tool_days.keys(), _blank_tool_day,
            )
    # Selected model rows take precedence over metadata from the wider
    # heatmap window, which can contain additional tools for the same key.
    result["model_index"] = {
        **heatmap_model_index,
        **{model["key"]: {"tool": model["tool"], "model": model["model"]} for model in result["models"]},
    }
    result["time_range"] = normalized
    result["analytics"] = analytics if analytics is not None else _build_analytics(
        result,
        normalized,
        source_sessions,
        heatmap_now,
        start,
        end,
        snapshot=snapshot,
        include_comparison="comparison" not in normalized_defer,
        include_session_groups="session_groups" not in normalized_defer,
    )
    if normalized_defer:
        result["deferred"] = sorted(normalized_defer)
    if not include_sessions:
        result["tool_costs"] = _project_tool_costs(result.pop("sessions"))
    cost_split = result.pop("_cost_split_usd")
    if include_cost_breakdown:
        result["summary"] = {**result["summary"], "cost_split_usd": dict(zip(_COST_SPLIT_KEYS, cost_split))}
    # Library callers can mutate the returned payload without touching cached aggregates.
    return deepcopy(result) if uses_cache else result


def _canonical_model_name(name: Any) -> str:
    """Resolve a raw model name to its canonical name if known."""
    raw = str(name or "").strip()
    if not raw:
        return ""
    resolved = PRICING_CATALOG.resolve(raw)
    return resolved.canonical_model if resolved.canonical_model else _CANONICAL_MODELS.get(raw.lower(), raw)


def _sum_token_usage(usages: list[TokenUsage]) -> TokenUsage:
    """Aggregate normalized token usage without losing cache-write components."""
    total = sum(usage.total_tokens for usage in usages)
    aggregate = TokenUsage(
        input_tokens=sum(usage.input_tokens for usage in usages),
        cached_input_tokens=sum(usage.cached_input_tokens for usage in usages),
        output_tokens=sum(usage.output_tokens for usage in usages),
        reasoning_output_tokens=sum(usage.reasoning_output_tokens for usage in usages),
        total_tokens=total,
        cache_read_tokens=sum(usage.cache_read_tokens or 0 for usage in usages),
        cache_write_tokens=sum(usage.cache_write_tokens for usage in usages),
        cache_write_5m_tokens=sum(usage.cache_write_5m_tokens for usage in usages),
        cache_write_1h_tokens=sum(usage.cache_write_1h_tokens for usage in usages),
        preserve_total=True,
    )
    # The sum of authoritative provider totals must not be raised to the
    # component-derived bound during an intermediate merge.
    aggregate.total_tokens = total
    return aggregate


def _max_token_usage(left: TokenUsage, right: TokenUsage) -> TokenUsage:
    """Merge two cumulative usage snapshots without adding duplicate usage."""
    return TokenUsage(
        input_tokens=max(left.input_tokens, right.input_tokens),
        cached_input_tokens=max(left.cached_input_tokens, right.cached_input_tokens),
        output_tokens=max(left.output_tokens, right.output_tokens),
        reasoning_output_tokens=max(left.reasoning_output_tokens, right.reasoning_output_tokens),
        total_tokens=max(left.total_tokens, right.total_tokens),
        cache_read_tokens=max(left.cache_read_tokens or 0, right.cache_read_tokens or 0),
        cache_write_tokens=max(left.cache_write_tokens, right.cache_write_tokens),
        cache_write_5m_tokens=max(left.cache_write_5m_tokens, right.cache_write_5m_tokens),
        cache_write_1h_tokens=max(left.cache_write_1h_tokens, right.cache_write_1h_tokens),
        preserve_total=True,
    )


def _sum_event_component_usage(events: list[UsageEvent]) -> TokenUsage:
    """Aggregate event components without trusting reconciled event totals."""
    aggregate = _sum_token_usage([event.usage for event in events])
    component_total = aggregate.total_input + aggregate.output_tokens
    aggregate.total_tokens = component_total or sum(event.usage.total_tokens for event in events)
    return aggregate


def _subtract_component_usage(total: TokenUsage, represented: TokenUsage) -> TokenUsage:
    """Return component-level usage not present in a represented aggregate."""
    input_tokens = max(0, total.input_tokens - represented.input_tokens)
    cached_input = max(0, total.cached_input_tokens - represented.cached_input_tokens)
    output_tokens = max(0, total.output_tokens - represented.output_tokens)
    reasoning_output = max(
        0,
        total.reasoning_output_tokens - represented.reasoning_output_tokens,
    )
    cache_write = max(0, total.cache_write_tokens - represented.cache_write_tokens)
    cache_write_5m = max(
        0,
        total.cache_write_5m_tokens - represented.cache_write_5m_tokens,
    )
    cache_write_1h = max(
        0,
        total.cache_write_1h_tokens - represented.cache_write_1h_tokens,
    )
    return TokenUsage(
        input_tokens=input_tokens,
        cached_input_tokens=cached_input,
        output_tokens=output_tokens,
        reasoning_output_tokens=reasoning_output,
        total_tokens=max(
            input_tokens + cache_write + output_tokens,
            max(0, total.total_tokens - represented.total_tokens),
        ),
        cache_read_tokens=max(0, (total.cache_read_tokens or 0) - (represented.cache_read_tokens or 0)),
        cache_write_tokens=cache_write,
        cache_write_5m_tokens=cache_write_5m,
        cache_write_1h_tokens=cache_write_1h,
        preserve_total=True,
    )


def _has_component_usage(usage: TokenUsage) -> bool:
    """Whether a usage aggregate contains any component-level tokens."""
    return any((
        usage.input_tokens,
        usage.cached_input_tokens,
        usage.output_tokens,
        usage.reasoning_output_tokens,
        usage.cache_write_tokens,
        usage.total_tokens,
    ))


def _event_identity(event: UsageEvent) -> tuple[str, ...]:
    """Return a stable identity for event-level cross-file deduplication."""
    if event.event_id:
        return ("event_id", str(event.event_id))
    timestamp = event.timestamp.isoformat() if hasattr(event.timestamp, "isoformat") else str(event.timestamp or "")
    usage = event.usage
    return (
        "fingerprint",
        timestamp,
        str(event.model or ""),
        str(usage.input_tokens),
        str(usage.cached_input_tokens),
        str(usage.output_tokens),
        str(usage.reasoning_output_tokens),
        str(usage.cache_write_tokens),
        str(usage.cache_write_5m_tokens),
        str(usage.cache_write_1h_tokens),
    )


def _merge_usage_sessions(sessions: list[UsageSession]) -> list[UsageSession]:
    """Merge segmented records that share one provider and canonical session ID."""
    merged: dict[tuple[str, str], UsageSession] = {}
    order: list[tuple[str, str]] = []
    for session in sessions:
        if session.cost is not None and (
            session.cost.source == "reported" or session.cost.reported_usd is not None
        ):
            _materialize_reported_call_events(session)
        key = (normalize_source_key(str(session.tool or session.provider or "")), str(session.id))
        current = merged.get(key)
        if current is None:
            merged[key] = session
            order.append(key)
            continue

        seen_event_ids = {
            identity
            for event in current.events
            if (identity := _event_identity(event)) is not None
        }
        current_event_identities = set(seen_event_ids)
        current_comparable_event_identities = {
            _event_identity(event)
            for event in current.events
            if not event.metadata.get("synthetic")
        } or current_event_identities
        represented = _sum_event_component_usage(session.events)
        residual = (
            _subtract_component_usage(session.usage, represented)
            if session.events
            else session.usage
        )
        represented_calls = sum(
            _event_call_count(event.to_legacy_dict())
            for event in session.events
        )
        residual_calls = max(0, session.call_count - represented_calls)

        current_is_reported = bool(
            current.cost
            and current.cost.source == "reported"
            and current.cost.reported_usd is not None
        )
        incoming_is_reported = bool(
            session.cost
            and session.cost.source == "reported"
            and session.cost.reported_usd is not None
        )
        duplicate_events: list[UsageEvent] = []
        duplicate_calls = 0
        new_events: list[UsageEvent] = []
        for event in session.events:
            identity = _event_identity(event)
            if identity in seen_event_ids:
                duplicate_events.append(event)
                duplicate_calls += _event_call_count(event.to_legacy_dict())
                continue
            seen_event_ids.add(identity)
            new_events.append(event)
        duplicate_usage = _sum_event_component_usage(duplicate_events)
        incoming_event_identities = {
            _event_identity(event)
            for event in session.events
        }

        # A fully duplicate segment contributes no tokens or calls again. A
        # source record with no events can still contribute an authoritative
        # session-level residual. Duplicate-event snapshots can also carry
        # newer aggregate totals, which are cumulative and must be reconciled
        # without counting their events again.
        if not new_events and session.events:
            current.usage = _max_token_usage(current.usage, session.usage)
            current.call_count = max(current.call_count, session.call_count)
            continue

        if current_is_reported and not incoming_is_reported:
            _allocate_reported_cost_to_events(current)
        elif incoming_is_reported and not current_is_reported:
            _allocate_reported_cost_to_events(session)
        elif current_is_reported and incoming_is_reported:
            for event in (*current.events, *new_events):
                event.cost = None

        current.events.extend(new_events)
        combined_usage = _sum_event_component_usage(current.events)
        missing_residual = _subtract_component_usage(residual, combined_usage)
        current.usage = (
            _sum_token_usage([combined_usage, missing_residual])
            if _has_component_usage(missing_residual)
            else combined_usage
        )
        new_call_count = sum(
            _event_call_count(event.to_legacy_dict())
            for event in new_events
        )
        residual_call_count = residual_calls
        if new_events and _has_component_usage(residual) and not _has_component_usage(missing_residual):
            residual_call_count = 0
        current.call_count += new_call_count + residual_call_count
        current.metadata.update(session.metadata)
        current.metadata["merged_session_count"] = int(
            current.metadata.get("merged_session_count", 1)
        ) + 1

        if current_is_reported and incoming_is_reported and current.cost and session.cost:
            current_comparable = current_comparable_event_identities
            incoming_comparable = {
                _event_identity(event)
                for event in session.events
                if not event.metadata.get("synthetic")
            } or incoming_event_identities
            incoming_is_subset = incoming_comparable <= current_comparable
            current_is_subset = current_comparable <= incoming_comparable
            if incoming_is_subset:
                # The incoming record contains no unique calls; its reported
                # total is already covered by the current event set.
                pass
            elif current_is_subset:
                # The incoming record is the more complete snapshot of the same
                # authoritative session, regardless of merge order.
                current.cost = session.cost
            else:
                session_total = represented.total_tokens
                if session_total > 0:
                    accepted_share = Decimal(
                        max(0, session_total - duplicate_usage.total_tokens)
                    ) / Decimal(session_total)
                elif duplicate_calls > 0:
                    accepted_share = Decimal(
                        max(0, session.call_count - duplicate_calls)
                    ) / Decimal(max(1, session.call_count))
                else:
                    accepted_share = Decimal(1)
                current.cost = CostEstimate(
                    cached_usd=current.cost.cached_usd + session.cost.cached_usd * accepted_share,
                    uncached_usd=current.cost.uncached_usd + session.cost.uncached_usd * accepted_share,
                    savings_usd=current.cost.savings_usd + session.cost.savings_usd * accepted_share,
                    reported_usd=current.cost.reported_usd + session.cost.reported_usd * accepted_share,
                    currency=current.cost.currency,
                    source="reported",
                )
        elif current_is_reported != incoming_is_reported or not current_is_reported:
            # Mixed provenance is rebuilt from event-level reported and
            # estimated costs during the normal refresh pass.
            current.cost = None

        for timestamp_name, reducer in (
            ("created_at", min),
            ("start_time", min),
        ):
            values = [
                value
                for value in (getattr(current, timestamp_name), getattr(session, timestamp_name))
                if value is not None
            ]
            if values:
                setattr(current, timestamp_name, reducer(values))
        for timestamp_name in ("end_time", "activity_at"):
            values = [
                value
                for value in (getattr(current, timestamp_name), getattr(session, timestamp_name))
                if value is not None
            ]
            if values:
                setattr(current, timestamp_name, max(values))
        if len(str(session.title or "")) > len(str(current.title or "")):
            current.title = session.title

    for key, session in merged.items():
        models = {
            str(model).strip()
            for model in [session.model, *(event.model for event in session.events)]
            if model and str(model).strip().lower() not in {"mixed", "unknown"}
        }
        if len(models) > 1:
            session.model = "mixed"
        elif models:
            session.model = next(iter(models))
        for event in session.events:
            if event.model is None and session.model != "mixed":
                event.model = session.model
    return [merged[key] for key in order]

def _memoize_serialized_costs(
    session: UsageSession, serialized: dict[str, Any], event_cost_splits: dict[int, _CostSplit],
) -> None:
    """Reuse freshly calculated event costs in every aggregate pass.

    Reported values still follow _event_cost's baseline/savings rules. For
    time-dependent prices, retain the timestamp context: placing an undated
    event at a different fallback time can legitimately change its tier.
    """
    local_tz = local_timezone()
    fallback = _session_timestamp(serialized, local_tz)
    timestamps = []
    time_dependent_models = {}
    provider_hint = str(serialized.get("provider") or serialized.get("tool") or "") or None
    for event_index, (event, row) in enumerate(zip(session.events, serialized.get("usage_events", []))):
        model = str(row.get("model") or serialized.get("model") or "")
        if model not in time_dependent_models:
            provider = _model_provider(model, provider_hint)
            time_dependent_models[model] = PRICING_CATALOG.resolve(model, provider).pricing_tier is not None
        event_time = row.get("timestamp") or serialized.get("created_at") or serialized.get("start_time")
        priced_time = event.timestamp or session.created_at or session.start_time or session.end_time or session.activity_at
        priced_time = priced_time.isoformat() if priced_time is not None else None
        time_dependent = time_dependent_models[model] or (
            (row.get("metadata") or {}).get("service_tier") == "ultrafast"
        )
        if (row.get("reported_cost_usd") is None
                and serialized.get("reported_cost_usd") is None
                and event.cost is not None
                and (not time_dependent or priced_time == event_time)):
            cost: dict[str, Any] = {
                key: float(row.get(key) or 0.0)
                for key in ("cost_cached_usd", "cost_uncached_usd", "savings_usd")
            }
            cost["reported"] = False
            if event_index in event_cost_splits:
                cost["_cost_split_usd"] = event_cost_splits[event_index]
        else:
            uncached, cached, writes, output, _reasoning, _total = _event_metrics(row)
            cost = _event_cost(serialized, row, uncached, cached, output, writes)
        # A session-only reported allocation depends on sliced session totals;
        # leave that rare context-dependent fallback uncached.
        if cost.get("pricing_status") != "unpriced" and (
            row.get("reported_cost_usd") is not None or serialized.get("reported_cost_usd") is None
        ):
            row["_priced_cost"] = (PRICING_CATALOG, PRICING_CATALOG.version,
                                   (event_time,) if time_dependent else None, cost)
        timestamp = _event_timestamp(row, local_tz) or fallback
        if timestamp is not None:
            timestamps.append(timestamp)
    if fallback is not None:
        timestamps.append(fallback)
    if timestamps:
        if any(timestamp.fold for timestamp in timestamps):
            serialized["_usage_bounds"] = (
                min(timestamps, key=lambda timestamp: timestamp.astimezone(timezone.utc)),
                max(timestamps, key=lambda timestamp: timestamp.astimezone(timezone.utc)),
            )
        else:
            serialized["_usage_bounds"] = (min(timestamps), max(timestamps))


def _finalize_serialized_events(
    session: UsageSession, serialized: dict[str, Any], event_cost_splits: dict[int, _CostSplit],
) -> None:
    """Memoize event prices, then replace the per-call dicts with compact storage."""
    _memoize_serialized_costs(session, serialized, event_cost_splits)
    rows = serialized.get("usage_events")
    if not rows:
        return
    try:
        serialized["usage_events"] = CompactUsageEvents.pack(
            (
                (row, _event_call_count(row), _event_timing(serialized, row), _event_ttft(serialized, row))
                for row in rows
            ),
            fallback_time=serialized.get("created_at") or serialized.get("start_time"),
        )
    except (OverflowError, TypeError, ValueError):
        # A row outside the packed columns stays a plain dict list.
        pass


def _serialize_extracted_session(session: UsageSession) -> dict[str, Any]:
    """Convert a normalized session into the dashboard's stable JSON shape.

    Provider-reported costs are preserved by the contract. If a source only
    supplies tokens, the shared pricing catalog enriches it here. Unknown
    models remain explicitly unpriced instead of inheriting another model's
    rates.

    Token provenance (estimated vs exact counts) is surfaced separately from
    cost provenance: ``estimated``/``token_source`` describe the token
    counts, while ``cost_source``/``pricing_status`` describe cost.
    """
    cost_split, event_cost_splits = _refresh_estimated_session_cost(session)
    serialized = session.to_legacy_dict(include_events=True)
    if cost_split is not None:
        serialized["_cost_split_usd"] = cost_split
    component_total = int(session.usage.total_input + session.usage.output_tokens)
    reported_total = int(session.usage.total_tokens)
    serialized["total_tokens"] = component_total or reported_total
    if component_total and component_total != reported_total:
        serialized["reported_total_tokens"] = reported_total
    estimated = bool(session.metadata.get("estimated"))
    token_source = str(session.metadata.get("token_source") or ("estimated" if estimated else "reported"))
    serialized["estimated"] = estimated
    serialized["token_source"] = token_source
    partial_cost = (
        session.cost is not None and session.cost.reported_usd is None
        and str(session.tool or session.provider or "").lower() == "codex"
        and any(event.cost is None and event.metadata.get("service_tier") in ("unknown", "ultrafast", "fast", "priority")
                for event in session.events)
    )
    serialized["cost_available"] = session.cost is not None and not partial_cost
    serialized["cost_source"] = "mixed" if partial_cost else session.cost.source if session.cost is not None else "unavailable"
    if session.cost is not None:
        serialized["pricing_status"] = "mixed" if partial_cost else session.cost.source
        _finalize_serialized_events(session, serialized, event_cost_splits)
        return serialized

    if str(session.tool or session.provider or "").lower() == "codex" and any(
        event.metadata.get("service_tier") in ("unknown", "ultrafast", "fast", "priority") and event.cost is None
        for event in session.events
    ):
        serialized["pricing_status"] = "unpriced"
        serialized["cost_cached_usd"] = serialized["cost_uncached_usd"] = 0.0
        serialized["savings_usd"] = serialized["total_cost_usd"] = 0.0
        _finalize_serialized_events(session, serialized, event_cost_splits)
        return serialized

    usage = session.usage
    resolved = calculate_cost_strict(
        session.model,
        usage.uncached_input_tokens,
        usage.cached_input_tokens,
        usage.output_tokens,
        provider=_model_provider(
            str(session.model or ""),
            str(session.provider or session.tool or "") or None,
        ),
        cache_write=usage.cache_write_tokens,
        cache_write_5m=usage.cache_write_5m_tokens,
        cache_write_1h=usage.cache_write_1h_tokens,
        timestamp=session.created_at or session.start_time or session.activity_at,
    )
    serialized["pricing_status"] = resolved["status"]
    serialized["canonical_model"] = resolved.get("canonical_model")
    serialized["cost_cached_usd"] = resolved.get("cost_cached_usd") or 0.0
    serialized["cost_uncached_usd"] = resolved.get("cost_uncached_usd") or 0.0
    serialized["savings_usd"] = resolved.get("savings_usd") or 0.0
    serialized["total_cost_usd"] = serialized["cost_cached_usd"]
    _finalize_serialized_events(session, serialized, event_cost_splits)
    return serialized


def _source_roots(
    codex_dir: str | Path | None,
    agy_dir: str | Path | None,
    claude_dir: str | Path | None,
    source_dirs: Mapping[str, str | Path | None] | None,
    registry: SourceRegistry,
) -> dict[str, str | Path | None]:
    """Merge legacy source-path arguments with provider-neutral overrides."""
    roots: dict[str, str | Path | None] = {
        "codex": codex_dir,
        "antigravity": agy_dir,
        "claude-code": claude_dir,
    }
    for key, value in (source_dirs or {}).items():
        source = registry.lookup(key)
        canonical = source.key if source is not None else key
        roots[normalize_source_key(canonical)] = value
    return roots


def _resolve_usage_sources(tool: str, registry: SourceRegistry) -> tuple[str, tuple[UsageSource, ...]]:
    normalized = normalize_source_key(tool or "all")
    if normalized == "all":
        return normalized, registry.list_sources()
    source = registry.lookup(normalized)
    if source is None:
        supported = ", ".join(("all", *registry.keys()))
        raise ValueError(f"Unsupported tool: {tool!r}. Expected one of: {supported}.")
    return normalize_source_key(source.key), (source,)


_STORE_STATUS_CACHE: OrderedDict[tuple[str, tuple[Any, ...]], dict[str, Any]] = OrderedDict()
_STORE_STATUS_LOCK = RLock()


def _store_file_stats(path: Path) -> tuple[Any, ...]:
    stats = []
    for candidate, wal in ((path, False), (Path(str(path) + "-wal"), True)):
        try:
            stat = candidate.stat()
            # A read-only SQLite connection can create an empty WAL. It has
            # no frames, so opening a reader alone must not change a revision.
            if wal and not stat.st_size:
                stats.append(None)
                continue
            stats.append((
                stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size,
                getattr(stat, "st_birthtime_ns", getattr(stat, "st_birthtime", None)),
            ))
        except FileNotFoundError:
            stats.append(None)
    return tuple(stats)


def _store_signature(
    sources, stats_by_path: dict[Path, tuple[Any, ...]] | None = None,
) -> tuple[Any, ...] | None:
    """Resolve store paths at request time, including writes still in the WAL."""
    from src.usage_store import resolve_db_path

    signatures = []
    if stats_by_path is None:
        stats_by_path = {}
    for source in sources:
        # Arbitrary registered adapters can change without a database write.
        if type(source) is not StoreUsageSource:
            return None
        path = resolve_db_path(source.usage_db_path).resolve()
        try:
            if path not in stats_by_path:
                stats_by_path[path] = _store_file_stats(path)
        except OSError:
            return None
        signatures.append((source, str(path), *stats_by_path[path]))
    return tuple(signatures)


_MonthEntryKey = tuple[str, str]
_SessionEntryKey = tuple[str, str, str]
_MonthCacheState = tuple[tuple[Any, ...], str, dict[_MonthEntryKey, tuple] | None]


class _MonthCacheWrite(NamedTuple):
    sequence: int
    cache: MonthCache
    path: Path
    stats: tuple[Any, ...]
    entries: dict[_MonthEntryKey, _SessionEntry]
    state: _MonthCacheState

    def is_current(self) -> bool:
        try:
            return _store_file_stats(self.path) == self.stats
        except OSError:
            return False

    def discard(self) -> None:
        global _MONTH_CACHE_CHECKED
        with _MONTH_CACHE_WRITE_LOCK:
            if _MONTH_CACHE_CHECKED is self.state:
                # Allow a later rebuild to try again without reloading old disk data.
                _MONTH_CACHE_CHECKED = (self.state[0], self.state[1], None)

    def enqueue(self) -> None:
        if not self.is_current():
            self.discard()
            return
        try:
            _queue_month_cache_write(self)
        except Exception:
            self.discard()
            _LOGGER.exception("Could not schedule a priced month cache write")


@dataclass
class _MonthCachePlan:
    restored: tuple[tuple[Any, ...], _RollingUsage] | None = None
    write: _MonthCacheWrite | None = None
    exact_hit: bool = False


# The write runs after aggregation and never takes the priced-session cache lock.
# One queued replacement is enough even when several bills rebuild during writes.
_MONTH_CACHE_WRITER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="usage-month-cache")
_MONTH_CACHE_WRITE_LOCK = Lock()
_MONTH_CACHE_WRITE_SEQUENCE = count(1)
_MONTH_CACHE_LAST_QUEUED = 0
_MONTH_CACHE_PENDING: _MonthCacheWrite | None = None
_MONTH_CACHE_WRITING = False
# The latest monthly marker set checked against disk or scheduled for publication.
_MONTH_CACHE_CHECKED: _MonthCacheState | None = None
_DEFERRED_MONTH_CACHE_WRITE: ContextVar[list[_MonthCacheWrite] | None] = ContextVar(
    "deferred_month_cache_write", default=None,
)


@contextmanager
def _hold_month_cache_write() -> Iterator[list[_MonthCacheWrite]]:
    """Capture the latest write for a response job to submit after publication."""
    pending: list[_MonthCacheWrite] = []
    token = _DEFERRED_MONTH_CACHE_WRITE.set(pending)
    try:
        yield pending
    finally:
        _DEFERRED_MONTH_CACHE_WRITE.reset(token)
        if pending:
            pending.pop().discard()


def _submit_or_hold_month_cache_write(write: _MonthCacheWrite) -> None:
    pending = _DEFERRED_MONTH_CACHE_WRITE.get()
    if pending is None:
        write.enqueue()
    else:
        if pending:
            pending.pop().discard()
        pending.append(write)


def _write_month_cache() -> None:
    global _MONTH_CACHE_PENDING, _MONTH_CACHE_WRITING
    while True:
        with _MONTH_CACHE_WRITE_LOCK:
            write, _MONTH_CACHE_PENDING = _MONTH_CACHE_PENDING, None
            if write is None:
                _MONTH_CACHE_WRITING = False
                return
        saved = False
        try:
            saved = write.is_current() and write.cache.save(write.entries, is_current=write.is_current)
        except Exception:
            _LOGGER.exception("Could not write the priced month cache")
        if not saved:
            write.discard()


def _queue_month_cache_write(write: _MonthCacheWrite) -> None:
    global _MONTH_CACHE_LAST_QUEUED, _MONTH_CACHE_PENDING, _MONTH_CACHE_WRITING
    with _MONTH_CACHE_WRITE_LOCK:
        if write.sequence <= _MONTH_CACHE_LAST_QUEUED:
            return
        _MONTH_CACHE_LAST_QUEUED = write.sequence
        _MONTH_CACHE_PENDING = write
        if not _MONTH_CACHE_WRITING:
            _MONTH_CACHE_WRITING = True
            try:
                _MONTH_CACHE_WRITER.submit(_write_month_cache)
            except Exception:
                _MONTH_CACHE_PENDING = None
                _MONTH_CACHE_WRITING = False
                raise


def _dashboard_store_status(health: dict[str, Any]) -> dict[str, Any]:
    """Cache provider summaries by database/WAL revision after a live readability probe."""
    if not health["readable"]:
        return {**health, "providers": {}}

    from ..usage_store import read_dashboard_store_health

    path = Path(health["path"])
    try:
        physical_path = path.resolve()
        before = _store_file_stats(physical_path)
    except OSError:
        return read_dashboard_store_health(path)

    key = (str(path.absolute()), before)
    with _STORE_STATUS_LOCK:
        cached = _STORE_STATUS_CACHE.get(key)
        if cached is not None:
            _STORE_STATUS_CACHE.move_to_end(key)
            return deepcopy(cached)

        status = read_dashboard_store_health(path)
        if status["readable"]:
            try:
                stable = path.resolve() == physical_path and _store_file_stats(physical_path) == before
            except OSError:
                stable = False
            if stable:
                _STORE_STATUS_CACHE[key] = deepcopy(status)
                while len(_STORE_STATUS_CACHE) > 4:
                    _STORE_STATUS_CACHE.popitem(last=False)
        return status


class UsageCacheKey(NamedTuple):
    view: tuple[Any, ...]
    store: tuple[Any, ...]
    pricing: tuple[Any, ...]
    minute: int


def usage_cache_key(
    tool: str = "all", time_range: str = "all", start: str | None = None, end: str | None = None,
    *, include_sessions: bool = True, include_window_bounds: bool = True, check_health: bool = True,
) -> UsageCacheKey | None:
    """Identify an HTTP view and the inputs used to compute its response."""
    from ..usage_store import read_store_health, resolve_db_path

    normalized_range = _normalize_time_range(time_range)
    cache_now = datetime.now(timezone.utc)
    dashboard_tz = local_timezone()
    bounds = None
    if normalized_range == "custom":
        start_dt, end_dt = _parse_custom_range(start, end)
        bounds = (start_dt.date(), end_dt.date() if end else None)
    elif normalized_range == "today":
        bounds = (cache_now.astimezone(dashboard_tz).date(), None)
    normalized_tool, sources = _resolve_usage_sources(tool, DEFAULT_SOURCE_REGISTRY)
    health_path = resolve_db_path()
    if check_health and not read_store_health(health_path)["readable"]:
        return None
    try:
        physical_path = health_path.resolve()
        health_stats = _store_file_stats(physical_path)
    except OSError:
        return None
    if health_stats[0] is None:
        return None
    signature = _store_signature(sources, {physical_path: health_stats})
    if signature is None:
        return None
    # Store health describes the whole database even for a filtered response.
    # Keep stale responses isolated by query and representation.
    source_paths = tuple((source, path) for source, path, *_ in signature)
    view = (
        normalized_tool, normalized_range, bounds, timezone_name(dashboard_tz),
        str(health_path), source_paths, include_sessions, include_window_bounds,
    )
    store = (*signature, health_stats)
    # Even all/custom responses include a moving analytics window or a current
    # heatmap. This also handles local midnight and month rollover.
    minute = int(cache_now.timestamp() // 60)
    return UsageCacheKey(view, store, (PRICING_CATALOG, PRICING_CATALOG.version), minute)


def _session_entry_context() -> tuple[Any, ...]:
    # Object identity guards against a replaced catalog, not only a version bump.
    return (id(PRICING_CATALOG), PRICING_CATALOG.version, timezone_name(local_timezone()))


def _session_used_models(session: UsageSession) -> set[tuple[str | None, str]]:
    used_models: set[tuple[str | None, str]] = set()
    tool_or_provider = str(session.provider or session.tool or "") or None
    if session.model:
        used_models.add((_model_provider(str(session.model), tool_or_provider), str(session.model)))
    for event in session.events:
        model = event.model or session.model
        if model:
            used_models.add((_model_provider(str(model), tool_or_provider), str(model)))
    return used_models


def _read_priced_sessions(
    sources,
    roots,
    *,
    incremental: bool = False,
    coverage_start: datetime | None = None,
    achieved_coverage: list[datetime | None] | None = None,
    signature: tuple[Any, ...] | None = None,
    month_plan: _MonthCachePlan | None = None,
) -> list[dict[str, Any]]:
    from src.usage_store import _usage_read_batch

    if incremental:
        with _usage_read_batch():
            sessions = _read_priced_sessions_incremental(
                sources, coverage_start=coverage_start, signature=signature, month_plan=month_plan,
            )
        if sessions is None and signature is not None and _store_signature(sources) != signature:
            # Isolated workers cannot share an SQLite connection. If a write
            # invalidated their results, retry once in a new serial snapshot.
            with _usage_read_batch():
                sessions = _read_priced_sessions_incremental(
                    sources, coverage_start=coverage_start, allow_parallel=False,
                )
        if sessions is not None:
            if achieved_coverage is not None:
                achieved_coverage.append(coverage_start)
            return sessions
    extracted_sessions: list[UsageSession] = []
    # SQLite reads are faster sequentially on the real store (564ms vs 684ms
    # threaded); avoid thread contention and preserve source ordering.
    with _usage_read_batch():
        for source in sources:
            extracted = source.extract_sessions(roots.get(normalize_source_key(source.key)))
            for session in extracted:
                if not isinstance(session, UsageSession):
                    raise TypeError(
                        "Usage sources must return UsageSession instances; "
                        f"received {type(session).__name__}."
                    )
                extracted_sessions.append(session)

    merged_sessions = _merge_usage_sessions(extracted_sessions)
    used_models: set[tuple[str | None, str]] = set()
    for session in [*extracted_sessions, *merged_sessions]:
        used_models.update(_session_used_models(session))
    apply_used_model_rates(used_models)
    if achieved_coverage is not None:
        achieved_coverage.append(None)
    return [_serialize_extracted_session(session) for session in merged_sessions]


def _fetch_stale_sessions(
    source: StoreUsageSource, targets: list[tuple[tuple[str, str, str], str]],
) -> dict[tuple[str, str, str], UsageSession] | None:
    if not targets:
        return {}
    stored_ids = [stored_id for _, stored_id in targets]
    fetched = {session.id: session for session in source.extract_sessions_by_ids(stored_ids)}
    result: dict[tuple[str, str, str], UsageSession] = {}
    for key, _stored_id in targets:
        session = fetched.get(key[2])
        if session is None:
            return None
        result[key] = session
    return result


# Sessions fetched, priced and compacted per pass. Bounds the transient memory of a
# cold load: full sessions are several times larger than their retained form.
_STALE_FETCH_CHUNK = 200
_PARALLEL_MIN_EVENTS = 10_000
_PARALLEL_MIN_CHUNKS = 4
_MAX_PRICING_PASSES = 4


def _restore_month_entries(
    cache: MonthCache,
    candidates: dict[_MonthEntryKey, tuple],
    stale: list[tuple[_SessionEntryKey, str]],
    sources_by_key: dict[_SessionEntryKey, StoreUsageSource],
    ctx: tuple[Any, ...],
    database_identity: tuple[Any, ...],
    store_revision: str,
    read_fingerprints: Callable[[Collection[_MonthEntryKey]], dict[_MonthEntryKey, str]],
) -> dict[_SessionEntryKey, _SessionEntry]:
    from src.usage_store import _read_session_display_fields

    restored = cache.load(candidates, read_fingerprints=read_fingerprints)
    if not restored:
        return {}
    batches: dict[StoreUsageSource, list[tuple[_SessionEntryKey, str]]] = defaultdict(list)
    for key, stored_id in stale:
        if (key[1], key[2]) in restored:
            batches[sources_by_key[key]].append((key, stored_id))
    result: dict[_SessionEntryKey, _SessionEntry] = {}
    for source, keys in batches.items():
        fields = _read_session_display_fields(
            source.store_provider, [stored_id for _, stored_id in keys], db_path=keys[0][0][0],
        )
        for key, stored_id in keys:
            if stored_id not in fields:
                continue
            month_key = (key[1], key[2])
            serialized, used_models, sort_key = restored[month_key]
            title, metadata = fields[stored_id]
            # Match the session serialization order so restored ETags stay stable.
            ordered = {"id": serialized["id"]}
            for field, value in serialized.items():
                ordered[field] = value
                if field == "model":
                    ordered["title"] = title
                elif field == "usage_events" and metadata:
                    ordered["metadata"] = metadata
            serialized = ordered
            result[key] = _SessionEntry(
                candidates[month_key], ctx, serialized, used_models, sort_key, database_identity,
                store_revision, cache.loaded_fingerprints[month_key],
            )
    return result


def _parallel_price_chunks(tasks, context):
    """Price independent stored chunks in isolated interpreters when available."""
    try:
        from concurrent.futures import InterpreterPoolExecutor
        from functools import partial
        from runpy import run_path
        from ._pricing_worker import price_chunk

        catalog_entries = PRICING_CATALOG.models
        if _session_entry_context() != context:
            return None
        workers = min(4, os.cpu_count() or 1, len(tasks))
        if workers < 2:
            return None
        worker_file = str(Path(__file__).with_name("_pricing_worker.py").resolve())
        worker = partial(price_chunk, catalog_entries, context[1], context[2])
        # run_path returns a module dictionary, which cannot cross interpreters.
        # all() consumes it inside the worker and returns a shareable boolean.
        with InterpreterPoolExecutor(
            max_workers=workers, initializer=all,
            initargs=(map(partial(run_path, run_name="_pricing_bootstrap"), (worker_file,)),),
        ) as pool:
            return [row for chunk in pool.map(worker, tasks, buffersize=workers) for row in chunk]
    except Exception:
        # Unsupported Python, worker failure, or a row that cannot be transferred.
        return None


def _read_priced_sessions_incremental(
    sources,
    *,
    coverage_start: datetime | None = None,
    signature: tuple[Any, ...] | None = None,
    month_plan: _MonthCachePlan | None = None,
    allow_parallel: bool = True,
) -> list[dict[str, Any]] | None:
    """Serialize only sessions whose store marker or pricing context changed.

    When ``coverage_start`` is set, only sessions that may contribute on or after
    that instant (with a 1-day DST/timezone safety margin at the store query)
    are fetched, priced, and returned; all-time used models are still applied
    up front and out-of-window entries already in ``_SESSION_ENTRY_CACHE`` are
    preserved. Returns None when the result cannot be keyed safely; the caller
    then runs the full read.
    """
    from src.usage_store import _read_usage_fingerprints

    global _MONTH_CACHE_CHECKED
    if signature is None:
        signature = _store_signature(sources)
    if signature is None:
        return None
    recent_since: tuple[str, str] | None = None
    dashboard_tz = local_timezone()
    if coverage_start is not None:
        # Shift both bounds 1 day earlier as a safety margin for DST transitions
        # and local-vs-UTC calendar boundaries before exact Python slicing.
        try:
            utc_bound = (coverage_start.astimezone(timezone.utc) - timedelta(days=1)).isoformat()
            local_date_bound = (_local_calendar_date(coverage_start, dashboard_tz) - timedelta(days=1)).isoformat()
        except (OverflowError, ValueError):
            # Earliest representable dates (e.g., 0001-01-01) underflow when padded;
            # fall back to an unbounded store read.
            coverage_start = None
        else:
            recent_since = (utc_bound, local_date_bound)

    ctx = _session_entry_context()
    plans: list[tuple[StoreUsageSource, str, list[_SessionEntryKey], list[_SessionEntryKey]]] = []
    merge_keys: set[tuple[str, str]] = set()
    stored_ids: dict[_SessionEntryKey, str] = {}
    markers: dict[_SessionEntryKey, tuple] = {}
    sources_by_key: dict[_SessionEntryKey, StoreUsageSource] = {}
    entries: dict[_SessionEntryKey, _SessionEntry] = {}
    stale: list[tuple[_SessionEntryKey, str]] = []
    identities: dict[str, tuple[Any, ...]] = {}
    revisions: dict[str, str] = {}
    fingerprints: dict[_SessionEntryKey, str | None] = {}
    needs_validation: dict[_SessionEntryKey, _SessionEntry] = {}
    for source, db_path, db_stats, wal_stats in signature:
        if db_stats is None:
            return None
        database_identity = identities[db_path] = (*db_stats[:2], db_stats[-1])
        if db_path not in revisions:
            revisions[db_path] = hashlib.sha256(repr((db_stats, wal_stats)).encode()).hexdigest()
        source_markers = (
            source.extract_session_markers()
            if recent_since is None
            else source.extract_session_markers(recent_since=recent_since)
        )
        if source_markers is None:
            return None
        all_keys: list[_SessionEntryKey] = []
        recent_keys: list[_SessionEntryKey] = []
        for item in source_markers:
            if recent_since is None:
                stored_id, original_id, marker = item  # type: ignore[misc]
                is_recent = True
            else:
                stored_id, original_id, marker, is_recent = item  # type: ignore[misc]
            # Colliding merge keys would make per-session entries disagree with the merged output.
            merge_key = (normalize_source_key(source.session_tool), original_id)
            if merge_key in merge_keys:
                return None
            merge_keys.add(merge_key)
            key = (db_path, source.key, original_id)
            all_keys.append(key)
            if not is_recent:
                continue
            recent_keys.append(key)
            stored_ids[key] = stored_id
            markers[key] = marker
            sources_by_key[key] = source
            entry = _SESSION_ENTRY_CACHE.get(key)
            if (
                entry is not None
                and entry.database_identity == database_identity
                and entry.marker == marker
                and entry.ctx == ctx
            ):
                if entry.store_revision == revisions[db_path]:
                    entries[key] = entry
                    fingerprints[key] = entry.usage_fingerprint
                elif entry.usage_fingerprint is not None:
                    needs_validation[key] = entry
                else:
                    stale.append((key, stored_id))
            else:
                stale.append((key, stored_id))
        plans.append((source, db_path, all_keys, recent_keys))

    def read_fingerprints(keys: Iterable[_SessionEntryKey]) -> None:
        batches: dict[StoreUsageSource, list[_SessionEntryKey]] = defaultdict(list)
        for key in keys:
            if key not in fingerprints:
                batches[sources_by_key[key]].append(key)
        for source, targets in batches.items():
            current = _read_usage_fingerprints(
                source.store_provider, [stored_ids[key] for key in targets], db_path=targets[0][0],
            ) or {}
            for key in targets:
                fingerprints[key] = current.get(stored_ids[key])

    # A SQLite UPDATE can preserve the normal writer marker. Reuse entries
    # from an older database revision only after checking their source values.
    read_fingerprints(needs_validation)
    for key, entry in needs_validation.items():
        if fingerprints[key] == entry.usage_fingerprint:
            entries[key] = entry._replace(store_revision=revisions[key[0]])
        else:
            stale.append((key, stored_ids[key]))

    # Cached entries priced the models they hold; apply those rates up front.
    apply_used_model_rates({model for entry in entries.values() for model in entry.used_models})

    all_models_loaded = False
    if (
        coverage_start is not None
        or len(stale) > _STALE_FETCH_CHUNK
        or len({id(sources_by_key[key]) for key, _ in stale}) > 1
    ):
        # On bounded reads, out-of-window sessions are not
        # fetched, so apply all-time model rates up front to finalize the catalog.
        all_models_loaded = True
        for source in sources:
            models = source.extract_used_models()
            if models is None:
                all_models_loaded = False
            if models:
                provider = str(source.provider or source.session_tool or "") or None
                apply_used_model_rates({(_model_provider(model, provider), model) for model in models})

    month_path = next(iter(identities)) if month_plan is not None and recent_since and len(identities) == 1 else None
    month_cache = None
    month_markers: dict[_MonthEntryKey, tuple] = {}
    disk_matches = False
    restored = {}
    restore_ctx = ctx
    if month_path is not None:
        restore_ctx = _session_entry_context()
        store_revision = revisions[month_path]
        month_markers = {(key[1], key[2]): marker for key, marker in markers.items()}
        restart_key = (month_path, identities[month_path], restore_ctx)
        checked = _MONTH_CACHE_CHECKED
        if checked is None or checked[0] != restart_key:
            month_cache = MonthCache(
                Path(month_path), PRICING_CATALOG, restore_ctx[1], dashboard_tz, store_revision=store_revision,
            )

            def read_month_fingerprints(
                candidates: Collection[_MonthEntryKey], path: str = month_path,
            ) -> dict[_MonthEntryKey, str]:
                read_fingerprints((path, *key) for key in candidates)
                return {
                    key: fingerprint for key in candidates
                    if (fingerprint := fingerprints[(path, *key)]) is not None
                }

            restored = _restore_month_entries(
                month_cache, month_markers, stale, sources_by_key, restore_ctx, identities[month_path],
                store_revision, read_month_fingerprints,
            )
            disk_matches = month_cache.matches_loaded_candidates
            if restored:
                entries.update(restored)
                fingerprints.update((key, entry.usage_fingerprint) for key, entry in restored.items())
                stale = [(key, stored_id) for key, stored_id in stale if key not in restored]

    # Entries reused by revision must match the transaction pinned by
    # the first marker query. Subsequent serial reads share that transaction.
    if entries and _store_signature(sources) != signature:
        return None

    def price_chunk(source: StoreUsageSource, chunk: list[tuple[_SessionEntryKey, str]]) -> bool:
        fetched = _fetch_stale_sessions(source, chunk)
        if fetched is None:
            return False
        read_fingerprints(fetched)
        sort_keys = {key: session_sort_key(session) for key, session in fetched.items()}
        # Identity for unique merge keys, so this only materializes reported-call events.
        _merge_usage_sessions(list(fetched.values()))
        chunk_models: set[tuple[str | None, str]] = set()
        for session in fetched.values():
            chunk_models.update(_session_used_models(session))
        apply_used_model_rates(chunk_models)
        chunk_ctx = _session_entry_context()
        for key, session in fetched.items():
            entries[key] = _SessionEntry(
                markers[key], chunk_ctx, _serialize_extracted_session(session),
                frozenset(_session_used_models(session)), sort_keys[key], identities[key[0]],
                revisions[key[0]], fingerprints[key],
            )
        return True

    def price_all(pending: list[tuple[_SessionEntryKey, str]]) -> bool:
        by_source: dict[int, tuple[StoreUsageSource, list[tuple[_SessionEntryKey, str]]]] = {}
        for item in pending:
            source = sources_by_key[item[0]]
            by_source.setdefault(id(source), (source, []))[1].append(item)
        tasks = []
        for source, targets in by_source.values():
            for offset in range(0, len(targets), _STALE_FETCH_CHUNK):
                chunk = targets[offset:offset + _STALE_FETCH_CHUNK]
                pinned = StoreUsageSource(
                    key=source.key, store_provider=source.store_provider,
                    session_tool=source.session_tool, session_provider=source.provider,
                    aliases=source.aliases, usage_db_path=chunk[0][0][0],
                )
                tasks.append((source, pinned, chunk))
        context = _session_entry_context()
        rows = None
        if (allow_parallel and all_models_loaded and len(tasks) >= _PARALLEL_MIN_CHUNKS
                and all(source in _BUILTIN_STORE_SOURCES for source, _, _ in tasks)
                and sum(markers[key][1] for key, _ in pending) >= _PARALLEL_MIN_EVENTS):
            rows = _parallel_price_chunks([(pinned, chunk) for _, pinned, chunk in tasks], context)
        if rows is not None and _store_signature(sources) != signature:
            return False
        if rows is not None and _session_entry_context() == context:
            apply_used_model_rates({model for _, _, used, _, _ in rows for model in used})
            if _session_entry_context() == context:
                for key, serialized, used, sort_key, fingerprint in rows:
                    events = serialized.get("usage_events")
                    if isinstance(events, CompactUsageEvents):
                        events._pricing_catalog = PRICING_CATALOG
                    entries[key] = _SessionEntry(
                        markers[key], context, serialized, used, sort_key, identities[key[0]],
                        revisions[key[0]], fingerprint,
                    )
                    fingerprints[key] = fingerprint
                return True
        for source, _, chunk in tasks:
            if not price_chunk(source, chunk):
                return False
        return True

    if not price_all(stale):
        return None
    # Applying rates bumps the catalog, which prices earlier chunks and cached
    # entries under a superseded context; price those again until it settles.
    ctx_applied = _session_entry_context()
    for _ in range(_MAX_PRICING_PASSES):
        outdated = [(key, stored_ids[key]) for key, entry in entries.items() if entry.ctx != ctx_applied]
        if not outdated:
            break
        for key, _stored_id in outdated:
            del entries[key]
        if not price_all(outdated):
            return None
        ctx_applied = _session_entry_context()
    else:
        # The last allowed pass was never checked at the top of an iteration.
        if any(entry.ctx != ctx_applied for entry in entries.values()):
            return None

    stable_store = _store_signature(sources) == signature
    if stable_store and _session_entry_context() == ctx_applied:
        for source, db_path, all_keys, _recent_keys in plans:
            prefix = (db_path, source.key)
            valid_keys = set(all_keys)
            for cached_key in [
                item for item in _SESSION_ENTRY_CACHE
                if item[:2] == prefix and (
                    item not in valid_keys or _SESSION_ENTRY_CACHE[item].database_identity != identities[db_path]
                )
            ]:
                del _SESSION_ENTRY_CACHE[cached_key]
        _SESSION_ENTRY_CACHE.update(entries)
        if month_path is not None and month_plan is not None:
            state = ((month_path, identities[month_path], ctx_applied), revisions[month_path], month_markers)
            with _MONTH_CACHE_WRITE_LOCK:
                changed = state != _MONTH_CACHE_CHECKED
                if changed:
                    _MONTH_CACHE_CHECKED = state
            if changed:
                if month_cache is None or restore_ctx != ctx_applied:
                    month_cache = MonthCache(
                        Path(month_path), PRICING_CATALOG, ctx_applied[1], dashboard_tz,
                        store_revision=revisions[month_path],
                    )
                    disk_matches = False
                if disk_matches and len(restored) == len(month_markers):
                    history = _decode_month_history(month_cache.history, dashboard_tz)
                    if history is not None:
                        month_plan.restored = (ctx_applied, history)
                    month_plan.exact_hit = month_cache.matches_store_revision
                # Prepare a replacement even on a full priced hit. Current
                # window validation may still reject the saved aggregate.
                month_plan.write = _MonthCacheWrite(
                    next(_MONTH_CACHE_WRITE_SEQUENCE), month_cache, Path(month_path), signature[0][2:],
                    {(key[1], key[2]): entry for key, entry in entries.items()}, state,
                )

    result: list[dict[str, Any]] = []
    for _source, _db_path, _all_keys, recent_keys in plans:
        for key in sorted(recent_keys, key=lambda item: entries[item].sort_key, reverse=True):
            result.append(entries[key].serialized)
    return result


def _discard_superseded_snapshots(key: tuple[Any, ...]) -> None:
    """Evict snapshots of replaced store or pricing revisions across views."""
    revisions = {path: stats for _, path, *stats in key[0]}
    sources = {source: path for source, path, *_ in key[0]}
    revision_meta = key[1:4]
    for cached in tuple(_SESSION_CACHE):
        if cached[1:4] != revision_meta or any(
            (path in revisions and revisions[path] != stats)
            or (source in sources and sources[source] != path)
            for source, path, *stats in cached[0]
        ):
            del _SESSION_CACHE[cached]


def _find_matching_snapshot(
    revision: tuple[Any, ...],
    coverage_start: datetime | None,
) -> tuple[tuple[Any, ...], _PricedSessions] | None:
    """Return an exact or wider-coverage snapshot for ``revision``, preferring complete."""
    exact_key = (*revision, coverage_start)
    snapshot = _SESSION_CACHE.get(exact_key)
    if snapshot is not None:
        return exact_key, snapshot
    if coverage_start is None:
        return None
    best_key: tuple[Any, ...] | None = None
    best_snapshot: _PricedSessions | None = None
    for cached_key, cached_snapshot in _SESSION_CACHE.items():
        if cached_key[:4] != revision:
            continue
        cached_coverage = cached_snapshot.coverage_start
        if cached_coverage is None:
            return cached_key, cached_snapshot
        if cached_coverage <= coverage_start:
            best_key = cached_key
            best_snapshot = cached_snapshot
    if best_key is not None and best_snapshot is not None:
        return best_key, best_snapshot
    return None


def _inherit_month_history(snapshot: _PricedSessions, revision: tuple[Any, ...]) -> None:
    """Seed a wider bounded snapshot with completed month histories from the same revision."""
    coverage = snapshot.coverage_start
    if coverage is None:
        # An unbounded result may have used the fallback read and merge path.
        return
    for donor_key, donor in reversed(_SESSION_CACHE.items()):
        donor_coverage = donor.coverage_start
        if donor_key[:4] != revision or donor_coverage is None or donor_coverage <= coverage:
            continue
        # The session cache lock is already held. A history build in flight
        # should not block the cache for other requests.
        if not donor.history_lock.acquire(blocking=False):
            continue
        try:
            if snapshot.heatmap is None and donor.heatmap is not None:
                heatmap_start = donor.heatmap[1] - timedelta(days=29)
                heatmap_cutoff = datetime(
                    heatmap_start.year, heatmap_start.month, heatmap_start.day, tzinfo=local_timezone(),
                )
                if donor_coverage <= heatmap_cutoff:
                    snapshot.heatmap = donor.heatmap
            for key, cached in reversed(donor.rolling_ranges.items()):
                if key[1] == "month" and cached.membership.start >= donor_coverage:
                    snapshot.rolling_ranges.setdefault(key, cached)
                    if len(snapshot.rolling_ranges) == _ROLLING_RANGE_CACHE_LIMIT:
                        return
        finally:
            donor.history_lock.release()


def _read_cached_priced_sessions(
    sources,
    roots,
    *,
    store_readable: bool,
    coverage_start: datetime | None = None,
    month_plan: _MonthCachePlan | None = None,
) -> tuple[list[dict[str, Any]], _PricedSessions | None]:
    if not _BOUNDED_READS:
        coverage_start = None
    if not store_readable:
        return _read_priced_sessions(sources, roots), None

    with _SESSION_CACHE_LOCK:
        signature = _store_signature(sources)
        if signature is not None:
            tz_name = timezone_name(local_timezone())
            revision = (signature, PRICING_CATALOG, PRICING_CATALOG.version, tz_name)
            matched = _find_matching_snapshot(revision, coverage_start)
            if matched is not None:
                matched_key, snapshot = matched
                _SESSION_CACHE.move_to_end(matched_key)
                return snapshot.sessions, snapshot

            key = (*revision, coverage_start)
            _discard_superseded_snapshots(key)
            achieved: list[datetime | None] = []
            sessions = _read_priced_sessions(
                sources,
                roots,
                incremental=True,
                coverage_start=coverage_start,
                achieved_coverage=achieved,
                signature=signature,
                month_plan=month_plan,
            )
            actual_coverage = achieved[0] if achieved else None
            snapshot = None
            # Discovery can update pricing. Cache under the resulting revision
            # only if the database stayed at the starting revision.
            if _store_signature(sources) == signature:
                key = (signature, PRICING_CATALOG, PRICING_CATALOG.version, tz_name, actual_coverage)
                _discard_superseded_snapshots(key)
                snapshot = _PricedSessions(sessions, coverage_start=actual_coverage)
                if month_plan is not None and month_plan.restored is not None:
                    context, restored = month_plan.restored
                    if context == (id(key[1]), key[2], key[3]):
                        snapshot.restart_month = restored
                _inherit_month_history(snapshot, key[:4])
                _SESSION_CACHE[key] = snapshot
                if len(_SESSION_CACHE) > _SESSION_CACHE_LIMIT:
                    _SESSION_CACHE.popitem(last=False)
            return sessions, snapshot

    return _read_priced_sessions(sources, roots), None


def _required_coverage_start(
    normalized: str,
    now: datetime | None,
    start: str | None = None,
    end: str | None = None,
    defer: Iterable[str] = (),
) -> datetime | None:
    """Earliest timestamp needed to answer a range, or None for complete reads."""
    if not _BOUNDED_READS or normalized == "all":
        return None
    current_now = _resolve_now(now)
    cutoff, _ = _time_range_cutoff(normalized, current_now, start, end)
    if cutoff is None:
        return None
    effective_defer = (
        frozenset()
        if normalized == "all" or (normalized == "custom" and start and end)
        else _normalize_defer(defer)
    )
    candidates = [cutoff]
    if "comparison" not in effective_defer:
        prev_start, _ = _previous_time_bounds(normalized, current_now, start, end)
        if prev_start is not None:
            candidates.append(prev_start)
    if "heatmap" not in effective_defer:
        heatmap_tz = local_timezone()
        heatmap_start_day = current_now.date() - timedelta(days=29)
        candidates.append(
            datetime(
                heatmap_start_day.year,
                heatmap_start_day.month,
                heatmap_start_day.day,
                tzinfo=heatmap_tz,
            )
        )
    return min(candidates)


def _month_bill(
    sessions: list[dict[str, Any]], snapshot: _PricedSessions | None, current: datetime,
) -> dict[str, Any]:
    cutoff, current = _time_range_cutoff("month", current)
    assert cutoff is not None

    def build() -> tuple[_WindowMembership, dict[str, Any]]:
        membership = _WindowMembership(cutoff, current)
        models: set[tuple[str, str | None, str]] = set()
        selected = _filter_sessions_between(
            sessions, cutoff, current, membership=membership, unreported_models=models,
        )
        if snapshot is not None:
            snapshot.session_window = (
                ("all", "month", None, None, timezone_name(current.tzinfo)), membership,
                [_strip_usage_events(session) for session in selected],
            )
        selected.sort(key=_session_response_sort_key, reverse=True)
        unpriced: set[tuple[str, str]] = set()
        for raw_model, provider_hint, tool_value in models:
            provider = _model_provider(raw_model, provider_hint)
            result = PRICING_CATALOG.resolve(raw_model, provider)
            if result.status != "known":
                model = result.canonical_model or _canonical_model_name(raw_model)
                unpriced.add((provider or tool_value or "unknown", model))
        summary, cost_split = _summarize_sessions(selected, [model for _provider, model in unpriced])
        summary["cost_split_usd"] = dict(zip(_COST_SPLIT_KEYS, cost_split))
        return membership, summary

    if snapshot is None:
        _, summary = build()
    else:
        with snapshot.history_lock:
            cached = snapshot.month_bill
            if cached is None or cached[0].start != cutoff or not cached[0].matches(cutoff, current):
                cached = snapshot.month_bill = build()
            summary = deepcopy(cached[1])
    current_cost = round(float(summary["cost_cached_usd"] or 0.0), 6)
    period_days = _filter_period_days(cutoff, current, [])
    return {
        "view": "bill", "tool": "all", "time_range": "month", "timezone": timezone_name(current.tzinfo),
        "summary": summary,
        "analytics": {
            "monthly_projection_usd": _projected_cost(current_cost, period_days, float(monthrange(current.year, current.month)[1])),
            "projected_30d_usd": _projected_30d_cost(current_cost, period_days),
            "projection_basis": "current_month_run_rate",
        },
    }


def get_tool_usage(
    tool: str = "all",
    codex_dir: str | Path | None = None,
    agy_dir: str | Path | None = None,
    time_range: str = "all",
    *,
    claude_dir: str | Path | None = None,
    source_dirs: Mapping[str, str | Path | None] | None = None,
    registry: SourceRegistry | None = None,
    start: str | None = None,
    end: str | None = None,
    include_sessions: bool = True,
    include_cost_breakdown: bool = False,
    defer: Iterable[str] = (),
    now: datetime | None = None,
    _bill_only: bool = False,
) -> dict[str, Any]:
    """Extract and aggregate usage through registered provider adapters.

    ``codex_dir`` and ``agy_dir`` remain for API compatibility. New providers
    receive paths through ``source_dirs`` and require no aggregator branches.
    ``time_range=custom`` requires a local-calendar ``start`` date
    (YYYY-MM-DD); the optional ``end`` date is inclusive and defaults to the
    current instant in the dashboard timezone.
    Set ``include_sessions=False`` to return per-tool costs in place of session
    rows while keeping the full analytics.
    Set ``include_cost_breakdown=True`` to include attributable cost by token type.
    Set ``defer`` to any subset of ``("heatmap", "comparison", "session_groups")``
    to omit those sections on bounded ranges. Deferral is ignored for ``all``
    and closed ``custom`` ranges.
    """
    from ..usage_store import read_store_health

    time_range_normalized = _normalize_time_range(time_range)
    normalized_defer = _normalize_defer(defer)
    if time_range_normalized == "all" or (time_range_normalized == "custom" and start and end):
        normalized_defer = frozenset()
    current_now = _resolve_now(now)
    if time_range_normalized == "custom":
        # Validate early so callers get a 400 before expensive parsing.
        _parse_custom_range(start, end, now=current_now, local_tz=current_now.tzinfo)
    active_registry = registry or DEFAULT_SOURCE_REGISTRY
    result_tool, sources = _resolve_usage_sources(tool, active_registry)
    roots = _source_roots(codex_dir, agy_dir, claude_dir, source_dirs, active_registry)
    health = read_store_health()
    coverage_start = _required_coverage_start(
        time_range_normalized, current_now, start, end, normalized_defer,
    )
    month_plan = None
    if (
        coverage_start is not None
        and result_tool == "all"
        and time_range_normalized == "month"
        and start is None
        and end is None
        and not include_sessions
        and include_cost_breakdown
        and {"comparison", "heatmap"} <= normalized_defer
        and len(sources) == len(_BUILTIN_STORE_SOURCES)
        and all(source in _BUILTIN_STORE_SOURCES for source in sources)
    ):
        month_plan = _MonthCachePlan()
    sessions, snapshot = _read_cached_priced_sessions(
        sources, roots, store_readable=health["readable"], coverage_start=coverage_start,
        month_plan=month_plan,
    )
    month_write = month_plan.write if month_plan is not None else None

    try:
        if _bill_only:
            result = _month_bill(sessions, snapshot, current_now)
        else:
            result = _filter_usage_data(
                {"tool": result_tool, "sessions": sessions},
                time_range_normalized,
                now=current_now,
                start=start,
                end=end,
                snapshot=snapshot,
                include_sessions=include_sessions,
                include_cost_breakdown=include_cost_breakdown,
                defer=normalized_defer,
            )
        result["store"] = _dashboard_store_status(health)
    except BaseException:
        if month_write is not None:
            month_write.discard()
        raise
    if month_write is not None:
        if _bill_only and month_plan.exact_hit:
            return result
        if snapshot is not None:
            with snapshot.history_lock:
                rolling = snapshot.rolling_ranges.get(_MONTH_HISTORY_KEY)
                if rolling is not None:
                    if (
                        month_plan.restored is not None
                        and rolling is month_plan.restored[1]
                        and month_write.cache.matches_store_revision
                    ):
                        return result
                    month_write.cache.history = _encode_month_history(rolling)
        _submit_or_hold_month_cache_write(month_write)
    return result


def get_tool_sessions(
    tool: str = "all",
    *,
    time_range: str = "30d",
    start: str | None = None,
    end: str | None = None,
    q: str = "",
    offset: int = 0,
    limit: int = 100,
    grouped: bool = False,
    include_children: bool = False,
) -> dict[str, Any]:
    """Return a page of matching sessions and the total before pagination."""
    from ..usage_store import read_store_health

    normalized = _normalize_time_range(time_range)
    current_now = _resolve_now()
    if normalized == "custom":
        _parse_custom_range(start, end, now=current_now, local_tz=current_now.tzinfo)
    if offset < 0 or limit < 0:
        raise ValueError("Session offset and limit must be non-negative.")

    cutoff, current = _time_range_cutoff(normalized, current_now, start, end)
    coverage_start = cutoff if _BOUNDED_READS and normalized != "all" else None

    result_tool, sources = _resolve_usage_sources(tool, DEFAULT_SOURCE_REGISTRY)
    sessions, snapshot = _read_cached_priced_sessions(
        sources, {}, store_readable=read_store_health()["readable"], coverage_start=coverage_start,
    )
    if not grouped and q.strip():
        from .session_groups import matches_session_words

        words = q.casefold().split()
        sessions = [session for session in sessions if matches_session_words(session, words)]
    if grouped and snapshot is not None and cutoff is not None:
        key = (result_tool, normalized, start, end, timezone_name(current.tzinfo))
        with snapshot.history_lock:
            cached = snapshot.session_window
            if cached is None or cached[0] != key or not (
                (normalized != "month" or cached[1].start == cutoff)
                and cached[1].matches(cutoff, current)
            ):
                membership = _WindowMembership(cutoff, current)
                selected = _filter_sessions_between(sessions, cutoff, current, membership=membership)
                selected = [_strip_usage_events(session) for session in selected]
                cached = snapshot.session_window = (key, membership, selected)
            selected = cached[2]
    else:
        selected = _filter_sessions(sessions, normalized, now=current_now, start=start, end=end)
    if grouped:
        from ..usage_store import read_session_identities
        from .session_groups import group_sessions
        from .session_lineage import read_session_parents

        selected = group_sessions(
            selected, read_session_parents(), read_session_identities, query=q, include_children=include_children,
        )
    else:
        selected.sort(key=_session_response_sort_key, reverse=True)
    return {
        "tool": result_tool,
        "time_range": normalized,
        "timezone": timezone_name(local_timezone()),
        "sessions": [deepcopy(_strip_usage_events(session)) for session in selected[offset:offset + limit]],
        "total": len(selected),
        "offset": offset,
        "limit": limit,
    }
