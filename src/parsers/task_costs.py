"""Conservative matching of High-effort benchmark costs to observed models."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import math
from numbers import Real
import re
from typing import Any, Generic, TypeVar

RowT = TypeVar("RowT", bound=Mapping[str, Any])

_HIGH_SUFFIX = re.compile(r"\s*\(\s*high\s*(?:,\s*default fallback\s*)?\)\s*$", re.IGNORECASE)
_EFFORT_SUFFIX = re.compile(
    r"\s*\(\s*(?:low|medium|high|xhigh|max|non-reasoning)\s*"
    r"(?:,\s*default fallback\s*)?\)\s*$",
    re.IGNORECASE,
)


def _model_identity(value: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", value.casefold()))


@dataclass(frozen=True, slots=True)
class TaskCostEntry(Generic[RowT]):
    """Validated benchmark task-cost entry extracted from a single row."""

    row: RowT
    name: str
    cost_per_task: float


class TaskCostIndex(Generic[RowT]):
    """Pre-indexed High-effort task costs for model lookups."""

    def __init__(self, rows: Iterable[RowT] = ()) -> None:
        self._entries: dict[str, TaskCostEntry[RowT] | None] = {}
        self.row_count = 0
        for row in rows:
            self.row_count += 1
            if not isinstance(row, Mapping):
                continue
            name, cost = row.get("name"), row.get("cost_per_task")
            if not isinstance(name, str) or isinstance(cost, bool) or not isinstance(cost, Real):
                continue
            suffix = _HIGH_SUFFIX.search(name)
            if suffix is None:
                continue
            try:
                cost_val = float(cost)
            except OverflowError:
                continue
            if not math.isfinite(cost_val) or cost_val <= 0.0:
                continue
            identity = _model_identity(name[:suffix.start()])
            if not identity:
                continue
            entry = TaskCostEntry(row=row, name=name, cost_per_task=cost_val)
            self._entries[identity] = None if identity in self._entries else entry

    def lookup(self, model: str) -> TaskCostEntry[RowT] | None:
        """Return the unique High-effort entry for a model, if available."""
        return self._entries.get(_model_identity(_EFFORT_SUFFIX.sub("", model)))
