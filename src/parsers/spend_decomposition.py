"""Exact spend attribution decomposition between two usage periods."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from src.pricing import PRICING_CATALOG, PricingCatalog, PricingRates, _rounded_microdollars, codex_tier_multiplier

COMPONENT_KEYS: tuple[str, ...] = (
    "sessions",
    "calls_per_session",
    "tokens_per_call",
    "model_mix",
    "token_composition",
    "caching",
    "rate_tier",
    "other",
)

# Fixed UTC timestamps in Monday's peak and off-peak windows so catalog tier
# inspection is deterministic and independent of wall-clock time.
_PEAK_TIMESTAMP = "2026-12-07T02:00:00Z"
_OFF_PEAK_TIMESTAMP = "2026-12-07T12:00:00Z"

_UNPRICED_STATUSES = frozenset({"unpriced", "unknown", "ambiguous", "unavailable"})
_UNCERTAIN_SOURCES = frozenset({"reported", "mixed", "unavailable"})


@dataclass
class _ModelAggregate:
    key: str
    model_name: str
    provider: str | None
    uncached_input: int = 0
    cached_input: int = 0
    cache_write: int = 0
    output: int = 0
    total_tokens: int = 0
    call_count: int = 0
    est_cost_cached_usd: float = 0.0
    est_cost_uncached_usd: float = 0.0
    has_uncached_cost: bool = True
    unpriced: bool = False
    reliable_source: bool = True
    codex: bool = False
    rate_details: dict[str, Any] | None = None
    details_complete: bool = True


def _as_nonneg_int(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, parsed)


def _as_float(value: Any) -> float:
    if isinstance(value, bool) or value is None:
        return 0.0
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return parsed if math.isfinite(parsed) else 0.0


def _clean_zero(value: float) -> float:
    return 0.0 if value == 0.0 else value


def _fill_neutral_pair(a: float | None, b: float | None) -> tuple[float, float]:
    if a is None and b is None:
        return 0.0, 0.0
    if a is None:
        val = float(b)  # type: ignore[arg-type]
        return val, val
    if b is None:
        val = float(a)
        return val, val
    return float(a), float(b)


def _shapley_4factor(
    prev_factors: tuple[float, float, float, float],
    curr_factors: tuple[float, float, float, float],
) -> tuple[tuple[float, float, float, float], float]:
    """Exact symmetric 4-factor Shapley decomposition and blended-price volume weight."""
    contributions: list[float] = []
    volume_weight = 0.0
    for idx in range(4):
        j, k, m = (x for x in range(4) if x != idx)
        pj, pk, pm = prev_factors[j], prev_factors[k], prev_factors[m]
        cj, ck, cm = curr_factors[j], curr_factors[k], curr_factors[m]
        weight = (
            (pj * pk * pm + cj * ck * cm) / 4.0
            + (
                cj * pk * pm
                + pj * ck * pm
                + pj * pk * cm
                + cj * ck * pm
                + cj * pk * cm
                + pj * ck * cm
            )
            / 12.0
        )
        if idx == 3:
            volume_weight = weight
        contributions.append((curr_factors[idx] - prev_factors[idx]) * weight)
    return (contributions[0], contributions[1], contributions[2], contributions[3]), volume_weight


def _is_model_unpriced(model: Mapping[str, Any]) -> bool:
    if bool(model.get("unpriced")):
        return True
    if model.get("priced") is False or model.get("cost_available") is False:
        return True
    pricing_status = str(model.get("pricing_status") or "").strip().lower()
    if pricing_status in _UNPRICED_STATUSES:
        return True
    cost_source = str(model.get("cost_source") or "").strip().lower()
    return cost_source == "unavailable"


def _is_model_reliable_source(model: Mapping[str, Any]) -> bool:
    if _is_model_unpriced(model):
        return False
    pricing_status = str(model.get("pricing_status") or "").strip().lower()
    if pricing_status in {"reported", "mixed"}:
        return False
    cost_source = str(model.get("cost_source") or "").strip().lower()
    return cost_source not in _UNCERTAIN_SOURCES


def _model_identity(model: Mapping[str, Any]) -> str:
    raw_key = model.get("key")
    if isinstance(raw_key, str) and raw_key.strip():
        return raw_key.strip()
    provider = str(model.get("provider") or model.get("tool") or "unknown").strip() or "unknown"
    name = str(model.get("canonical_model") or model.get("model") or "unknown").strip() or "unknown"
    return f"{provider}|{name}"


def _resolve_provider_hint(model: Mapping[str, Any], key: str) -> str | None:
    provider = str(model.get("provider") or "").strip()
    if not provider or provider.lower() == "all":
        provider = str(model.get("tool") or "").strip()
    if (not provider or provider.lower() == "all") and "|" in key:
        provider = key.split("|", 1)[0].strip()
    if not provider or provider.lower() in {"all", "unknown"}:
        return None
    return provider


def _aggregate_period_models(
    models: Sequence[Mapping[str, Any]] | None,
) -> tuple[dict[str, _ModelAggregate], bool]:
    merged: dict[str, _ModelAggregate] = {}
    any_unpriced = False
    for row in models or ():
        if not isinstance(row, Mapping):
            continue
        key = _model_identity(row)
        model_name = str(row.get("canonical_model") or row.get("model") or "").strip()
        if not model_name and "|" in key:
            model_name = key.split("|", 1)[1].strip()
        provider = _resolve_provider_hint(row, key)
        unpriced = _is_model_unpriced(row)
        reliable = _is_model_reliable_source(row)
        if unpriced:
            any_unpriced = True

        agg = merged.get(key)
        if agg is None:
            agg = _ModelAggregate(key=key, model_name=model_name, provider=provider)
            merged[key] = agg

        agg.uncached_input += _as_nonneg_int(row.get("uncached_input"))
        agg.cached_input += _as_nonneg_int(row.get("cached_input"))
        agg.cache_write += _as_nonneg_int(row.get("cache_write"))
        agg.output += _as_nonneg_int(row.get("output"))
        agg.total_tokens += _as_nonneg_int(row.get("total_tokens"))
        agg.call_count += _as_nonneg_int(row.get("call_count"))
        agg.est_cost_cached_usd += _as_float(row.get("est_cost_cached_usd"))

        raw_uncached_cost = row.get("est_cost_uncached_usd")
        if raw_uncached_cost is None:
            agg.has_uncached_cost = False
        else:
            agg.est_cost_uncached_usd += _as_float(raw_uncached_cost)

        agg.unpriced = agg.unpriced or unpriced
        agg.reliable_source = agg.reliable_source and reliable
        agg.codex = agg.codex or str(row.get("tool") or "").lower() == "codex"
        details = row.get("_codex_rate_details")
        if isinstance(details, Mapping) and details.get("valid") and len(details.get("weighted", ())) == 4 and len(details.get("neutral", ())) == 4:
            if agg.rate_details is None:
                agg.rate_details = {"weighted": [0.0] * 4, "neutral": [0.0] * 4, "weight": 0, "uncached": 0.0}
            for name in ("weighted", "neutral"):
                for index, value in enumerate(details[name]):
                    agg.rate_details[name][index] += float(value)
            agg.rate_details["weight"] += int(details.get("weight") or 0)
            agg.rate_details["uncached"] += float(details.get("uncached") or 0.0)
        else:
            agg.details_complete = False

    return merged, any_unpriced


def _effective_write_rates(rates: PricingRates) -> tuple[float, float, float, float]:
    """Return (generic write, generic creation, 5m, 1h) rates as pricing.py bills them.

    An absent rate falls back through the same chain as ``_calculate_with_rates``
    and finally to the effective ``uncached_input`` rate; an explicit 0.0 is kept.
    """
    fallback = rates.uncached_input
    generic_write = rates.cache_write if rates.cache_write is not None else rates.cache_creation
    generic_creation = rates.cache_creation if rates.cache_creation is not None else rates.cache_write
    write_5m = rates.cache_write_5m if rates.cache_write_5m is not None else generic_write
    write_1h = rates.cache_write_1h if rates.cache_write_1h is not None else generic_creation
    return tuple(  # type: ignore[return-value]
        float(fallback if rate is None else rate) for rate in (generic_write, generic_creation, write_5m, write_1h)
    )


def _default_write_rate(rates: PricingRates) -> float:
    return _effective_write_rates(rates)[0]


def _write_rate_bounds(rates: PricingRates) -> tuple[float, float, float]:
    candidates = _effective_write_rates(rates)
    return candidates[0], min(candidates), max(candidates)


def _cost_for_rates(
    agg: _ModelAggregate,
    r_u: float,
    r_c: float,
    r_w: float,
    r_o: float,
) -> tuple[float, float]:
    cached_cost = (
        agg.uncached_input * r_u
        + agg.cached_input * r_c
        + agg.cache_write * r_w
        + agg.output * r_o
    ) / 1_000_000.0
    total_input = agg.uncached_input + agg.cached_input + agg.cache_write
    uncached_cost = (total_input * r_u + agg.output * r_o) / 1_000_000.0
    return cached_cost, uncached_cost


def _infer_effective_schedule(
    agg: _ModelAggregate,
    peak_rates: PricingRates,
    off_peak_rates: PricingRates | None,
) -> tuple[tuple[float, float, float, float], bool] | None:
    """Validate model costs against catalog rates and return per-token USD rates."""
    bucket_total = agg.uncached_input + agg.cached_input + agg.cache_write + agg.output
    if bucket_total <= 0 or bucket_total > agg.total_tokens:
        return None

    has_tier_rates = off_peak_rates is not None and off_peak_rates != peak_rates
    actual_cached = agg.est_cost_cached_usd
    calls = max(1, agg.call_count)

    if agg.codex and agg.details_complete and agg.rate_details and agg.rate_details["weight"]:
        buckets = (agg.uncached_input, agg.cached_input, agg.cache_write, agg.output)
        detail = agg.rate_details
        observed = sum(detail["weighted"])
        tol = max(1e-6 + 0.5e-6 * calls, 1e-4 * max(observed, abs(actual_cached)))
        uncached_ok = not agg.has_uncached_cost or abs(detail["uncached"] - agg.est_cost_uncached_usd) <= tol
        if abs(observed - actual_cached) <= tol and uncached_ok:
            schedule = tuple(
                detail["weighted"][i] / n if n else detail["neutral"][i] / detail["weight"]
                for i, n in enumerate(buckets)
            )
            return schedule, True

    # Bare model rows can establish an all-Fast schedule only when both
    # cached and uncached totals match it. Mixed tiers need event details.
    if agg.codex and agg.rate_details is None and agg.has_uncached_cost and off_peak_rates in (None, peak_rates):
        multiplier = codex_tier_multiplier(agg.model_name, "fast")
        # When Ultrafast exists, an aggregate averaging 2x can also be a mix
        # of Standard and Ultrafast; the event tiers are needed to distinguish it.
        if (multiplier is not None and multiplier != 1.0
                and codex_tier_multiplier(agg.model_name, "ultrafast") is None):
            rw = _default_write_rate(peak_rates)
            cached, uncached = _cost_for_rates(agg, peak_rates.uncached_input, peak_rates.cached_input, rw, peak_rates.output)
            tol = max(1e-6 + 0.5e-6 * calls, 1e-4 * max(abs(actual_cached), abs(uncached * multiplier)))
            if abs(actual_cached - cached * multiplier) <= tol and abs(agg.est_cost_uncached_usd - uncached * multiplier) <= tol:
                return tuple(rate * multiplier / 1_000_000.0 for rate in (peak_rates.uncached_input, peak_rates.cached_input, rw, peak_rates.output)), True

    if has_tier_rates:
        assert off_peak_rates is not None
        rw_peak = _default_write_rate(peak_rates)
        rw_off = _default_write_rate(off_peak_rates)
        c_peak, u_peak = _cost_for_rates(
            agg, peak_rates.uncached_input, peak_rates.cached_input, rw_peak, peak_rates.output
        )
        c_off, u_off = _cost_for_rates(
            agg, off_peak_rates.uncached_input, off_peak_rates.cached_input, rw_off, off_peak_rates.output
        )
        c_low, c_high = min(c_off, c_peak), max(c_off, c_peak)
        tol = max(1e-6 + 0.5e-6 * calls, 1e-4 * max(c_high, abs(actual_cached)))
        if actual_cached < c_low - tol or actual_cached > c_high + tol:
            return None

        if agg.has_uncached_cost:
            u_low, u_high = min(u_off, u_peak), max(u_off, u_peak)
            u_tol = max(1e-6 + 0.5e-6 * calls, 1e-4 * max(u_high, abs(agg.est_cost_uncached_usd)))
            if agg.est_cost_uncached_usd < u_low - u_tol or agg.est_cost_uncached_usd > u_high + u_tol:
                return None

        alpha = 0.0 if c_peak <= c_off else min(1.0, max(0.0, (c_peak - actual_cached) / (c_peak - c_off)))
        r_u = ((1.0 - alpha) * peak_rates.uncached_input + alpha * off_peak_rates.uncached_input) / 1_000_000.0
        r_c = ((1.0 - alpha) * peak_rates.cached_input + alpha * off_peak_rates.cached_input) / 1_000_000.0
        r_w = ((1.0 - alpha) * rw_peak + alpha * rw_off) / 1_000_000.0
        r_o = ((1.0 - alpha) * peak_rates.output + alpha * off_peak_rates.output) / 1_000_000.0
        return (r_u, r_c, r_w, r_o), True

    rw_default, rw_min, rw_max = _write_rate_bounds(peak_rates)
    c_min, u_peak = _cost_for_rates(agg, peak_rates.uncached_input, peak_rates.cached_input, rw_min, peak_rates.output)
    c_max, _ = _cost_for_rates(agg, peak_rates.uncached_input, peak_rates.cached_input, rw_max, peak_rates.output)
    tol = max(1e-6 + 0.5e-6 * calls, 1e-4 * max(c_max, abs(actual_cached)))
    if actual_cached < c_min - tol or actual_cached > c_max + tol:
        return None

    if agg.has_uncached_cost:
        u_tol = max(1e-6 + 0.5e-6 * calls, 1e-4 * max(u_peak, abs(agg.est_cost_uncached_usd)))
        if abs(agg.est_cost_uncached_usd - u_peak) > u_tol:
            return None

    rw_eff = rw_default
    if agg.cache_write > 0 and rw_max > rw_min:
        non_write = (
            agg.uncached_input * peak_rates.uncached_input
            + agg.cached_input * peak_rates.cached_input
            + agg.output * peak_rates.output
        )
        rw_implied = (actual_cached * 1_000_000.0 - non_write) / agg.cache_write
        rw_eff = min(rw_max, max(rw_min, rw_implied))

    return (
        peak_rates.uncached_input / 1_000_000.0,
        peak_rates.cached_input / 1_000_000.0,
        rw_eff / 1_000_000.0,
        peak_rates.output / 1_000_000.0,
    ), False


def _resolve_catalog_schedules(
    agg: _ModelAggregate,
    catalog: PricingCatalog,
) -> tuple[PricingRates, PricingRates | None] | None:
    peak_res = catalog.resolve(agg.model_name, agg.provider, timestamp=_PEAK_TIMESTAMP)
    if peak_res.status != "known" or peak_res.rates is None:
        return None
    off_res = catalog.resolve(agg.model_name, agg.provider, timestamp=_OFF_PEAK_TIMESTAMP)
    off_rates = off_res.rates if off_res.status == "known" else None
    return peak_res.rates, off_rates


def _decompose_model_rate_change(
    prev: _ModelAggregate,
    curr: _ModelAggregate,
    r_prev: float,
    r_curr: float,
    catalog: PricingCatalog,
) -> tuple[float, float, float, float]:
    """Split (r_curr - r_prev) into (token_composition, caching, rate_tier, other)."""
    delta_rate = r_curr - r_prev
    if not (prev.reliable_source and curr.reliable_source):
        return 0.0, 0.0, 0.0, delta_rate

    prev_catalog = _resolve_catalog_schedules(prev, catalog)
    curr_catalog = _resolve_catalog_schedules(curr, catalog)
    if prev_catalog is None or curr_catalog is None:
        return 0.0, 0.0, 0.0, delta_rate

    prev_inferred = _infer_effective_schedule(prev, *prev_catalog)
    curr_inferred = _infer_effective_schedule(curr, *curr_catalog)
    if prev_inferred is None or curr_inferred is None:
        return 0.0, 0.0, 0.0, delta_rate

    (ru_p, rc_p, rw_p, ro_p), prev_tiered = prev_inferred
    (ru_c, rc_c, rw_c, ro_c), curr_tiered = curr_inferred
    has_tier = prev_tiered or curr_tiered

    n_p = float(prev.total_tokens)
    n_c = float(curr.total_tokens)
    su_p, sc_p, sw_p, so_p = prev.uncached_input / n_p, prev.cached_input / n_p, prev.cache_write / n_p, prev.output / n_p
    su_c, sc_c, sw_c, so_c = curr.uncached_input / n_c, curr.cached_input / n_c, curr.cache_write / n_c, curr.output / n_c

    in_p = su_p + sc_p + sw_p
    in_c = su_c + sc_c + sw_c

    hc_p, hc_c = _fill_neutral_pair(sc_p / in_p if in_p > 0.0 else None, sc_c / in_c if in_c > 0.0 else None)
    hw_p, hw_c = _fill_neutral_pair(sw_p / in_p if in_p > 0.0 else None, sw_c / in_c if in_c > 0.0 else None)

    ru_bar = 0.5 * (ru_p + ru_c)
    rc_bar = 0.5 * (rc_p + rc_c)
    rw_bar = 0.5 * (rw_p + rw_c)
    ro_bar = 0.5 * (ro_p + ro_c)

    rin_p = ru_bar + hc_p * (rc_bar - ru_bar) + hw_p * (rw_bar - ru_bar)
    rin_c = ru_bar + hc_c * (rc_bar - ru_bar) + hw_c * (rw_bar - ru_bar)

    d_comp = (in_c - in_p) * 0.5 * (rin_p + rin_c) + (so_c - so_p) * ro_bar
    d_cache = 0.5 * (in_p + in_c) * (
        (hc_c - hc_p) * (rc_bar - ru_bar) + (hw_c - hw_p) * (rw_bar - ru_bar)
    )
    if has_tier:
        d_tier = (
            0.5 * (su_p + su_c) * (ru_c - ru_p)
            + 0.5 * (sc_p + sc_c) * (rc_c - rc_p)
            + 0.5 * (sw_p + sw_c) * (rw_c - rw_p)
            + 0.5 * (so_p + so_c) * (ro_c - ro_p)
        )
    else:
        d_tier = 0.0
        # For non-tiered models (e.g. Claude 5m vs 1h cache writes), write-rate
        # variation stays within caching rather than rate_tier.
        d_cache += 0.5 * (sw_p + sw_c) * (rw_c - rw_p)

    r_sched_p = su_p * ru_p + sc_p * rc_p + sw_p * rw_p + so_p * ro_p
    r_sched_c = su_c * ru_c + sc_c * rc_c + sw_c * rw_c + so_c * ro_c
    d_other = (r_curr - r_sched_c) - (r_prev - r_sched_p)
    return d_comp, d_cache, d_tier, d_other


def _decompose_blended_price(
    price_prev: float,
    price_curr: float,
    prev_models: Mapping[str, _ModelAggregate],
    curr_models: Mapping[str, _ModelAggregate],
    volume_weight: float,
    catalog: PricingCatalog,
) -> tuple[float, float, float, float, float]:
    """Split blended price delta into model_mix, token_composition, caching, rate_tier, other."""
    if volume_weight == 0.0 or price_curr == price_prev:
        return 0.0, 0.0, 0.0, 0.0, 0.0

    prev_total_tokens = sum(m.total_tokens for m in prev_models.values() if m.total_tokens > 0)
    curr_total_tokens = sum(m.total_tokens for m in curr_models.values() if m.total_tokens > 0)
    if prev_total_tokens <= 0 or curr_total_tokens <= 0:
        return 0.0, 0.0, 0.0, 0.0, volume_weight * (price_curr - price_prev)

    prev_mod_cost = sum(m.est_cost_cached_usd for m in prev_models.values() if m.total_tokens > 0)
    curr_mod_cost = sum(m.est_cost_cached_usd for m in curr_models.values() if m.total_tokens > 0)
    p_mod_prev = prev_mod_cost / prev_total_tokens
    p_mod_curr = curr_mod_cost / curr_total_tokens

    d_mix_rate = 0.0
    d_comp_rate = 0.0
    d_cache_rate = 0.0
    d_tier_rate = 0.0
    d_other_rate = (price_curr - p_mod_curr) - (price_prev - p_mod_prev)

    all_keys = sorted(set(prev_models.keys()) | set(curr_models.keys()))
    for key in all_keys:
        p_agg = prev_models.get(key)
        c_agg = curr_models.get(key)
        n_p = p_agg.total_tokens if p_agg is not None else 0
        n_c = c_agg.total_tokens if c_agg is not None else 0
        if n_p <= 0 and n_c <= 0:
            continue

        w_p = n_p / prev_total_tokens if n_p > 0 else 0.0
        w_c = n_c / curr_total_tokens if n_c > 0 else 0.0
        r_p = p_agg.est_cost_cached_usd / n_p if p_agg is not None and n_p > 0 else None
        r_c = c_agg.est_cost_cached_usd / n_c if c_agg is not None and n_c > 0 else None
        r_p_fill, r_c_fill = _fill_neutral_pair(r_p, r_c)

        d_mix_rate += (w_c - w_p) * 0.5 * (r_p_fill + r_c_fill)

        if p_agg is not None and c_agg is not None and n_p > 0 and n_c > 0:
            avg_w = 0.5 * (w_p + w_c)
            dc, dca, dt, do = _decompose_model_rate_change(p_agg, c_agg, r_p_fill, r_c_fill, catalog)
            d_comp_rate += avg_w * dc
            d_cache_rate += avg_w * dca
            d_tier_rate += avg_w * dt
            d_other_rate += avg_w * do

    return (
        volume_weight * d_mix_rate,
        volume_weight * d_comp_rate,
        volume_weight * d_cache_rate,
        volume_weight * d_tier_rate,
        volume_weight * d_other_rate,
    )


def _round_components_symmetric(raw: Mapping[str, float], delta: float) -> dict[str, float]:
    """Round components to 6 decimals reconciling to delta while preserving reversal symmetry."""
    target_micros = _rounded_microdollars(delta)
    micros_float = [raw[key] * 1_000_000.0 for key in COMPONENT_KEYS]
    rounded_micros = [int(round(val)) for val in micros_float]
    diff = target_micros - sum(rounded_micros)

    if diff != 0:
        errors = [micros_float[idx] - rounded_micros[idx] for idx in range(len(COMPONENT_KEYS))]
        candidates = [idx for idx, val in enumerate(micros_float) if abs(val) > 1e-9]
        if len(candidates) < abs(diff):
            candidates = list(range(len(COMPONENT_KEYS)))

        if diff > 0:
            candidates.sort(key=lambda idx: (-errors[idx], idx))
            step = 1
        else:
            candidates.sort(key=lambda idx: (errors[idx], idx))
            step = -1

        for pos in range(abs(diff)):
            rounded_micros[candidates[pos % len(candidates)]] += step

    return {
        key: _clean_zero(round(rounded_micros[idx] / 1_000_000.0, 6))
        for idx, key in enumerate(COMPONENT_KEYS)
    }


def decompose_spend(
    previous: Mapping[str, Any] | None,
    current: Mapping[str, Any] | None,
    previous_models: Sequence[Mapping[str, Any]] | None,
    current_models: Sequence[Mapping[str, Any]] | None,
    *,
    catalog: PricingCatalog | None = None,
) -> dict[str, Any]:
    """Decompose spend delta between two periods into additive USD drivers."""
    prev = previous if isinstance(previous, Mapping) else {}
    curr = current if isinstance(current, Mapping) else {}
    active_catalog = catalog or PRICING_CATALOG

    prev_sessions = _as_nonneg_int(prev.get("session_count"))
    curr_sessions = _as_nonneg_int(curr.get("session_count"))
    prev_calls = _as_nonneg_int(prev.get("call_count"))
    curr_calls = _as_nonneg_int(curr.get("call_count"))
    prev_tokens = _as_nonneg_int(prev.get("total_tokens"))
    curr_tokens = _as_nonneg_int(curr.get("total_tokens"))
    prev_cost = _as_float(prev.get("cost_cached_usd"))
    curr_cost = _as_float(curr.get("cost_cached_usd"))

    prev_agg_models, prev_unpriced = _aggregate_period_models(previous_models)
    curr_agg_models, curr_unpriced = _aggregate_period_models(current_models)

    cost_complete = not (
        prev_unpriced
        or curr_unpriced
        or prev.get("cost_complete") is False
        or curr.get("cost_complete") is False
        or _as_nonneg_int(prev.get("unpriced_model_count")) > 0
        or _as_nonneg_int(curr.get("unpriced_model_count")) > 0
    )

    s_p, s_c = float(prev_sessions), float(curr_sessions)
    a_p, a_c = _fill_neutral_pair(
        prev_calls / s_p if s_p > 0.0 else None,
        curr_calls / s_c if s_c > 0.0 else None,
    )
    t_p, t_c = _fill_neutral_pair(
        prev_tokens / float(prev_calls) if prev_calls > 0 else None,
        curr_tokens / float(curr_calls) if curr_calls > 0 else None,
    )
    p_p, p_c = _fill_neutral_pair(
        prev_cost / float(prev_tokens) if prev_tokens > 0 else None,
        curr_cost / float(curr_tokens) if curr_tokens > 0 else None,
    )

    (phi_sessions, phi_calls, phi_tokens, _phi_price), volume_weight = _shapley_4factor(
        (s_p, a_p, t_p, p_p),
        (s_c, a_c, t_c, p_c),
    )

    factored_prev = s_p * a_p * t_p * p_p
    factored_curr = s_c * a_c * t_c * p_c
    factored_residual = (curr_cost - factored_curr) - (prev_cost - factored_prev)

    model_mix, token_comp, caching, rate_tier, price_other = _decompose_blended_price(
        p_p,
        p_c,
        prev_agg_models,
        curr_agg_models,
        volume_weight,
        active_catalog,
    )

    raw_components = {
        "sessions": phi_sessions,
        "calls_per_session": phi_calls,
        "tokens_per_call": phi_tokens,
        "model_mix": model_mix,
        "token_composition": token_comp,
        "caching": caching,
        "rate_tier": rate_tier,
        "other": price_other + factored_residual,
    }
    components = _round_components_symmetric(raw_components, curr_cost - prev_cost)
    return {
        "components": components,
        "cost_complete": cost_complete,
    }


__all__ = ["COMPONENT_KEYS", "decompose_spend"]
