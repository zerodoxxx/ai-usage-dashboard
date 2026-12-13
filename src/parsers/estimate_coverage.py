"""Estimated token coverage metrics for filtered serialized sessions."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from .compact_events import CompactUsageEvents


def _as_int(value: Any) -> int:
    """Convert a metric value to a non-negative integer."""
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def _resolve_provenance(mapping: Mapping[str, Any], *, fallback: str | None = None) -> str:
    """Resolve token provenance ('estimated', 'reported', or 'unknown').

    Only inspects token provenance fields (``token_source`` and ``estimated``
    at the top level or inside ``metadata``). Cost fields such as
    ``cost_source`` or ``pricing_status`` are intentionally ignored so cost
    estimates are never conflated with token estimates.
    """
    metadata = mapping.get("metadata")
    meta = metadata if isinstance(metadata, Mapping) else {}

    raw_source = mapping.get("token_source")
    if raw_source is None or str(raw_source).strip() == "":
        raw_source = meta.get("token_source")
    source = str(raw_source).strip().lower() if raw_source is not None else ""
    if source in {"estimated", "reported"}:
        return source
    if source:
        # 'mixed', 'unknown', 'unavailable', or unrecognized values cannot be
        # attributed to estimated or reported at this level.
        return "unknown"

    raw_estimated = mapping.get("estimated")
    if raw_estimated is None:
        raw_estimated = meta.get("estimated")
    if isinstance(raw_estimated, bool):
        return "estimated" if raw_estimated else "reported"

    return fallback if fallback is not None else "unknown"


def _event_total_tokens(event: Mapping[str, Any]) -> int:
    """Read component-derived total tokens for one event without double counting."""
    input_tokens = _as_int(event.get("input_tokens"))
    if input_tokens == 0:
        input_tokens = (
            _as_int(event.get("uncached_input_tokens") or event.get("uncached_input"))
            + _as_int(event.get("cached_input_tokens") or event.get("cached_input"))
        )
    cache_write = _as_int(
        event.get("cache_write_tokens")
        or event.get("cache_creation_tokens")
        or event.get("cache_write_input_tokens")
    )
    output = _as_int(event.get("output_tokens") or event.get("output"))
    reported_total = _as_int(event.get("total_tokens"))
    component_total = input_tokens + cache_write + output
    return component_total or reported_total


def _session_total_tokens(session: Mapping[str, Any]) -> int:
    """Read total tokens for one session without double counting."""
    total = _as_int(session.get("total_tokens"))
    if total > 0:
        return total
    total_input = _as_int(session.get("total_input") or session.get("input_tokens"))
    if total_input == 0:
        total_input = (
            _as_int(session.get("uncached_input") or session.get("uncached_input_tokens"))
            + _as_int(session.get("cached_input") or session.get("cached_input_tokens"))
            + _as_int(session.get("cache_write") or session.get("cache_write_tokens"))
        )
    output = _as_int(session.get("output") or session.get("output_tokens"))
    return total_input + output


def build_estimate_coverage(sessions: Iterable[Mapping[str, Any]] | None) -> dict[str, Any]:
    """Quantify estimated token share across filtered serialized session dicts.

    Uses per-event token provenance when ``usage_events`` are present and falls
    back to session-level provenance for eventless sessions, events without
    per-event provenance, or any residual session tokens not covered by events.
    """
    estimated_tokens = 0
    unknown_tokens = 0
    total_tokens = 0

    for session in sessions or ():
        if not isinstance(session, Mapping):
            continue
        session_provenance = _resolve_provenance(session)
        session_total = _session_total_tokens(session)

        raw_events = session.get("usage_events")
        if isinstance(raw_events, CompactUsageEvents):
            event_sum, estimated, unknown = raw_events._coverage_totals(session_provenance)
            estimated_tokens += estimated
            unknown_tokens += unknown
        else:
            event_sum = 0
            if isinstance(raw_events, Sequence) and not isinstance(raw_events, (str, bytes, bytearray)):
                for event in raw_events:
                    if not isinstance(event, Mapping):
                        continue
                    tokens = _event_total_tokens(event)
                    event_sum += tokens
                    provenance = _resolve_provenance(event, fallback=session_provenance)
                    if provenance == "estimated":
                        estimated_tokens += tokens
                    elif provenance == "unknown":
                        unknown_tokens += tokens

        residual = max(0, session_total - event_sum)
        if residual:
            if session_provenance == "estimated":
                estimated_tokens += residual
            elif session_provenance == "unknown":
                unknown_tokens += residual
        total_tokens += max(session_total, event_sum)

    estimated_pct = round(estimated_tokens / total_tokens * 100.0, 2) if total_tokens > 0 else None
    return {
        "estimated_tokens": estimated_tokens,
        "total_tokens": total_tokens,
        "estimated_pct": estimated_pct,
        "unknown_tokens": unknown_tokens,
    }
