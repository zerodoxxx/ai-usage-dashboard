"""Roll up Sessions tab rows using explicit session parentage."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import Any

from src.usage_store import _canonical_provider

from .contracts import _timestamp, cache_hit_rate

SessionKey = tuple[str, str]
SessionRow = dict[str, Any]

_SUBAGENT_LABELS = {
    "claude-code": "Claude subagents",
    "codex": "Codex subagents",
    "antigravity": "agy subagents",
}
_COUNTER_FIELDS = (
    "call_count", "uncached_input", "cached_input", "total_input", "cache_write",
    "cache_write_5m", "cache_write_1h", "output", "reasoning_output", "total_tokens",
)
_COST_FIELDS = ("cost_cached_usd", "cost_uncached_usd", "savings_usd")
_SEARCH_FIELDS = ("title", "model", "tool", "id")
_NO_ACTIVITY = datetime.min.replace(tzinfo=timezone.utc)


def _key(session: SessionRow) -> SessionKey:
    return _canonical_provider(str(session["tool"])), str(session["id"])


def _resolve_roots(
    active: Mapping[SessionKey, SessionRow],
    parents: Mapping[SessionKey, SessionKey],
    lookup_identities: Callable[[set[SessionKey]], Mapping[SessionKey, SessionRow]],
) -> tuple[dict[SessionKey, SessionRow], dict[SessionKey, SessionKey]]:
    # Collect ancestors, then resolve each node once; cycles keep their own roots.
    missing: set[SessionKey] = set()
    seen: set[SessionKey] = set()
    for start in active:
        current = parents.get(start)
        while current is not None and current not in seen:
            seen.add(current)
            if current not in active:
                missing.add(current)
            current = parents.get(current)

    identities = dict(lookup_identities(missing)) if missing else {}
    missing_codex_ids = {session_id for provider, session_id in missing - identities.keys()
                         if provider == "codex"}
    if missing_codex_ids:
        from .codex import read_codex_session_identities

        identities.update(read_codex_session_identities(missing_codex_ids))
    identities.update(active)
    resolved: dict[SessionKey, SessionKey | None] = {}
    cyclic: set[SessionKey] = set()
    for start in active:
        path: list[SessionKey] = []
        positions: dict[SessionKey, int] = {}
        current: SessionKey | None = start
        while current is not None and current not in resolved and current not in positions:
            positions[current] = len(path)
            path.append(current)
            current = parents.get(current)
        if current in positions or current in cyclic:
            cyclic.update(path)
            resolved.update((node, node) for node in path)
            continue
        root = resolved.get(current) if current is not None else None
        for node in reversed(path):
            if root is None and node in identities:
                root = node
            resolved[node] = root
    roots = {key: resolved[key] or key for key in active}
    return identities, roots


def _activity(row: SessionRow) -> Any:
    return row.get("activity_at") or row.get("created_at") or row.get("start_time")


def _sort_activity(row: SessionRow) -> datetime:
    return _timestamp(_activity(row)) or _NO_ACTIVITY


def _has_cost(row: SessionRow) -> bool:
    # Raw sessions mark incomplete prices unavailable even when a known
    # subtotal exists. Group rows expose that subtotal with cost_partial.
    if row.get("pricing_status") == "mixed":
        return True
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
    metrics["cost_partial"] = bool(priced) and (
        len(priced) < len(members) or any(row.get("cost_available") is False for row in priced)
    )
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


def matches_session_words(row: SessionRow, words: list[str]) -> bool:
    """Match every case-folded word within one session's display fields."""
    fields = [str(row.get(field) or "").casefold() for field in _SEARCH_FIELDS]
    return all(any(word in field for field in fields) for word in words)


def group_sessions(
    sessions: list[SessionRow],
    parents: Mapping[SessionKey, SessionKey],
    lookup_identities: Callable[[set[SessionKey]], Mapping[SessionKey, SessionRow]],
    *,
    query: str = "",
    include_children: bool = False,
) -> list[SessionRow]:
    """Group in-scope usage while resolving inactive driver identities in bulk."""
    keyed_sessions = [(_key(row), row) for row in sessions]
    active = dict(keyed_sessions)
    identities, roots = _resolve_roots(active, parents, lookup_identities)
    grouped: dict[SessionKey, list[tuple[SessionKey, SessionRow]]] = defaultdict(list)
    for key, row in keyed_sessions:
        grouped[roots[key]].append((key, row))

    words = query.casefold().split()
    result = []
    for root, entries in grouped.items():
        driver = identities[root]
        members = [row for _, row in entries]
        if words and not matches_session_words(driver, words) and not any(
            matches_session_words(row, words) for row in members
        ):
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
                    "title": "Driver",
                    "tool": driver.get("tool"),
                    "model": model,
                    **_sum_metrics(driver_members),
                })
            breakdown.extend(subagent_rows)

        group = {
            **{field: driver.get(field) for field in _SEARCH_FIELDS},
            **_sum_metrics(members),
            "breakdown": breakdown,
        }
        if include_children:
            child_members: dict[SessionKey, list[SessionRow]] = defaultdict(list)
            for key, row in entries:
                if key != root:
                    child_members[key].append(row)
            children = [
                {**{field: rows[0].get(field) for field in _SEARCH_FIELDS}, **_sum_metrics(rows)}
                for key, rows in sorted(child_members.items())
            ]
            children.sort(key=_sort_activity, reverse=True)
            if words:
                children.sort(
                    key=lambda row: any(matches_session_words(member, words) for member in child_members[_key(row)]),
                    reverse=True,
                )
            group["children"] = children
        result.append(group)

    result.sort(key=_sort_activity, reverse=True)
    return result
