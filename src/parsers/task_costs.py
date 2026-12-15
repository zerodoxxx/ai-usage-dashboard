"""Conservative matching of benchmark costs to observed models."""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from numbers import Real
from typing import Any


_EFFORTS = {"low", "medium", "high", "xhigh", "max", "non-reasoning"}
_EFFORT_SUFFIX = re.compile(r"\s*\(([^()]*)\)\s*$")


def _model_identity(value: str) -> tuple[str, str | None]:
    match = _EFFORT_SUFFIX.search(value)
    effort = None
    if match:
        parts = [part.strip().casefold() for part in match.group(1).split(",")]
        if parts[0] in _EFFORTS and all(part == "default fallback" for part in parts[1:]):
            effort = parts[0]
            value = value[:match.start()]
    return " ".join(re.findall(r"[a-z0-9]+", value.casefold())), effort


def find_task_cost(
    rows: Iterable[dict[str, Any]], model: str, effort: str | None = None
) -> dict[str, Any] | None:
    """Return a uniquely matching benchmark row, or None when uncertain."""
    identity, embedded_effort = _model_identity(model)
    requested_effort = effort.strip().casefold() if effort is not None else embedded_effort
    if not identity or (effort is not None and embedded_effort and requested_effort != embedded_effort):
        return None

    candidates: list[tuple[dict[str, Any], str | None]] = []
    for row in rows:
        name, cost = row.get("name"), row.get("cost_per_task")
        if not isinstance(name, str) or isinstance(cost, bool) or not isinstance(cost, Real):
            continue
        if not math.isfinite(cost) or cost <= 0:
            continue
        row_identity, row_effort = _model_identity(name)
        if row_identity == identity:
            candidates.append((row, row_effort))

    if requested_effort is not None:
        exact = [row for row, row_effort in candidates if row_effort == requested_effort]
        if exact:
            return exact[0] if len(exact) == 1 else None

    neutral = [row for row, row_effort in candidates if row_effort is None]
    if neutral:
        return neutral[0] if len(neutral) == 1 else None
    if requested_effort is None and len(candidates) == 1:
        return candidates[0][0]
    return None
