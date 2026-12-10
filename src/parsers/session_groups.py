"""Roll up Sessions tab rows using explicit session parentage."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timezone
from typing import Any

from .contracts import _timestamp, cache_hit_rate

SessionKey = tuple[str, str]
SessionRow = dict[str, Any]

_SUBAGENT_LABELS = {
    "claude-code": "Claude subagents",
    "codex": "Codex subagents",
    "antigravity": "agy subagents",
}
_TOOL_ALIASES = {"agy": "antigravity", "gemini": "antigravity", "claude": "claude-code"}
_COUNTER_FIELDS = (
    "call_count", "uncached_input", "cached_input", "total_input", "cache_write",
    "cache_write_5m", "cache_write_1h", "output", "reasoning_output", "total_tokens",
)
_COST_FIELDS = ("cost_cached_usd", "cost_uncached_usd", "savings_usd")
_SEARCH_FIELDS = ("title", "model", "tool", "id")
_NO_ACTIVITY = datetime.min.replace(tzinfo=timezone.utc)


def _key(session: SessionRow) -> SessionKey:
    tool = str(session["tool"]).casefold()
    return _TOOL_ALIASES.get(tool, tool), str(session["id"])


def _ancestors(
    sessions: Iterable[SessionKey], parents: Mapping[SessionKey, SessionKey],
) -> set[SessionKey]:
    reachable: set[SessionKey] = set()
    for start in sessions:
        current = parents.get(start)
        while current is not None and current not in reachable:
            reachable.add(current)
            current = parents.get(current)
    return reachable


def _group_roots(
    sessions: Iterable[SessionKey],
    identities: Mapping[SessionKey, SessionRow],
    parents: Mapping[SessionKey, SessionKey],
) -> dict[SessionKey, SessionKey]:
    # A memoized None is unresolved. Keep the reason separate so no identity
    # along a cyclic chain can receive a descendant's usage.
    resolved: dict[SessionKey, SessionKey | None] = {}
    cyclic: set[SessionKey] = set()
    result = {}
    for key in sessions:
        path: list[SessionKey] = []
        visited: set[SessionKey] = set()
        current: SessionKey | None = key
        while current is not None and current not in resolved and current not in visited:
            path.append(current)
            visited.add(current)
            current = parents.get(current)

        if current in visited or current in cyclic:
            cyclic.update(path)
            resolved.update(dict.fromkeys(path))
        else:
            root = resolved.get(current) if current is not None else None
            for ancestor in reversed(path):
                if root is None and ancestor in identities:
                    root = ancestor
                resolved[ancestor] = root
        result[key] = resolved[key] or key
    return result


def _activity(row: SessionRow) -> Any:
    return row.get("activity_at") or row.get("created_at") or row.get("start_time")


def _sort_activity(row: SessionRow) -> datetime:
    return _timestamp(_activity(row)) or _NO_ACTIVITY


def _has_cost(row: SessionRow) -> bool:
    if row.get("cost_available") is not None:
        return bool(row["cost_available"])
    status = row.get("pricing_status") or row.get("cost_source")
    return (
        status not in {"unknown", "unpriced", "ambiguous", "unavailable"}
        and row.get("cost_cached_usd") is not None
    )


def _sum_metrics(members: list[SessionRow]) -> SessionRow:
    metrics = {field: sum(row.get(field) or 0 for row in members) for field in _COUNTER_FIELDS}
    metrics["cache_hit_rate"] = cache_hit_rate(
        metrics["uncached_input"], metrics["cached_input"], metrics["cache_write"],
    )
    priced = [row for row in members if _has_cost(row)]
    metrics.update({
        field: round(sum(row.get(field) or 0 for row in priced), 6) for field in _COST_FIELDS
    })
    metrics["total_cost_usd"] = metrics["cost_cached_usd"]
    metrics["cost_available"] = not members or bool(priced)
    metrics["cost_partial"] = 0 < len(priced) < len(members)
    sources = {
        row.get("token_source") or ("estimated" if row.get("estimated") else "reported")
        for row in members
    }
    source = (
        "estimated" if sources == {"estimated"}
        else "reported" if sources <= {"reported"}
        else "mixed"
    )
    metrics["token_source"] = source
    metrics["estimated"] = source == "estimated"
    latest = max(members, key=_sort_activity, default=None)
    metrics["activity_at"] = _activity(latest) if latest is not None else None
    return metrics


def _matches(row: SessionRow, query: str) -> bool:
    return any(query in str(row.get(field) or "").casefold() for field in _SEARCH_FIELDS)


def group_sessions(
    sessions: list[SessionRow],
    parents: Mapping[SessionKey, SessionKey],
    lookup_identities: Callable[[set[SessionKey]], Mapping[SessionKey, SessionRow]],
    *,
    query: str = "",
) -> list[SessionRow]:
    """Group in-scope usage while resolving inactive driver identities in bulk."""
    keyed_sessions = [(_key(row), row) for row in sessions]
    active = dict(keyed_sessions)
    missing = _ancestors(active, parents) - active.keys()
    identities = dict(lookup_identities(missing)) if missing else {}
    identities.update(active)
    roots = _group_roots(active, identities, parents)
    grouped: dict[SessionKey, list[tuple[SessionKey, SessionRow]]] = defaultdict(list)
    for key, row in keyed_sessions:
        grouped[roots[key]].append((key, row))

    needle = query.strip().casefold()
    result = []
    for root, entries in grouped.items():
        driver = identities[root]
        members = [row for _, row in entries]
        if needle and not _matches(driver, needle) and not any(_matches(row, needle) for row in members):
            continue

        driver_members = []
        subagents: dict[str, list[SessionRow]] = defaultdict(list)
        for key, row in entries:
            if key == root:
                driver_members.append(row)
            else:
                subagents[key[0]].append(row)
        subagent_rows = [
            {"title": label, "tool": tool, **_sum_metrics(subagents[tool])}
            for tool, label in _SUBAGENT_LABELS.items()
            if tool in subagents
        ]
        breakdown = []
        if subagent_rows:
            if driver_members:
                model = driver.get("model")
                breakdown.append({
                    "title": f"Driver agent ({model or 'unknown'})",
                    "tool": driver.get("tool"),
                    "model": model,
                    **_sum_metrics(driver_members),
                })
            breakdown.extend(subagent_rows)

        result.append({
            **{field: driver.get(field) for field in _SEARCH_FIELDS},
            **_sum_metrics(members),
            "breakdown": breakdown,
        })

    result.sort(key=_sort_activity, reverse=True)
    return result
