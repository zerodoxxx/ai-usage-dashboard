"""Calculate capability-adjusted credit for a routed cost estimate."""

from __future__ import annotations

from typing import Protocol


class CapabilityEvidence(Protocol):
    intelligence: float
    frontiercode: float
    terminalbench: float
    cost_per_task: float


def _round_score(value: float) -> float:
    scaled = value * 1e9
    whole = int(scaled)
    return (whole + (scaled - whole >= 0.5)) / 1e9


def score_capability(
    source: CapabilityEvidence,
    destination: CapabilityEvidence,
    baseline: float,
    weight: float,
) -> dict:
    intelligence_loss = _round_score(max(0.0, source.intelligence - destination.intelligence))
    frontiercode_loss = _round_score(max(0.0, source.frontiercode - destination.frontiercode))
    terminalbench_loss = _round_score(max(0.0, source.terminalbench - destination.terminalbench))
    coding_gap = _round_score(weight * frontiercode_loss + (1 - weight) * terminalbench_loss)

    intelligence_credit = max(0.0, 1 - (intelligence_loss / 6) ** 2)
    coding_credit = max(0.0, min(1.0, (10 - coding_gap) / 7))
    worst_coding_loss = max(frontiercode_loss, terminalbench_loss)
    if worst_coding_loss >= 15:
        coding_credit = 0.0
    elif worst_coding_loss >= 10:
        coding_credit = min(coding_credit, 0.4)
    final_credit = min(intelligence_credit, coding_credit)

    if intelligence_loss >= 6 or coding_gap >= 10 or worst_coding_loss >= 15:
        status = "downgrade"
    elif intelligence_loss <= 5 and coding_gap <= 5 and worst_coding_loss < 10:
        status = "comparable"
    else:
        status = "trade_off"

    if abs(intelligence_credit - coding_credit) <= 1e-9:
        limiting_factor = "both"
    elif intelligence_credit < coding_credit:
        limiting_factor = "intelligence"
    else:
        limiting_factor = "coding"

    caveats = []
    if frontiercode_loss >= 5:
        caveats.append("FrontierCode loss is at least 5 percentage points.")
    if terminalbench_loss >= 5:
        caveats.append("Terminal-Bench loss is at least 5 percentage points.")

    estimated_cost = baseline * (destination.cost_per_task / source.cost_per_task)
    return {
        "status": status,
        "baseline_cost_usd": baseline,
        "estimated_cost_usd": estimated_cost,
        "estimated_cost_change": estimated_cost - baseline,
        "credited_savings_usd": max(0.0, baseline - estimated_cost) * final_credit,
        "intelligence_loss": intelligence_loss,
        "frontiercode_loss": frontiercode_loss,
        "terminalbench_loss": terminalbench_loss,
        "coding_gap": coding_gap,
        "intelligence_credit": intelligence_credit,
        "coding_credit": coding_credit,
        "final_credit": final_credit,
        "limiting_factor": limiting_factor,
        "caveats": caveats,
    }
