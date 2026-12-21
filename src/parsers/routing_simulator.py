"""Internal model routing simulator using canonical pricing and session lineage."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal

from src.parsers.contracts import _non_negative_int as _as_int, cache_hit_rate
from src.pricing import (
    PRICING_CATALOG,
    PricingCatalog,
    PricingResolution,
    calculate_event_cost_strict,
    codex_context_rates,
    codex_tier_multiplier,
    normalize_provider,
)
from src.usage_store import _canonical_provider

if TYPE_CHECKING:
    from src.parsers.routing_capability import CapabilityRequest
    from src.parsers.task_costs import TaskCostIndex

SimulationRole = Literal["all", "driver", "subagent"]
SessionKey = tuple[str, str]
TokenTuple = tuple[int, int, int, int, int, int, int, int]

VALID_ROLES: tuple[SimulationRole, ...] = ("all", "driver", "subagent")
_UNPRICED_STATUSES = frozenset({"unknown", "unpriced", "ambiguous", "unavailable"})
_SEQUENCE_EXCLUDED_TYPES = (str, bytes, bytearray, Mapping)


def _round_usd(value: float) -> float:
    rounded = round(float(value), 6)
    return 0.0 if rounded == 0.0 else rounded


def _zero_safe_pct(numerator: float, denominator: float) -> float | None:
    if denominator == 0.0:
        return None
    rounded = round((numerator / denominator) * 100.0, 2)
    return 0.0 if rounded == 0.0 else rounded


def _opt_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _opt_str(value: Any) -> str | None:
    return str(value) if value is not None else None


def _opt_bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _make_estimate(
    *,
    method: Literal["task", "tokens", "identity"],
    reason: Literal["no_data", "unmatched", "unpriced"] | None = None,
    source_name: str | None = None,
    destination_name: str | None = None,
    source_cost_per_task: float | None = None,
    destination_cost_per_task: float | None = None,
    estimated_tasks: float | None = None,
) -> dict[str, Any]:
    return {
        "method": method,
        "reason": reason,
        "source_name": source_name,
        "destination_name": destination_name,
        "source_cost_per_task": source_cost_per_task,
        "destination_cost_per_task": destination_cost_per_task,
        "estimated_tasks": estimated_tasks,
    }


def _first_int(row: Mapping[str, Any], *keys: str) -> int:
    for key in keys:
        value = row.get(key)
        if value:
            return _as_int(value)
    return 0


def _infer_model_provider(model_name: str, fallback: str | None = None) -> str | None:
    normalized = str(model_name or "").strip().casefold()
    if normalized.startswith("deepseek"):
        return "deepseek"
    if normalized.startswith("gemini"):
        return "antigravity"
    if normalized.startswith(("claude", "sonnet", "opus", "haiku")):
        return "claude"
    if normalized.startswith(("gpt-", "o1", "o3", "o4")):
        return "codex"
    return fallback


def _split_provider_model(
    model_name: str,
    provider: str | None,
    active_catalog: PricingCatalog,
) -> tuple[str, str | None, bool]:
    raw = model_name.strip()
    explicit_provider = normalize_provider(provider)
    known_providers: set[str] | None = None
    for separator in ("|", "/", ":"):
        if separator not in raw:
            continue
        prefix, candidate = raw.split(separator, 1)
        normalized_prefix = normalize_provider(prefix)
        if not normalized_prefix:
            continue
        if separator != "|":
            if known_providers is None:
                known_providers = {entry.provider for entry in active_catalog.entries()}
            if normalized_prefix not in known_providers:
                continue
        return candidate.strip(), explicit_provider or normalized_prefix, True
    return raw, explicit_provider, explicit_provider is not None


def resolve_model_target(
    model_name: str | None,
    provider: str | None = None,
    *,
    timestamp: Any = None,
    catalog: PricingCatalog | None = None,
) -> tuple[PricingResolution, bool]:
    """Resolve a model identifier strictly, preserving explicit provider constraints."""
    active_catalog = catalog or PRICING_CATALOG
    if not isinstance(model_name, str) or not model_name.strip():
        return (
            PricingResolution(model_name, normalize_provider(provider), None, None, "unknown"),
            provider is not None,
        )
    candidate, scoped_provider, provider_constrained = _split_provider_model(
        model_name, provider, active_catalog
    )
    resolution = active_catalog.resolve(candidate, scoped_provider, timestamp=timestamp)
    if resolution.status == "unknown" and scoped_provider is None:
        inferred = _infer_model_provider(candidate)
        if inferred is not None:
            inferred_res = active_catalog.resolve(candidate, inferred, timestamp=timestamp)
            if inferred_res.status != "unknown":
                return inferred_res, False
    return resolution, provider_constrained


def _canonical_session_key(session: Mapping[str, Any]) -> SessionKey | None:
    raw_tool = session.get("tool")
    raw_id = session.get("id")
    if not isinstance(raw_tool, str) or not raw_tool.strip():
        return None
    if raw_id is None or not str(raw_id).strip():
        return None
    try:
        provider = _canonical_provider(raw_tool)
    except ValueError:
        return None
    return provider, str(raw_id)


def _normalize_parents(
    parents: Mapping[SessionKey, SessionKey] | None,
) -> dict[SessionKey, SessionKey] | None:
    if parents is None:
        return None
    normalized: dict[SessionKey, SessionKey] = {}
    for child, parent in parents.items():
        if not (isinstance(child, tuple) and len(child) == 2 and isinstance(parent, tuple) and len(parent) == 2):
            continue
        try:
            c_key = (_canonical_provider(str(child[0])), str(child[1]))
            p_key = (_canonical_provider(str(parent[0])), str(parent[1]))
        except ValueError:
            continue
        if c_key[1].strip() and p_key[1].strip():
            normalized[c_key] = p_key
    return normalized


def _is_cyclic_lineage(start: SessionKey, parents: Mapping[SessionKey, SessionKey]) -> bool:
    seen: set[SessionKey] = set()
    current: SessionKey | None = start
    while current is not None:
        if current in seen:
            return True
        seen.add(current)
        current = parents.get(current)
    return False


def classify_session_roles(
    sessions: Sequence[Mapping[str, Any]] | None,
    parents: Mapping[SessionKey, SessionKey] | None = None,
) -> dict[str, Any]:
    """Classify each session as ``driver``, ``subagent``, or ``unknown`` using lineage."""
    session_list = list(sessions or ())
    normalized_parents = _normalize_parents(parents)
    roles: list[Literal["driver", "subagent", "unknown"]] = []
    counts = {"driver": 0, "subagent": 0, "unknown": 0}
    unknown_reasons = {"missing_lineage": 0, "missing_identity": 0, "cyclic_lineage": 0}

    for session in session_list:
        unknown_reason: str | None = None
        if normalized_parents is None:
            role: Literal["driver", "subagent", "unknown"] = "unknown"
            unknown_reason = "missing_lineage"
        elif (key := _canonical_session_key(session)) is None:
            role = "unknown"
            unknown_reason = "missing_identity"
        elif key in normalized_parents:
            if _is_cyclic_lineage(key, normalized_parents):
                role = "unknown"
                unknown_reason = "cyclic_lineage"
            else:
                role = "subagent"
        else:
            role = "driver"

        roles.append(role)
        counts[role] += 1
        if unknown_reason is not None:
            unknown_reasons[unknown_reason] += 1

    return {
        "lineage_available": normalized_parents is not None,
        "roles": roles,
        "counts": counts,
        "unknown_reasons": unknown_reasons,
    }


@dataclass(frozen=True)
class _Contribution:
    session_index: int
    session_role: str
    raw_model: str
    provider_hint: str | None
    timestamp: Any
    uncached_input: int
    cached_input: int
    cache_write: int
    cache_write_5m: int
    cache_write_1h: int
    output: int
    reasoning_output: int
    total_tokens: int
    call_count: int
    reported_cost_usd: float | None
    cost_cached_usd: float | None
    cost_uncached_usd: float | None
    savings_usd: float | None
    cost_available: bool | None
    pricing_status: str | None
    cost_source: str | None
    service_tier: str | None = None
    request_input_tokens: int | None = None
    codex_source: bool = False
    explicit_session_count: int = 0
    assessment_raw_model: str | None = None


def _make_contribution(
    session_index: int,
    session_role: str,
    raw_model: str,
    provider_hint: str | None,
    timestamp: Any,
    tokens: TokenTuple,
    call_count: int,
    *,
    reported_cost_usd: float | None,
    cost_cached_usd: float | None,
    cost_uncached_usd: float | None,
    savings_usd: float | None,
    cost_available: bool | None,
    pricing_status: str | None,
    cost_source: str | None,
    service_tier: str | None = None,
    request_input_tokens: int | None = None,
    codex_source: bool = False,
    explicit_session_count: int = 0,
    assessment_raw_model: str | None = None,
) -> _Contribution:
    return _Contribution(
        session_index=session_index,
        session_role=session_role,
        raw_model=raw_model,
        provider_hint=provider_hint,
        timestamp=timestamp,
        uncached_input=tokens[0],
        cached_input=tokens[1],
        cache_write=tokens[2],
        cache_write_5m=tokens[3],
        cache_write_1h=tokens[4],
        output=tokens[5],
        reasoning_output=tokens[6],
        total_tokens=tokens[7],
        call_count=call_count,
        reported_cost_usd=reported_cost_usd,
        cost_cached_usd=cost_cached_usd,
        cost_uncached_usd=cost_uncached_usd,
        savings_usd=savings_usd,
        cost_available=cost_available,
        pricing_status=pricing_status,
        cost_source=cost_source,
        service_tier=service_tier,
        request_input_tokens=request_input_tokens,
        codex_source=codex_source,
        explicit_session_count=explicit_session_count,
        assessment_raw_model=assessment_raw_model,
    )


@dataclass
class _BucketAccumulator:
    uncached_input: int = 0
    cached_input: int = 0
    cache_write: int = 0
    cache_write_5m: int = 0
    cache_write_1h: int = 0
    output: int = 0
    reasoning_output: int = 0
    total_tokens: int = 0
    call_count: int = 0
    session_indices: set[int] = field(default_factory=set)
    explicit_session_count: int = 0
    baseline_cost_usd: float = 0.0
    simulated_cost_usd: float = 0.0
    baseline_uncached_usd: float = 0.0
    simulated_uncached_usd: float = 0.0
    baseline_cache_savings_usd: float = 0.0
    simulated_cache_savings_usd: float = 0.0

    def add_contribution(self, item: _Contribution) -> None:
        self.uncached_input += item.uncached_input
        self.cached_input += item.cached_input
        self.cache_write += item.cache_write
        self.cache_write_5m += item.cache_write_5m
        self.cache_write_1h += item.cache_write_1h
        self.output += item.output
        self.reasoning_output += item.reasoning_output
        self.total_tokens += item.total_tokens
        self.call_count += item.call_count
        self.session_indices.add(item.session_index)
        if item.explicit_session_count:
            self.explicit_session_count = max(
                self.explicit_session_count, item.explicit_session_count
            )

    def add_costs(
        self,
        baseline_cached: float,
        baseline_uncached: float,
        baseline_cache_savings: float,
        simulated_cached: float | None = None,
        simulated_uncached: float | None = None,
        simulated_cache_savings: float | None = None,
    ) -> None:
        self.baseline_cost_usd += baseline_cached
        self.simulated_cost_usd += baseline_cached if simulated_cached is None else simulated_cached
        self.baseline_uncached_usd += baseline_uncached
        self.simulated_uncached_usd += (
            baseline_uncached if simulated_uncached is None else simulated_uncached
        )
        self.baseline_cache_savings_usd += baseline_cache_savings
        self.simulated_cache_savings_usd += (
            baseline_cache_savings if simulated_cache_savings is None else simulated_cache_savings
        )

    @property
    def session_count(self) -> int:
        return len(self.session_indices) if self.session_indices else self.explicit_session_count

    @property
    def has_usage(self) -> bool:
        return self.session_count > 0 or self.total_tokens > 0 or self.call_count > 0

    def token_summary(self) -> dict[str, int]:
        return {
            "session_count": self.session_count,
            "call_count": self.call_count,
            "uncached_input": self.uncached_input,
            "cached_input": self.cached_input,
            "cache_write": self.cache_write,
            "cache_write_5m": self.cache_write_5m,
            "cache_write_1h": self.cache_write_1h,
            "output": self.output,
            "reasoning_output": self.reasoning_output,
            "total_tokens": self.total_tokens,
        }


def _is_event_sequence(value: Any) -> bool:
    return isinstance(value, Sequence) and not isinstance(value, _SEQUENCE_EXCLUDED_TYPES)


def _event_call_count(event: Mapping[str, Any]) -> int:
    metadata = event.get("metadata")
    if isinstance(metadata, Mapping) and "call_count" in metadata:
        return _as_int(metadata.get("call_count"))
    if "call_count" in event:
        return _as_int(event.get("call_count"))
    return 1


def _extract_tokens(row: Mapping[str, Any], *, is_event: bool) -> TokenTuple:
    def pick(long_key: str, short_key: str, *extra: str) -> int:
        keys = (long_key, short_key, *extra) if is_event else (short_key, long_key, *extra)
        return _first_int(row, *keys)

    cached_input = pick("cached_input_tokens", "cached_input")
    uncached_input = pick("uncached_input_tokens", "uncached_input")
    if is_event:
        input_tokens = _as_int(row.get("input_tokens")) or (uncached_input + cached_input)
        cached_input = min(input_tokens, cached_input)
        uncached_input = max(0, input_tokens - cached_input)
    elif uncached_input == 0 and cached_input == 0 and row.get("input_tokens") is not None:
        uncached_input = _as_int(row.get("input_tokens"))

    cache_write_5m = pick("cache_write_5m_tokens", "cache_write_5m", "ephemeral_5m_input_tokens")
    cache_write_1h = pick("cache_write_1h_tokens", "cache_write_1h", "ephemeral_1h_input_tokens")
    raw_cache_write = pick(
        "cache_write_tokens", "cache_write", "cache_creation_tokens", "cache_write_input_tokens"
    )
    cache_write = max(raw_cache_write, cache_write_5m + cache_write_1h)
    output = pick("output_tokens", "output")
    reasoning_output = pick("reasoning_output_tokens", "reasoning_output")
    component_total = uncached_input + cached_input + cache_write + output
    total_tokens = component_total or _as_int(row.get("total_tokens"))
    return (
        uncached_input,
        cached_input,
        cache_write,
        cache_write_5m,
        cache_write_1h,
        output,
        reasoning_output,
        total_tokens,
    )


def _extract_session_contributions(
    sessions: Sequence[Mapping[str, Any]],
    roles: Sequence[str],
) -> tuple[list[_Contribution], bool]:
    contributions: list[_Contribution] = []
    any_events = False

    for index, session in enumerate(sessions):
        role = roles[index]
        provider_hint = str(session.get("provider") or session.get("tool") or "").strip() or None
        raw_session_model = _opt_str(session.get("model"))
        session_has_model = bool(raw_session_model and raw_session_model.strip())
        session_model = raw_session_model.strip() if session_has_model else "unknown"
        session_ts = (
            session.get("created_at")
            or session.get("start_time")
            or session.get("activity_at")
        )
        session_tokens = _extract_tokens(session, is_event=False)
        session_calls = _as_int(session.get("call_count"))
        session_reported = _opt_float(session.get("reported_cost_usd"))
        session_cached_usd = _opt_float(session.get("cost_cached_usd"))
        session_uncached_usd = _opt_float(session.get("cost_uncached_usd"))
        session_savings_usd = _opt_float(session.get("savings_usd"))
        session_cost_available = _opt_bool(session.get("cost_available"))
        session_pricing_status = _opt_str(session.get("pricing_status"))
        session_cost_source = _opt_str(session.get("cost_source"))

        raw_events = session.get("usage_events")
        events = (
            [event for event in raw_events if isinstance(event, Mapping)]
            if _is_event_sequence(raw_events)
            else []
        )
        if not events:
            contributions.append(_make_contribution(
                index,
                role,
                session_model,
                provider_hint,
                session_ts,
                session_tokens,
                session_calls,
                reported_cost_usd=session_reported,
                cost_cached_usd=session_cached_usd,
                cost_uncached_usd=session_uncached_usd,
                savings_usd=session_savings_usd,
                cost_available=session_cost_available,
                pricing_status=session_pricing_status,
                cost_source=session_cost_source,
            ))
            continue

        any_events = True
        session_total_tokens = _as_int(session.get("total_tokens"))
        session_call_denom = max(1, session_calls)
        token_sums = [0] * 8
        call_sum = 0
        cost_sums = [0.0, 0.0, 0.0]

        for event in events:
            ev_tokens = _extract_tokens(event, is_event=True)
            calls = _event_call_count(event)
            for i, value in enumerate(ev_tokens):
                token_sums[i] += value
            call_sum += calls

            ev_reported = _opt_float(event.get("reported_cost_usd"))
            ev_cached = _opt_float(event.get("cost_cached_usd"))
            ev_uncached = _opt_float(event.get("cost_uncached_usd"))
            ev_savings = _opt_float(event.get("savings_usd"))
            ev_cost_source = _opt_str(event.get("cost_source"))
            ev_pricing_status = _opt_str(event.get("pricing_status"))
            if ev_reported is None and session_reported is not None:
                if session_total_tokens > 0:
                    weight = ev_tokens[7] / session_total_tokens
                else:
                    weight = min(1.0, calls / session_call_denom)
                ev_reported = session_reported * weight
                ev_cached = ev_reported
                ev_uncached = (
                    session_uncached_usd if session_uncached_usd is not None else session_reported
                ) * weight
                ev_savings = (session_savings_usd or 0.0) * weight
                ev_cost_source = "reported"
                ev_pricing_status = "reported"

            if ev_reported is not None:
                if ev_cached is None:
                    ev_cached = ev_reported
                if ev_uncached is None:
                    ev_uncached = ev_reported

            if ev_cached is not None:
                cost_sums[0] += ev_cached
            if ev_uncached is not None:
                cost_sums[1] += ev_uncached
            if ev_savings is not None:
                cost_sums[2] += ev_savings

            ev_raw_model = _opt_str(event.get("model"))
            ev_has_model = bool(ev_raw_model and ev_raw_model.strip())
            metadata = event.get("metadata")
            tier = metadata.get("service_tier") if isinstance(metadata, Mapping) else None
            is_codex = str(session.get("tool") or session.get("provider") or "").strip().lower() == "codex"
            request_size = metadata.get("request_input_tokens") if is_codex and isinstance(metadata, Mapping) else None
            if (type(request_size) is not int or request_size < 0 or calls != 1
                    or (isinstance(metadata, Mapping) and metadata.get("synthetic"))):
                request_size = None

            contributions.append(_make_contribution(
                index,
                role,
                ev_raw_model.strip() if ev_has_model else session_model,
                provider_hint,
                (
                    event.get("timestamp")
                    or event.get("created_at")
                    or event.get("start_time")
                    or session_ts
                ),
                ev_tokens,
                calls,
                reported_cost_usd=ev_reported,
                cost_cached_usd=ev_cached,
                cost_uncached_usd=ev_uncached,
                savings_usd=ev_savings,
                cost_available=_opt_bool(event.get("cost_available")),
                pricing_status=ev_pricing_status,
                cost_source=ev_cost_source,
                service_tier=tier if is_codex and tier in ("priority", "fast", "default", "ultrafast", "unknown") else None,
                request_input_tokens=request_size,
                codex_source=is_codex,
            ))

        residual_tokens: TokenTuple = tuple(  # type: ignore[assignment]
            max(0, s_val - e_val) for s_val, e_val in zip(session_tokens, token_sums)
        )
        residual_calls = max(0, session_calls - call_sum)
        if any(residual_tokens) or residual_calls:
            residual_reported = (
                max(0.0, session_reported - cost_sums[0])
                if session_reported is not None else None
            )
            contributions.append(_make_contribution(
                index,
                role,
                session_model,
                provider_hint,
                session_ts,
                residual_tokens,
                residual_calls,
                reported_cost_usd=residual_reported,
                cost_cached_usd=residual_reported,
                cost_uncached_usd=(
                    max(0.0, session_uncached_usd - cost_sums[1])
                    if session_uncached_usd is not None else None
                ),
                savings_usd=(
                    session_savings_usd - cost_sums[2]
                    if session_savings_usd is not None else None
                ),
                cost_available=session_cost_available,
                pricing_status=session_pricing_status,
                cost_source=session_cost_source,
            ))

    return contributions, any_events


def _extract_model_row_contributions(models: Sequence[Mapping[str, Any]]) -> list[_Contribution]:
    contributions: list[_Contribution] = []
    for index, row in enumerate(models):
        u_in = _as_int(row.get("uncached_input"))
        c_in = _as_int(row.get("cached_input"))
        cw_5m = _as_int(row.get("cache_write_5m"))
        cw_1h = _as_int(row.get("cache_write_1h"))
        cw = max(_as_int(row.get("cache_write")), cw_5m + cw_1h)
        out = _as_int(row.get("output"))
        reasoning = _as_int(row.get("reasoning_output"))
        total = _as_int(row.get("total_tokens")) or (u_in + c_in + cw + out)
        cost_source = _opt_str(row.get("cost_source"))
        pricing_status = _opt_str(row.get("pricing_status"))
        est_cached = _opt_float(row.get("est_cost_cached_usd", row.get("cost_cached_usd")))
        est_uncached = _opt_float(row.get("est_cost_uncached_usd", row.get("cost_uncached_usd")))
        est_savings = _opt_float(row.get("est_savings_usd", row.get("savings_usd")))
        reported = est_cached if cost_source == "reported" or pricing_status == "reported" else None
        provider_hint = str(row.get("provider") or row.get("tool") or "").strip() or None
        if provider_hint == "all":
            provider_hint = None
        contributions.append(_make_contribution(
            index,
            "unknown",
            str(row.get("canonical_model") or row.get("model") or "unknown"),
            provider_hint,
            None,
            (u_in, c_in, cw, cw_5m, cw_1h, out, reasoning, total),
            _as_int(row.get("call_count")),
            reported_cost_usd=reported,
            cost_cached_usd=est_cached,
            cost_uncached_usd=est_uncached,
            savings_usd=est_savings,
            cost_available=_opt_bool(row.get("cost_available")),
            pricing_status=pricing_status,
            cost_source=cost_source,
            explicit_session_count=_as_int(row.get("session_count")),
            assessment_raw_model=_opt_str(row.get("model")),
        ))
    return contributions


def _resolve_item_model(
    item: _Contribution,
    active_catalog: PricingCatalog,
    *,
    use_timestamp: bool = True,
    allow_unscoped_fallback: bool = False,
) -> tuple[str | None, PricingResolution]:
    provider = _infer_model_provider(item.raw_model, item.provider_hint)
    ts = item.timestamp if use_timestamp else None
    res = active_catalog.resolve(item.raw_model, provider, timestamp=ts)
    if allow_unscoped_fallback and res.status == "unknown" and provider is not None:
        fallback_res = active_catalog.resolve(item.raw_model, None, timestamp=ts)
        if fallback_res.status != "unknown":
            res = fallback_res
    return provider, res


def _canonical_token_signature(
    contributions: Iterable[_Contribution],
    active_catalog: PricingCatalog,
) -> dict[str, tuple[int, int, int, int, int]]:
    signature: dict[str, list[int]] = {}
    for item in contributions:
        _, res = _resolve_item_model(item, active_catalog, use_timestamp=False)
        key = res.canonical_model or item.raw_model.strip().casefold()
        bucket = signature.setdefault(key, [0, 0, 0, 0, 0])
        bucket[0] += item.uncached_input
        bucket[1] += item.cached_input
        bucket[2] += item.cache_write
        bucket[3] += item.output
        bucket[4] += item.total_tokens
    return {k: tuple(v) for k, v in signature.items()}  # type: ignore[return-value]


def _select_contributions(
    sessions: Sequence[Mapping[str, Any]] | None,
    models: Sequence[Mapping[str, Any]] | None,
    *,
    parents: Mapping[SessionKey, SessionKey] | None,
    catalog: PricingCatalog,
) -> tuple[list[_Contribution], str, bool]:
    session_list = [row for row in (sessions or ()) if isinstance(row, Mapping)]
    model_list = [row for row in (models or ()) if isinstance(row, Mapping)]

    if session_list:
        role_info = classify_session_roles(session_list, parents)
        session_contribs, has_events = _extract_session_contributions(
            session_list, role_info["roles"]
        )
        if not has_events and model_list:
            model_contribs = _extract_model_row_contributions(model_list)
            same_total = sum(c.total_tokens for c in session_contribs) == sum(
                c.total_tokens for c in model_contribs
            )
            if same_total and _canonical_token_signature(
                session_contribs, catalog
            ) != _canonical_token_signature(model_contribs, catalog):
                return model_contribs, "models", True
        return session_contribs, "sessions", False

    if model_list:
        return _extract_model_row_contributions(model_list), "models", False

    return [], "none", False


def _item_matches_target(
    item: _Contribution,
    item_provider: str | None,
    item_res: PricingResolution,
    target_raw: str,
    target_res: PricingResolution,
    target_constrained: bool,
) -> bool:
    if target_res.canonical_model is not None:
        if item_res.canonical_model != target_res.canonical_model:
            return False
        if target_constrained and target_res.provider is not None:
            return item_res.provider == target_res.provider
        if target_res.provider is not None and item_res.provider is not None:
            return item_res.provider == target_res.provider
        return True

    raw_match = item.raw_model.strip().casefold() == target_raw.strip().casefold()
    if raw_match and target_constrained and target_res.provider is not None:
        return normalize_provider(item_provider) == target_res.provider
    return raw_match


def _matches_source_model(
    item: _Contribution,
    source_raw: str,
    source_res: PricingResolution,
    source_constrained: bool,
    active_catalog: PricingCatalog,
) -> tuple[bool, PricingResolution]:
    item_provider, item_res = _resolve_item_model(
        item, active_catalog, allow_unscoped_fallback=True
    )
    matched = _item_matches_target(
        item, item_provider, item_res, source_raw, source_res, source_constrained
    )
    return matched, item_res


def _cost_tuple_from_item(
    item: _Contribution, cached_usd: float
) -> tuple[bool, float, float, float]:
    uncached = float(item.cost_uncached_usd) if item.cost_uncached_usd is not None else cached_usd
    savings = float(item.savings_usd) if item.savings_usd is not None else (uncached - cached_usd)
    return True, cached_usd, uncached, savings


def _price_contribution(
    item: _Contribution,
    target: PricingResolution,
    active_catalog: PricingCatalog,
    *,
    hypothetical: bool = False,
) -> tuple[bool, float, float, float]:
    tier = item.service_tier
    if hypothetical and tier == "ultrafast" and target.provider in ("openai", "codex"):
        if codex_tier_multiplier(target.canonical_model, tier, item.timestamp) is None:
            tier = None
    priced = calculate_event_cost_strict(
        target.canonical_model,
        item.uncached_input,
        item.cached_input,
        item.output,
        provider="codex" if item.codex_source and target.provider in ("openai", "codex") else target.provider,
        cache_write=item.cache_write,
        cache_write_5m=item.cache_write_5m,
        cache_write_1h=item.cache_write_1h,
        timestamp=item.timestamp,
        catalog=active_catalog,
        service_tier=tier,
        request_input_tokens=item.request_input_tokens if item.codex_source else None,
    )
    if priced.get("status") != "known" or priced.get("cost_cached_usd") is None:
        return False, 0.0, 0.0, 0.0
    return (
        True,
        float(priced["cost_cached_usd"]),
        float(priced["cost_uncached_usd"]),
        float(priced["savings_usd"]),
    )


def _resolve_baseline_cost(
    item: _Contribution,
    item_res: PricingResolution,
    active_catalog: PricingCatalog,
) -> tuple[bool, float, float, float]:
    """Return ``(known, cached_usd, uncached_usd, cache_savings_usd)`` without guessing."""
    if item.cost_available is False:
        return False, 0.0, 0.0, 0.0

    reported_cached = item.reported_cost_usd
    if reported_cached is None and (
        item.cost_source == "reported" or item.pricing_status == "reported"
    ):
        reported_cached = item.cost_cached_usd
    if reported_cached is not None:
        return _cost_tuple_from_item(item, float(reported_cached))

    status_marker = item.pricing_status or item.cost_source
    if status_marker in _UNPRICED_STATUSES or item_res.status != "known" or item_res.rates is None:
        return False, 0.0, 0.0, 0.0

    if item.cost_source == "mixed" and item.cost_cached_usd is not None:
        return _cost_tuple_from_item(item, float(item.cost_cached_usd))

    return _price_contribution(item, item_res, active_catalog)


def _record_excluded(
    excluded_by_reason: dict[str, _BucketAccumulator],
    excluded_total: _BucketAccumulator,
    excluded_models: set[str],
    reason: str,
    item: _Contribution,
) -> None:
    excluded_by_reason.setdefault(reason, _BucketAccumulator()).add_contribution(item)
    excluded_total.add_contribution(item)
    if reason in {"unknown_price", "unknown_source_price"}:
        excluded_models.add(item.raw_model)


def _finalize_excluded(
    excluded_total: _BucketAccumulator,
    excluded_by_reason: dict[str, _BucketAccumulator],
    excluded_models: set[str],
) -> dict[str, Any]:
    return {
        **excluded_total.token_summary(),
        "by_reason": {
            reason: acc.token_summary()
            for reason, acc in sorted(excluded_by_reason.items())
        },
        "models": sorted(excluded_models),
    }


def _model_descriptor(
    input_model: str | None,
    resolution: PricingResolution,
    *,
    include_rates: bool = False,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "input_model": input_model,
        "provider": resolution.provider,
        "canonical_model": resolution.canonical_model,
        "pricing_status": resolution.status,
    }
    if include_rates:
        data["rates"] = resolution.rates.as_dict() if resolution.rates is not None else None
    return data


def _build_simulation_result(
    *,
    ok: bool,
    status: str,
    reasons: list[str],
    role: str,
    source_model: str | None,
    source_res: PricingResolution,
    destination_model: str | None,
    dest_res: PricingResolution,
    is_identity: bool,
    lineage_available: bool,
    data_source: str,
    routed: _BucketAccumulator,
    untouched: _BucketAccumulator,
    excluded: dict[str, Any],
    cost_complete: bool,
    estimate: dict[str, Any] | None = None,
) -> dict[str, Any]:
    baseline_raw = routed.baseline_cost_usd + untouched.baseline_cost_usd
    simulated_raw = routed.simulated_cost_usd + untouched.simulated_cost_usd
    routed_delta = routed.baseline_cost_usd - routed.simulated_cost_usd
    is_task_estimate = estimate is not None and estimate.get("method") == "task"
    result: dict[str, Any] = {
        "ok": ok,
        "status": status,
        "reasons": reasons,
        "role": role,
        "source": _model_descriptor(source_model, source_res),
        "destination": _model_descriptor(destination_model, dest_res, include_rates=True),
        "is_identity": is_identity,
        "lineage_available": lineage_available,
        "data_source": data_source,
        "baseline_cost_usd": _round_usd(baseline_raw),
        "simulated_cost_usd": _round_usd(simulated_raw),
        "cost_delta_usd": _round_usd(simulated_raw - baseline_raw),
        "savings_usd": _round_usd(baseline_raw - simulated_raw),
        "savings_pct": _zero_safe_pct(baseline_raw - simulated_raw, baseline_raw),
        "cost_change_pct": _zero_safe_pct(simulated_raw - baseline_raw, baseline_raw),
        "cache_preservation": {
            "baseline_cost_uncached_usd": _round_usd(
                routed.baseline_uncached_usd + untouched.baseline_uncached_usd
            ),
            "simulated_cost_uncached_usd": None if is_task_estimate else _round_usd(
                routed.simulated_uncached_usd + untouched.simulated_uncached_usd
            ),
            "baseline_cache_savings_usd": _round_usd(
                routed.baseline_cache_savings_usd + untouched.baseline_cache_savings_usd
            ),
            "simulated_cache_savings_usd": None if is_task_estimate else _round_usd(
                routed.simulated_cache_savings_usd + untouched.simulated_cache_savings_usd
            ),
        },
        "routed": {
            **routed.token_summary(),
            "cache_hit_rate": cache_hit_rate(
                routed.uncached_input, routed.cached_input, routed.cache_write
            ),
            "baseline_cost_usd": _round_usd(routed.baseline_cost_usd),
            "simulated_cost_usd": _round_usd(routed.simulated_cost_usd),
            "savings_usd": _round_usd(routed_delta),
            "savings_pct": _zero_safe_pct(routed_delta, routed.baseline_cost_usd),
        },
        "untouched": {
            **untouched.token_summary(),
            "cost_usd": _round_usd(untouched.baseline_cost_usd),
        },
        "excluded": excluded,
        "cost_complete": cost_complete,
    }
    if estimate is not None:
        result["estimate"] = estimate
    return result


def list_simulation_models(
    sessions: Sequence[Mapping[str, Any]] | None = None,
    models: Sequence[Mapping[str, Any]] | None = None,
    *,
    parents: Mapping[SessionKey, SessionKey] | None = None,
    catalog: PricingCatalog | None = None,
) -> dict[str, Any]:
    """Discover observed source models and priced destination targets seen in the same usage."""
    active_catalog = catalog or PRICING_CATALOG
    contributions, _, _ = _select_contributions(
        sessions, models, parents=parents, catalog=active_catalog
    )

    source_entries: dict[tuple[str | None, str], dict[str, Any]] = {}
    destination_entries: dict[tuple[str, str], dict[str, Any]] = {}
    for item in contributions:
        inferred_provider, res = _resolve_item_model(item, active_catalog)
        canonical = res.canonical_model or item.raw_model
        provider = res.provider or normalize_provider(inferred_provider)
        key = (provider, canonical)
        entry = source_entries.setdefault(key, {
            "key": f"{provider or 'unknown'}|{canonical}",
            "provider": provider,
            "canonical_model": canonical,
            "pricing_status": res.status,
            "priced": res.priced,
            "total_tokens": 0,
            "call_count": 0,
            "roles": set(),
        })
        entry["total_tokens"] += item.total_tokens
        entry["call_count"] += item.call_count
        if item.session_role != "unknown":
            entry["roles"].add(item.session_role)

        # Destinations are the priced identities observed in this same usage window,
        # deduped across aliases by resolved (provider, canonical model).
        if res.priced and res.provider is not None and res.canonical_model is not None:
            dest_key = (res.provider, res.canonical_model)
            if dest_key not in destination_entries:
                catalog_entry = active_catalog.get_entry(res.provider, res.canonical_model)
                if catalog_entry is not None and catalog_entry.rates is not None:
                    destination_entries[dest_key] = {
                        "key": f"{res.provider}|{res.canonical_model}",
                        "provider": res.provider,
                        "canonical_model": res.canonical_model,
                        "rates": catalog_entry.rates.as_dict(),
                        "has_off_peak": catalog_entry.off_peak_rates is not None,
                    }

    source_models = [
        {**entry, "roles": sorted(entry["roles"])}
        for entry in sorted(source_entries.values(), key=lambda row: (-row["total_tokens"], row["key"]))
    ]
    destination_models = sorted(
        destination_entries.values(),
        key=lambda row: (row["provider"], row["canonical_model"]),
    )

    return {
        "source_models": source_models,
        "destination_models": destination_models,
    }


def _resolve_task_cost_estimate(
    *,
    task_index: TaskCostIndex[Mapping[str, Any]],
    is_identity: bool,
    matched_comparable: bool,
    all_routed_api_known: bool,
    source_canonical: str | None,
    dest_canonical: str,
    routed_api_cached: float,
    routed_api_uncached: float,
    routed_api_savings: float,
    routed_standard_cached: float,
    routed_destination_adjusted_cached: float,
    routed: _BucketAccumulator,
) -> dict[str, Any]:
    if is_identity:
        return _make_estimate(method="identity")
    if task_index.row_count == 0:
        return _make_estimate(method="tokens", reason="no_data")
    if not matched_comparable:
        return _make_estimate(method="tokens")
    if not all_routed_api_known:
        return _make_estimate(method="tokens", reason="unpriced")

    src_match = task_index.lookup(source_canonical) if source_canonical else None
    dest_match = task_index.lookup(dest_canonical)
    if src_match is None or dest_match is None:
        return _make_estimate(method="tokens", reason="unmatched")

    estimated_tasks = routed_standard_cached / src_match.cost_per_task
    routed_task_sim = routed_destination_adjusted_cached * (dest_match.cost_per_task / src_match.cost_per_task)

    routed.baseline_cost_usd = routed_api_cached
    routed.simulated_cost_usd = routed_task_sim
    routed.baseline_uncached_usd = routed_api_uncached
    routed.baseline_cache_savings_usd = routed_api_savings

    return _make_estimate(
        method="task",
        reason=None,
        source_name=src_match.name,
        destination_name=dest_match.name,
        source_cost_per_task=src_match.cost_per_task,
        destination_cost_per_task=dest_match.cost_per_task,
        estimated_tasks=0.0 if estimated_tasks == 0.0 else estimated_tasks,
    )


def simulate_model_routing(
    sessions: Sequence[Mapping[str, Any]] | None,
    models: Sequence[Mapping[str, Any]] | None = None,
    source_model: str | None = None,
    role: SimulationRole = "all",
    destination_model: str | None = None,
    *,
    parents: Mapping[SessionKey, SessionKey] | None = None,
    source_provider: str | None = None,
    destination_provider: str | None = None,
    catalog: PricingCatalog | None = None,
    task_cost_rows: Sequence[Mapping[str, Any]] = (),
    capability: CapabilityRequest | None = None,
) -> dict[str, Any]:
    """Simulate counterfactual spend when routing ``source_model`` usage to ``destination_model``."""
    active_catalog = catalog or PRICING_CATALOG
    source_res, source_constrained = resolve_model_target(
        source_model, source_provider, catalog=active_catalog
    )
    dest_res, _ = resolve_model_target(
        destination_model, destination_provider, catalog=active_catalog
    )
    is_identity = (
        source_res.canonical_model is not None
        and dest_res.canonical_model is not None
        and source_res.canonical_model == dest_res.canonical_model
        and source_res.provider == dest_res.provider
    )
    lineage_available = parents is not None
    assessment_raw_models: list[tuple[str | None, str]] = []
    assessment_baseline = 0.0
    assessment_baseline_known = True
    assessment_excluded = _BucketAccumulator()
    assessment_excluded_reasons: set[str] = set()

    contributions, data_source, used_models_fallback = _select_contributions(
        sessions, models, parents=parents, catalog=active_catalog
    )

    # Early structural and target checks before walking usage buckets.
    early_reasons: list[str] = []
    if role not in VALID_ROLES:
        early_reasons.append("invalid_role")
    if data_source == "none":
        early_reasons.append("no_usage_data")
    if not isinstance(source_model, str) or not source_model.strip():
        early_reasons.append("missing_source_model")
    elif source_res.status == "ambiguous" and not source_constrained:
        early_reasons.append("ambiguous_source_model")
    if not isinstance(destination_model, str) or not destination_model.strip():
        early_reasons.append("missing_destination_model")
    elif dest_res.status != "known" or dest_res.rates is None:
        early_reasons.append(f"{dest_res.status}_destination_model")
    if used_models_fallback and role in ("driver", "subagent"):
        early_reasons.append("stripped_mixed_model_sessions")
    if role in ("driver", "subagent") and not lineage_available:
        early_reasons.append("missing_lineage")

    def _result(
        *,
        ok: bool,
        status: str,
        reasons: list[str],
        routed_bucket: _BucketAccumulator,
        untouched_bucket: _BucketAccumulator,
        excluded: dict[str, Any],
        cost_complete: bool,
        estimate: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        result = _build_simulation_result(
            ok=ok,
            status=status,
            reasons=reasons,
            role=str(role),
            source_model=source_model,
            source_res=source_res,
            destination_model=destination_model,
            dest_res=dest_res,
            is_identity=is_identity,
            lineage_available=lineage_available,
            data_source=data_source,
            routed=routed_bucket,
            untouched=untouched_bucket,
            excluded=excluded,
            cost_complete=cost_complete,
            estimate=estimate,
        )
        if capability is not None:
            from src.parsers.routing_capability import assess_route

            source_name, _, _ = _split_provider_model(
                str(source_model or ""), source_provider, active_catalog
            )
            dest_name, _, _ = _split_provider_model(
                str(destination_model or ""), destination_provider, active_catalog
            )
            result["assessment"] = assess_route(
                capability,
                source_provider=source_res.provider or source_provider,
                source_model=source_name,
                destination_provider=dest_res.provider or destination_provider,
                destination_model=dest_name,
                raw_models=assessment_raw_models,
                baseline=assessment_baseline,
                baseline_known=assessment_baseline_known,
                reasons=[r for r in reasons if r in assessment_excluded_reasons] or reasons,
                routed=routed_bucket.has_usage,
                excluded=assessment_excluded.has_usage,
            )
        return result

    if early_reasons:
        excluded_total = _BucketAccumulator()
        excluded_by_reason: dict[str, _BucketAccumulator] = {}
        excluded_models: set[str] = set()
        reason_label = early_reasons[0]
        if capability is not None and "missing_lineage" in early_reasons:
            source_raw, _, _ = _split_provider_model(
                str(source_model or ""), source_provider, active_catalog
            )
        for item in contributions:
            if capability is not None and "missing_lineage" in early_reasons:
                item_provider, item_res = _resolve_item_model(
                    item, active_catalog, allow_unscoped_fallback=True
                )
                if _item_matches_target(
                    item, item_provider, item_res, source_raw, source_res, source_constrained
                ):
                    assessment_excluded.add_contribution(item)
            _record_excluded(excluded_by_reason, excluded_total, excluded_models, reason_label, item)
        return _result(
            ok=False,
            status="insufficient_input",
            reasons=early_reasons,
            routed_bucket=_BucketAccumulator(),
            untouched_bucket=_BucketAccumulator(),
            excluded=_finalize_excluded(excluded_total, excluded_by_reason, excluded_models),
            cost_complete=False,
        )

    routed = _BucketAccumulator()
    untouched = _BucketAccumulator()
    excluded_total = _BucketAccumulator()
    excluded_by_reason = {}
    excluded_models = set()

    from src.parsers.task_costs import TaskCostIndex

    task_index = TaskCostIndex() if is_identity else TaskCostIndex(task_cost_rows or ())
    has_task_rows = task_index.row_count > 0
    routed_api_cached = 0.0
    routed_api_uncached = 0.0
    routed_api_savings = 0.0
    routed_standard_cached = 0.0
    routed_destination_adjusted_cached = 0.0
    source_canonicals: set[str] = set()
    all_routed_api_known = True
    target_price_unavailable = False

    # Match raw (uncataloged) models on the bare name; the provider prefix is enforced separately.
    source_raw, _, _ = _split_provider_model(str(source_model), source_provider, active_catalog)
    for item in contributions:
        item_provider, item_res = _resolve_item_model(
            item, active_catalog, allow_unscoped_fallback=True
        )

        if role != "all" and item.session_role == "unknown":
            if capability is not None and _item_matches_target(
                item, item_provider, item_res, source_raw, source_res, source_constrained
            ):
                assessment_excluded.add_contribution(item)
                assessment_excluded_reasons.add("unknown_lineage")
            _record_excluded(excluded_by_reason, excluded_total, excluded_models, "unknown_lineage", item)
            continue

        matches_model = _item_matches_target(
            item, item_provider, item_res, source_raw, source_res, source_constrained
        )
        matches_role = role == "all" or item.session_role == role
        is_target = matches_model and matches_role

        baseline_known, base_cached, base_uncached, base_cache_savings = _resolve_baseline_cost(
            item, item_res, active_catalog
        )
        if not baseline_known:
            reason = "unknown_source_price" if is_target else "unknown_price"
            if capability is not None and is_target:
                assessment_excluded.add_contribution(item)
                assessment_excluded_reasons.add(reason)
            _record_excluded(excluded_by_reason, excluded_total, excluded_models, reason, item)
            continue

        if not is_target:
            untouched.add_contribution(item)
            untouched.add_costs(base_cached, base_uncached, base_cache_savings)
            continue

        if is_identity:
            sim_cached, sim_uncached, sim_cache_savings = (
                base_cached, base_uncached, base_cache_savings
            )
        else:
            sim_known, sim_cached, sim_uncached, sim_cache_savings = _price_contribution(
                item, dest_res, active_catalog, hypothetical=True
            )
            if not sim_known:
                target_price_unavailable = True
                if capability is not None:
                    assessment_excluded.add_contribution(item)
                    assessment_excluded_reasons.add("unknown_price")
                _record_excluded(excluded_by_reason, excluded_total, excluded_models, "unknown_price", item)
                continue
            if has_task_rows and all_routed_api_known:
                used_reported_or_mixed = (
                    item.reported_cost_usd is not None
                    or item.cost_source in ("reported", "mixed")
                    or item.pricing_status == "reported"
                )
                if not used_reported_or_mixed:
                    api_known, api_cached, api_uncached, api_savings = (
                        baseline_known, base_cached, base_uncached, base_cache_savings
                    )
                elif item_res.status == "known" and item_res.rates is not None:
                    api_known, api_cached, api_uncached, api_savings = _price_contribution(
                        item, item_res, active_catalog
                    )
                else:
                    api_known = False
                    api_cached = api_uncached = api_savings = 0.0

                if not api_known:
                    all_routed_api_known = False
                else:
                    # Benchmarks use Standard rates. Normalize each source
                    # contribution before applying the destination tier.
                    standard_known, standard_cached, _, _ = _price_contribution(
                        replace(item, service_tier=None, request_input_tokens=None), item_res, active_catalog
                    )
                    if not standard_known:
                        all_routed_api_known = False
                    else:
                        destination_multiplier = 1.0
                        if item.service_tier and dest_res.provider in ("openai", "codex"):
                            destination_multiplier = codex_tier_multiplier(
                                dest_res.canonical_model, item.service_tier, item.timestamp
                            ) or 1.0
                        if (item.codex_source and dest_res.provider in ("openai", "codex")
                                and dest_res.rates is not None
                                and codex_context_rates(dest_res.canonical_model, dest_res.rates, item.request_input_tokens) != dest_res.rates):
                            neutral_dest = replace(item, service_tier=None)
                            long_known, long_cost, _, _ = _price_contribution(
                                neutral_dest, dest_res, active_catalog, hypothetical=True
                            )
                            short_known, short_cost, _, _ = _price_contribution(
                                replace(neutral_dest, request_input_tokens=None), dest_res, active_catalog, hypothetical=True
                            )
                            if long_known and short_known and short_cost:
                                destination_multiplier *= long_cost / short_cost
                        routed_standard_cached += standard_cached
                        routed_destination_adjusted_cached += standard_cached * destination_multiplier
                    source_canonicals.add(
                        item_res.canonical_model or source_res.canonical_model or item.raw_model
                    )
                    routed_api_cached += api_cached
                    routed_api_uncached += api_uncached
                    routed_api_savings += api_savings

        if capability is not None:
            raw_model = item.assessment_raw_model or item.raw_model
            raw_name, _, _ = _split_provider_model(raw_model, item_provider, active_catalog)
            assessment_raw_models.append((item_res.provider or item_provider, raw_name))
            api_known, api_cached, _, _ = _price_contribution(item, item_res, active_catalog)
            if api_known:
                assessment_baseline += api_cached
            else:
                assessment_baseline_known = False

        routed.add_contribution(item)
        routed.add_costs(
            base_cached,
            base_uncached,
            base_cache_savings,
            sim_cached,
            sim_uncached,
            sim_cache_savings,
        )

    excluded_payload = _finalize_excluded(excluded_total, excluded_by_reason, excluded_models)
    runtime_reasons = [
        reason
        for reason in ("unknown_source_price", "unknown_price", "unknown_lineage")
        if reason in excluded_by_reason
    ]

    matched_comparable = routed.has_usage
    if ("unknown_source_price" in excluded_by_reason or target_price_unavailable) and not matched_comparable:
        return _result(
            ok=False,
            status="insufficient_input",
            reasons=runtime_reasons,
            routed_bucket=_BucketAccumulator(),
            untouched_bucket=untouched,
            excluded=excluded_payload,
            cost_complete=False,
        )

    if not matched_comparable:
        runtime_reasons.append("no_matching_usage")

    has_excluded = excluded_total.has_usage
    if has_excluded:
        status = "partial"
    elif not matched_comparable:
        status = "no_matching_usage"
    else:
        status = "ok"

    source_canonical = next(iter(source_canonicals)) if len(source_canonicals) == 1 else None
    estimate = _resolve_task_cost_estimate(
        task_index=task_index,
        is_identity=is_identity,
        matched_comparable=matched_comparable,
        all_routed_api_known=all_routed_api_known,
        source_canonical=source_canonical,
        dest_canonical=dest_res.canonical_model or str(destination_model),
        routed_api_cached=routed_api_cached,
        routed_api_uncached=routed_api_uncached,
        routed_api_savings=routed_api_savings,
        routed_standard_cached=routed_standard_cached,
        routed_destination_adjusted_cached=routed_destination_adjusted_cached,
        routed=routed,
    )

    return _result(
        ok=True,
        status=status,
        reasons=runtime_reasons,
        routed_bucket=routed,
        untouched_bucket=untouched,
        excluded=excluded_payload,
        cost_complete=not has_excluded,
        estimate=estimate,
    )


__all__ = [
    "SessionKey",
    "SimulationRole",
    "VALID_ROLES",
    "classify_session_roles",
    "list_simulation_models",
    "resolve_model_target",
    "simulate_model_routing",
]
