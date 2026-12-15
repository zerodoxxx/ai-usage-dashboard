"""Conservative matching of benchmark costs to observed models."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
import math
from numbers import Real
import re
from typing import Any, Generic, TypeVar

RowT = TypeVar("RowT", bound=Mapping[str, Any])

_EFFORTS = {"low", "medium", "high", "xhigh", "max", "non-reasoning"}
_EFFORT_SUFFIX = re.compile(r"\s*\(([^()]*)\)\s*$")
_AMBIGUOUS = object()


def _model_identity(value: str) -> tuple[str, str | None]:
    match = _EFFORT_SUFFIX.search(value)
    effort = None
    if match:
        parts = [part.strip().casefold() for part in match.group(1).split(",")]
        if parts[0] in _EFFORTS and all(part == "default fallback" for part in parts[1:]):
            effort = parts[0]
            value = value[:match.start()]
    return " ".join(re.findall(r"[a-z0-9]+", value.casefold())), effort


@dataclass(frozen=True, slots=True)
class TaskCostEntry(Generic[RowT]):
    """Validated benchmark task-cost entry extracted from a single row."""

    row: RowT
    name: str
    cost_per_task: float


@dataclass(slots=True)
class _ModelBucket(Generic[RowT]):
    neutral: TaskCostEntry[RowT] | None = None
    neutral_count: int = 0
    by_effort: dict[str, TaskCostEntry[RowT] | Any] = field(default_factory=dict)
    lone_candidate: TaskCostEntry[RowT] | None = None
    total_count: int = 0

    def add(self, entry: TaskCostEntry[RowT], effort: str | None) -> None:
        self.total_count += 1
        self.lone_candidate = entry if self.total_count == 1 else None
        if effort is None:
            self.neutral_count += 1
            self.neutral = entry if self.neutral_count == 1 else None
            return
        if effort in self.by_effort:
            self.by_effort[effort] = _AMBIGUOUS
        else:
            self.by_effort[effort] = entry

    def resolve(self, requested_effort: str | None) -> TaskCostEntry[RowT] | None:
        if requested_effort is not None and requested_effort in self.by_effort:
            match = self.by_effort[requested_effort]
            return None if match is _AMBIGUOUS else match
        if self.neutral_count:
            return self.neutral if self.neutral_count == 1 else None
        if requested_effort is None and self.total_count == 1:
            return self.lone_candidate
        return None

    def has_effort_variants(self) -> bool:
        return any(entry is not _AMBIGUOUS for entry in self.by_effort.values())


class TaskCostIndex(Generic[RowT]):
    """Pre-indexed benchmark task costs for O(1) model/effort lookups."""

    def __init__(self, rows: Iterable[RowT] = ()) -> None:
        self._buckets: dict[str, _ModelBucket[RowT]] = {}
        self.row_count = 0
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            self.row_count += 1
            name, cost = row.get("name"), row.get("cost_per_task")
            if not isinstance(name, str) or isinstance(cost, bool) or not isinstance(cost, Real):
                continue
            try:
                cost_val = float(cost)
            except OverflowError:
                continue
            if not math.isfinite(cost_val) or cost_val <= 0.0:
                continue
            row_identity, row_effort = _model_identity(name)
            if not row_identity:
                continue
            bucket = self._buckets.get(row_identity)
            if bucket is None:
                bucket = _ModelBucket()
                self._buckets[row_identity] = bucket
            bucket.add(TaskCostEntry(row=row, name=name, cost_per_task=cost_val), row_effort)

    def lookup(self, model: str, effort: str | None = None) -> TaskCostEntry[RowT] | None:
        """Return a uniquely matching entry for ``model``/``effort``, or ``None`` when uncertain."""
        identity, embedded_effort = _model_identity(model)
        requested_effort = effort.strip().casefold() if effort is not None else embedded_effort
        if not identity or (
            effort is not None and embedded_effort and requested_effort != embedded_effort
        ):
            return None
        bucket = self._buckets.get(identity)
        if bucket is None:
            return None
        return bucket.resolve(requested_effort)

    def has_effort_variants(self, model: str) -> bool:
        """Return whether ``model`` has at least one uniquely addressable effort row."""
        identity, _ = _model_identity(model)
        if not identity:
            return False
        bucket = self._buckets.get(identity)
        return bucket.has_effort_variants() if bucket is not None else False


def find_task_cost(
    rows: Iterable[RowT], model: str, effort: str | None = None
) -> RowT | None:
    """Return a uniquely matching benchmark row, or None when uncertain."""
    match = TaskCostIndex(rows).lookup(model, effort)
    return match.row if match is not None else None
