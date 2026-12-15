"""Read-only routing simulation query orchestration using filtered unstripped sessions."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from src import usage_store
from src.parsers import aggregator, session_lineage
from src.parsers.routing_simulator import (
    VALID_ROLES,
    SessionKey,
    SimulationRole,
    list_simulation_models,
    simulate_model_routing,
)
from src.pricing import PRICING_CATALOG

logger = logging.getLogger(__name__)


def _has_text(value: str | None) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _read_parents_optional() -> Mapping[SessionKey, SessionKey] | None:
    """Read session parent links, degrading to ``None`` if lineage cannot be loaded."""
    try:
        parents = session_lineage.read_session_parents()
    except Exception:
        logger.warning("Failed to read session lineage; continuing with parents=None", exc_info=True)
        return None
    if parents is not None and not isinstance(parents, Mapping):
        logger.warning("Unexpected session lineage type %s; continuing with parents=None", type(parents).__name__)
        return None
    return parents


def get_filtered_unstripped_sessions(
    tool: str = "all",
    *,
    time_range: str = "30d",
    start: str | None = None,
    end: str | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Load priced sessions with per-call events intact for the active dashboard filter."""
    normalized = aggregator._normalize_time_range(time_range)
    current_now = aggregator._resolve_now(now)
    if normalized == "custom":
        aggregator._parse_custom_range(start, end, now=current_now, local_tz=current_now.tzinfo)

    coverage_start: datetime | None = None
    if aggregator._BOUNDED_READS and normalized != "all":
        coverage_start, _ = aggregator._time_range_cutoff(normalized, current_now, start, end)

    _result_tool, sources = aggregator._resolve_usage_sources(tool, aggregator.DEFAULT_SOURCE_REGISTRY)
    # Read from the shared priced-session cache without stripping usage_events;
    # callers must treat returned dicts as read-only to avoid mutating cached state.
    sessions, _ = aggregator._read_cached_priced_sessions(
        sources,
        {},
        store_readable=usage_store.read_store_health()["readable"],
        coverage_start=coverage_start,
    )
    return aggregator._filter_sessions(sessions, normalized, now=current_now, start=start, end=end)


def query_routing_simulation(
    tool: str = "all",
    *,
    time_range: str = "30d",
    start: str | None = None,
    end: str | None = None,
    source_model: str | None = None,
    destination_model: str | None = None,
    role: SimulationRole | None = None,
    source_provider: str | None = None,
    destination_provider: str | None = None,
    capability: bool = False,
    source_effort: str | None = None,
    destination_effort: str | None = None,
    frontiercode_weight: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return routing options or simulate a scenario against filtered, unstripped usage."""
    if role is not None and role not in VALID_ROLES:
        allowed = ", ".join(VALID_ROLES)
        raise ValueError(f"Unsupported role: {role!r}. Expected one of: {allowed}.")

    if not capability and any(value is not None for value in (source_effort, destination_effort, frontiercode_weight)):
        raise ValueError("Effort and weight parameters require capability=true.")
    has_scenario_params = any(
        value is not None
        for value in (source_model, destination_model, role, source_provider, destination_provider,
                      source_effort, destination_effort, frontiercode_weight)
    )
    if has_scenario_params:
        if not _has_text(source_model) or not _has_text(destination_model):
            raise ValueError(
                "Scenario simulation requires non-empty 'source_model' and 'destination_model' parameters."
            )
        if source_provider is not None and not _has_text(source_provider):
            raise ValueError("Query parameter 'source_provider' must not be empty when provided.")
        if destination_provider is not None and not _has_text(destination_provider):
            raise ValueError("Query parameter 'destination_provider' must not be empty when provided.")

    sessions = get_filtered_unstripped_sessions(
        tool,
        time_range=time_range,
        start=start,
        end=end,
        now=now,
    )
    parents = _read_parents_optional()
    snapshot = None
    legacy_metadata = None
    if capability:
        from src.parsers.capability_snapshot import load_snapshot

        snapshot = load_snapshot()
        metadata = {
            "status": snapshot.reason or "local",
            "version": snapshot.provenance.get("versions", {}).get("intelligence"),
            "fetched_at": None,
        }
        task_cost_rows = ()
        if has_scenario_params:
            # The legacy fallback must match cost-only mode, but capability requests stay offline.
            from src.aa_catalog import get_cached_catalog

            legacy_benchmark = get_cached_catalog()
            task_cost_rows = legacy_benchmark.rows
            legacy_metadata = {
                "status": legacy_benchmark.status,
                "version": legacy_benchmark.version,
                "fetched_at": legacy_benchmark.fetched_at,
            }
    else:
        from src.aa_catalog import get_catalog

        benchmark = get_catalog()
        metadata = {
            "status": benchmark.status,
            "version": benchmark.version,
            "fetched_at": benchmark.fetched_at,
        }
        task_cost_rows = benchmark.rows

    if not has_scenario_params:
        result = list_simulation_models(sessions, parents=parents, catalog=PRICING_CATALOG)
        result["benchmark"] = metadata
        if snapshot is not None:
            from src.parsers.capability_snapshot import default_effort

            result["capability_reason"] = snapshot.reason
            for group in ("source_models", "destination_models"):
                for model in result[group]:
                    model["available_efforts"] = (
                        snapshot.efforts(model["provider"], model["canonical_model"]) if model["provider"] else []
                    )
                    model["default_effort"] = default_effort(model["canonical_model"])
        return result

    effective_role: SimulationRole = role or "all"
    capability_args = {}
    if snapshot is not None:
        from src.parsers.routing_capability import CapabilityRequest

        capability_args["capability"] = CapabilityRequest(
            snapshot, source_effort, destination_effort,
            (frontiercode_weight if frontiercode_weight is not None else 60) / 100,
        )
    result = simulate_model_routing(
        sessions,
        source_model=source_model.strip(),
        role=effective_role,
        destination_model=destination_model.strip(),
        parents=parents,
        source_provider=source_provider.strip() if source_provider is not None else None,
        destination_provider=destination_provider.strip() if destination_provider is not None else None,
        catalog=PRICING_CATALOG,
        task_cost_rows=task_cost_rows,
        **capability_args,
    )
    if result.get("ok", True):
        result["benchmark"] = metadata
        if legacy_metadata is not None:
            result["legacy_benchmark"] = legacy_metadata
    return result
