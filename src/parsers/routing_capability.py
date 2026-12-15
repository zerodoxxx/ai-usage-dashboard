"""Independent capability assessment for a routed usage cohort."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from src.parsers.capability_scoring import score_capability
from src.parsers.capability_snapshot import Snapshot, default_effort


@dataclass(frozen=True)
class CapabilityRequest:
    snapshot: Snapshot
    source_effort: str | None
    destination_effort: str | None
    weight: float


def assess_route(
    request: CapabilityRequest,
    *,
    source_provider: str | None,
    source_model: str,
    destination_provider: str | None,
    destination_model: str,
    raw_models: list[tuple[str | None, str]],
    baseline: float,
    baseline_known: bool,
    reasons: list[str],
    routed: bool,
    excluded: bool,
) -> dict[str, Any]:
    source_default = default_effort(source_model)
    destination_default = default_effort(destination_model)
    source_effort = request.source_effort or source_default
    destination_effort = request.destination_effort or destination_default
    snapshot = request.snapshot
    source = snapshot.lookup(source_provider or "", source_model, source_effort)
    destination = snapshot.lookup(destination_provider or "", destination_model, destination_effort)
    identity = bool(source and destination and source.provider == destination.provider
                    and source.model == destination.model and source_effort == destination_effort)
    assessment: dict[str, Any] = {
        "status": "unassessed",
        "reason": None,
        "credited_savings_usd": None,
        "inputs": {
            "source_effort": source_effort,
            "destination_effort": destination_effort,
            "frontiercode_weight": round(request.weight * 100),
            "source_override": source_effort != source_default,
            "destination_override": destination_effort != destination_default,
            "identity": identity,
        },
        "provenance": snapshot.provenance,
        "coverage": {"partial": excluded, "excluded": excluded, "routed": routed},
    }
    if snapshot.reason:
        assessment["reason"] = snapshot.reason
    elif not routed:
        # Exclusions of other models are not why the selected source routed nothing.
        assessment["reason"] = reasons[0] if excluded and reasons else "no_matching_usage"
    elif source is None:
        assessment["reason"] = "source_evidence_unavailable"
    elif destination is None:
        assessment["reason"] = "destination_evidence_unavailable"
    elif any(
        (matched := snapshot.lookup(provider or "", model, source_effort)) is None
        or matched.provider != source.provider or matched.model != source.model
        for provider, model in raw_models
    ):
        assessment["reason"] = "source_identity_unavailable"
    elif not baseline_known:
        assessment["reason"] = "source_price_unavailable"
    else:
        assessment.update(score_capability(source, destination, baseline, request.weight))
    return assessment
