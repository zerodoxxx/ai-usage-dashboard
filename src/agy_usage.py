"""Builders for snapshots backed by recorded Antigravity token counts."""
from __future__ import annotations

import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

if TYPE_CHECKING:
    from src.agy_conversation_usage import AgyCall
    from src.parsers.contracts import CostEstimate, TokenUsage, UsageEvent, UsageSession

ANTIGRAVITY_DATA_DIR_NAMES = (
    "antigravity-cli",
    "antigravity",
    "antigravity-ide",
    "antigravity-acp",
)


def source_file_time(path: Path | None) -> datetime | None:
    """Return a source file's modification time in UTC, or ``None`` when unavailable."""
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc) if path else None
    except (OSError, OverflowError, ValueError):
        return None


def estimate_cost(
    model: str,
    usage: TokenUsage,
    timestamp: datetime | str | None,
    provider: str = "antigravity",
) -> CostEstimate | None:
    from src.parsers.contracts import CostEstimate
    from src.pricing import apply_used_model_rates, calculate_cost_strict, load_local_pricing

    load_local_pricing()
    apply_used_model_rates([(provider, model)])
    result = calculate_cost_strict(
        model,
        usage.uncached_input_tokens,
        usage.cached_input_tokens,
        usage.output_tokens,
        provider=provider,
        cache_write=usage.cache_write_tokens,
        cache_write_5m=usage.cache_write_5m_tokens,
        cache_write_1h=usage.cache_write_1h_tokens,
        timestamp=timestamp,
    )
    if result["cost_cached_usd"] is None:
        return None
    return CostEstimate(
        cached_usd=result["cost_cached_usd"],
        uncached_usd=result["cost_uncached_usd"],
        savings_usd=result["savings_usd"],
        source="estimated",
    )


def model_provider(model: str) -> str:
    from src.parsers.aggregator import _model_provider as provider_for_model

    return provider_for_model(model, "antigravity") or "antigravity"


def build_recorded_event(
    session_id: str,
    step_index: int,
    timestamp: datetime | str | None,
    model: str,
    uncached_input: int,
    cache_read: int,
    output: int,
    reasoning: int,
    *,
    duration_seconds: float | None = None,
    ttft_seconds: float | None = None,
) -> UsageEvent:
    """Build one recorded Antigravity model call."""
    from src.parsers.contracts import TokenUsage, UsageEvent

    usage = TokenUsage(
        input_tokens=uncached_input + cache_read,
        cached_input_tokens=cache_read,
        output_tokens=output,
        reasoning_output_tokens=reasoning,
        total_tokens=uncached_input + cache_read + output,
        cache_write_tokens=0,
    )
    metadata = {}
    if duration_seconds is not None:
        metadata = {
            "tps_duration_seconds": duration_seconds,
            "tps_output_tokens": output,
            "tps_trustworthy": True,
        }
    if ttft_seconds is not None:
        metadata["ttft_seconds"] = ttft_seconds
        metadata["ttft_kind"] = "recorded"
    return UsageEvent(
        timestamp=timestamp,
        model=model,
        usage=usage,
        cost=estimate_cost(model, usage, timestamp, model_provider(model)),
        event_id=f"{session_id}:call:{step_index}",
        metadata=metadata,
    )


def build_recorded_snapshot(
    session_id: str,
    title: str,
    events: list[UsageEvent],
    origin: str,
    fallback_time: datetime | None = None,
) -> UsageSession:
    """Assemble a reported Antigravity snapshot from model-call events."""
    from src.parsers.contracts import CostEstimate, TokenUsage, UsageSession

    usage = TokenUsage(**{
        key: sum(getattr(event.usage, key) for event in events)
        for key in (
            "input_tokens", "cached_input_tokens", "output_tokens",
            "reasoning_output_tokens", "total_tokens",
        )
    })
    models = {event.model for event in events}
    stamps = [event.timestamp for event in events if event.timestamp is not None]
    first_time, last_time = (min(stamps), max(stamps)) if stamps else (fallback_time, fallback_time)
    priced = [event.cost for event in events if event.cost is not None]
    if priced:
        reported = [item.reported_usd for item in priced if item.reported_usd is not None]
        all_reported = len(reported) == len(events)
        has_reported = bool(reported)
        total_cost: CostEstimate | None = CostEstimate(
            cached_usd=sum((item.cached_usd for item in priced), Decimal("0")),
            uncached_usd=sum((item.uncached_usd for item in priced), Decimal("0")),
            savings_usd=sum((item.savings_usd for item in priced), Decimal("0")),
            reported_usd=sum(reported, Decimal("0")) if all_reported else None,
            currency=priced[0].currency,
            source="reported" if all_reported else "mixed" if has_reported else "estimated",
        )
    else:
        total_cost = None
    return UsageSession(
        id=session_id,
        tool="antigravity",
        provider="antigravity",
        model=next(iter(models)) if len(models) == 1 else "mixed",
        title=title,
        created_at=first_time,
        start_time=first_time,
        end_time=last_time,
        activity_at=last_time,
        usage=usage,
        events=events,
        cost=total_cost,
        call_count=len(events),
        metadata={"estimated": False, "token_source": "reported", "token_origin": origin},
    )


def build_recorded_session(
    session_id: str,
    calls: list[AgyCall],
    *,
    title: str | None = None,
    fallback_model: str = "Gemini 3.8 Flash",
    fallback_time: datetime | None = None,
) -> UsageSession:
    """Create a native-ID snapshot from recorded per-call usage."""
    modeled = Counter(call.model for call in calls if call.model)
    default_model = modeled.most_common(1)[0][0] if modeled else fallback_model
    events = [
        build_recorded_event(
            session_id,
            call.step_index,
            call.timestamp,
            call.model or default_model,
            call.uncached_input,
            call.cache_read,
            call.output,
            call.reasoning,
            duration_seconds=call.duration_seconds if call.model is not None else None,
            ttft_seconds=call.ttft_seconds if call.model is not None else None,
        )
        for call in calls
    ]
    return build_recorded_snapshot(
        session_id,
        title or f"Session {session_id[:8]}",
        events,
        "agy-conversation-db",
        fallback_time,
    )


def read_session_titles(summaries_db: Path, session_id: str | None = None) -> dict[str, str] | None:
    """Read display titles in one connection, or return None if the read failed."""
    try:
        if not summaries_db.is_file():
            return {}
        # Not immutable=1: that ignores agy's locks and can read a file mid-write.
        uri = f"file:{quote(str(summaries_db.resolve()), safe='/')}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as connection:
            sql = "SELECT conversation_id, title, substr(preview, 1, 100) FROM conversation_summaries"
            parameters = ()
            if session_id is not None:
                sql += " WHERE conversation_id = ?"
                parameters = (session_id,)
            return {
                str(identifier): str(title or preview)
                for identifier, title, preview in connection.execute(sql, parameters)
                if title or preview
            }
    except (OSError, sqlite3.Error):
        return None


def read_session_title(summaries_db: Path, session_id: str) -> str | None:
    """Read the optional display title from agy's summary database."""
    return (read_session_titles(summaries_db, session_id) or {}).get(session_id)
