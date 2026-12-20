"""Tests for exact spend attribution decomposition."""

from __future__ import annotations

import pytest

from src.parsers.aggregator import (
    _aggregate_models,
    _refresh_estimated_session_cost,
    _sum_comparison_metrics,
)
from src.parsers.contracts import CostEstimate, TokenUsage, UsageEvent, UsageSession
from src.parsers.spend_decomposition import decompose_spend
from src.pricing import PRICING_CATALOG, PricingCatalog, PricingEntry, PricingRates, calculate_cost_strict

COMPONENT_KEYS = (
    "sessions",
    "calls_per_session",
    "tokens_per_call",
    "model_mix",
    "token_composition",
    "caching",
    "rate_tier",
    "other",
)


def _summary(
    sessions: int,
    calls: int,
    tokens: int,
    cost: float,
    **extra: object,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "session_count": sessions,
        "call_count": calls,
        "total_tokens": tokens,
        "cost_cached_usd": round(cost, 6),
    }
    payload.update(extra)
    return payload


def _known_model_row(
    model: str,
    provider: str,
    *,
    uncached_input: int,
    cached_input: int = 0,
    cache_write: int = 0,
    cache_write_5m: int = 0,
    cache_write_1h: int = 0,
    output: int = 0,
    call_count: int = 1,
    session_count: int = 1,
    timestamp: str | None = None,
    catalog: PricingCatalog | None = None,
) -> dict[str, object]:
    resolved = (catalog or PRICING_CATALOG).resolve(model, provider, timestamp=timestamp)
    assert resolved.status == "known", f"expected known model for {model}/{provider}"
    cost = calculate_cost_strict(
        model,
        uncached_input,
        cached_input,
        output,
        provider=provider,
        cache_write=cache_write,
        cache_write_5m=cache_write_5m,
        cache_write_1h=cache_write_1h,
        timestamp=timestamp,
        catalog=catalog,
    )
    total_input = uncached_input + cached_input + cache_write
    total_tokens = total_input + output
    canonical = resolved.canonical_model or model
    return {
        "key": f"{resolved.provider}|{canonical}",
        "model": canonical,
        "canonical_model": canonical,
        "provider": resolved.provider,
        "tool": provider,
        "call_count": call_count,
        "session_count": session_count,
        "uncached_input": uncached_input,
        "cached_input": cached_input,
        "cache_write": cache_write,
        "total_input": total_input,
        "output": output,
        "reasoning_output": 0,
        "total_tokens": total_tokens,
        "est_cost_cached_usd": cost["cost_cached_usd"],
        "est_cost_uncached_usd": cost["cost_uncached_usd"],
        "est_savings_usd": cost["savings_usd"],
        "pricing_status": "known",
        "cost_source": "estimated",
        "cost_available": True,
        "priced": True,
        "unpriced": False,
    }


def _assert_reconciles_and_reversible(
    previous: dict[str, object],
    current: dict[str, object],
    previous_models: list[dict[str, object]],
    current_models: list[dict[str, object]],
) -> dict[str, object]:
    forward = decompose_spend(previous, current, previous_models, current_models)
    reverse = decompose_spend(current, previous, current_models, previous_models)

    assert set(forward.keys()) == {"components", "cost_complete"}
    assert set(forward["components"].keys()) == set(COMPONENT_KEYS)
    assert isinstance(forward["cost_complete"], bool)
    assert forward["cost_complete"] == reverse["cost_complete"]

    delta = round(float(current["cost_cached_usd"]) - float(previous["cost_cached_usd"]), 6)
    total = round(sum(forward["components"].values()), 6)
    assert total == delta

    for key in COMPONENT_KEYS:
        assert forward["components"][key] == pytest.approx(-reverse["components"][key], abs=0.0)

    return forward


def test_isolates_volume_drivers_independently():
    base_model = _known_model_row(
        "Claude Sonnet 4.6",
        "claude",
        uncached_input=800_000,
        output=200_000,
        call_count=10,
        session_count=2,
    )
    base_cost = float(base_model["est_cost_cached_usd"])  # 5.40
    prev = _summary(2, 10, 1_000_000, base_cost)

    # 1. Sessions only (2 -> 4 sessions, same calls/session=5, tokens/call=100k, same mix)
    m_sessions = {**base_model, "uncached_input": 1_600_000, "total_input": 1_600_000, "output": 400_000,
                  "total_tokens": 2_000_000, "call_count": 20, "session_count": 4,
                  "est_cost_cached_usd": base_cost * 2, "est_cost_uncached_usd": base_cost * 2}
    res_s = _assert_reconciles_and_reversible(prev, _summary(4, 20, 2_000_000, base_cost * 2), [base_model], [m_sessions])
    assert res_s["components"]["sessions"] == pytest.approx(base_cost, abs=1e-6)
    for k in COMPONENT_KEYS:
        if k != "sessions":
            assert res_s["components"][k] == 0.0

    # 2. Calls per session only (5 -> 10 calls/session, same sessions=2, tokens/call=100k)
    res_a = _assert_reconciles_and_reversible(prev, _summary(2, 20, 2_000_000, base_cost * 2), [base_model], [m_sessions])
    assert res_a["components"]["calls_per_session"] == pytest.approx(base_cost, abs=1e-6)
    for k in COMPONENT_KEYS:
        if k != "calls_per_session":
            assert res_a["components"][k] == 0.0

    # 3. Tokens per call only (100k -> 200k tokens/call, same sessions=2, calls=10)
    m_tpc = {**m_sessions, "call_count": 10, "session_count": 2}
    res_t = _assert_reconciles_and_reversible(prev, _summary(2, 10, 2_000_000, base_cost * 2), [base_model], [m_tpc])
    assert res_t["components"]["tokens_per_call"] == pytest.approx(base_cost, abs=1e-6)
    for k in COMPONENT_KEYS:
        if k != "tokens_per_call":
            assert res_t["components"][k] == 0.0


def test_isolates_model_mix_only():
    # Previous: 80% gpt-5.6-luna, 20% Claude Sonnet 4.6
    # Current:  20% gpt-5.6-luna, 80% Claude Sonnet 4.6
    # Each model keeps identical bucket ratios and volume (1 session, 10 calls, 1M tokens).
    p_luna = _known_model_row("gpt-5.6-luna", "codex", uncached_input=640_000, output=160_000, call_count=8)
    p_sonnet = _known_model_row("Claude Sonnet 4.6", "claude", uncached_input=160_000, output=40_000, call_count=2)
    c_luna = _known_model_row("gpt-5.6-luna", "codex", uncached_input=160_000, output=40_000, call_count=2)
    c_sonnet = _known_model_row("Claude Sonnet 4.6", "claude", uncached_input=640_000, output=160_000, call_count=8)

    prev_cost = round(float(p_luna["est_cost_cached_usd"]) + float(p_sonnet["est_cost_cached_usd"]), 6)
    curr_cost = round(float(c_luna["est_cost_cached_usd"]) + float(c_sonnet["est_cost_cached_usd"]), 6)

    res = _assert_reconciles_and_reversible(
        _summary(1, 10, 1_000_000, prev_cost),
        _summary(1, 10, 1_000_000, curr_cost),
        [p_luna, p_sonnet],
        [c_luna, c_sonnet],
    )
    assert res["cost_complete"] is True
    assert res["components"]["model_mix"] == pytest.approx(round(curr_cost - prev_cost, 6), abs=1e-6)
    for k in COMPONENT_KEYS:
        if k != "model_mix":
            assert res["components"][k] == 0.0


def test_isolates_token_composition_only():
    # Claude Sonnet 4.6: uncached_input=$3/1M, output=$15/1M.
    # Shift from 90% input / 10% output ($4.20) to 50% input / 50% output ($9.00).
    p_mod = _known_model_row("Claude Sonnet 4.6", "claude", uncached_input=900_000, output=100_000, call_count=10)
    c_mod = _known_model_row("Claude Sonnet 4.6", "claude", uncached_input=500_000, output=500_000, call_count=10)

    res = _assert_reconciles_and_reversible(
        _summary(1, 10, 1_000_000, float(p_mod["est_cost_cached_usd"])),
        _summary(1, 10, 1_000_000, float(c_mod["est_cost_cached_usd"])),
        [p_mod],
        [c_mod],
    )
    assert res["components"]["token_composition"] == pytest.approx(4.80, abs=1e-6)
    for k in COMPONENT_KEYS:
        if k != "token_composition":
            assert res["components"][k] == 0.0


def test_token_composition_at_constant_cache_hit_rate():
    # Cache hit rate is 50% of input in both periods, while input/output shifts from 80/20 to 40/60.
    p_mod = _known_model_row(
        "Claude Sonnet 4.6", "claude", uncached_input=400_000, cached_input=400_000, output=200_000, call_count=10
    )
    c_mod = _known_model_row(
        "Claude Sonnet 4.6", "claude", uncached_input=200_000, cached_input=200_000, output=600_000, call_count=10
    )
    expected_delta = round(float(c_mod["est_cost_cached_usd"]) - float(p_mod["est_cost_cached_usd"]), 6)

    res = _assert_reconciles_and_reversible(
        _summary(1, 10, 1_000_000, float(p_mod["est_cost_cached_usd"])),
        _summary(1, 10, 1_000_000, float(c_mod["est_cost_cached_usd"])),
        [p_mod],
        [c_mod],
    )
    assert res["components"]["caching"] == 0.0
    assert res["components"]["token_composition"] == pytest.approx(expected_delta, abs=1e-6)


def test_isolates_caching_reads_and_writes():
    # Same total input (800k) and output (200k), caching changes from 0 to 400k read + 100k write.
    p_mod = _known_model_row("Claude Sonnet 4.6", "claude", uncached_input=800_000, output=200_000, call_count=10)
    c_mod = _known_model_row(
        "Claude Sonnet 4.6",
        "claude",
        uncached_input=300_000,
        cached_input=400_000,
        cache_write=100_000,
        output=200_000,
        call_count=10,
    )
    # Delta = -400k*(3.00-0.30)/1e6 + 100k*(3.75-3.00)/1e6 = -1.08 + 0.075 = -1.005
    res = _assert_reconciles_and_reversible(
        _summary(1, 10, 1_000_000, float(p_mod["est_cost_cached_usd"])),
        _summary(1, 10, 1_000_000, float(c_mod["est_cost_cached_usd"])),
        [p_mod],
        [c_mod],
    )
    assert res["components"]["caching"] == pytest.approx(-1.005, abs=1e-6)
    for k in COMPONENT_KEYS:
        if k != "caching":
            assert res["components"][k] == 0.0

    # 5m cache write -> 1h cache write TTL change on identical cache_write bucket
    p_5m = _known_model_row(
        "Claude Sonnet 4.6",
        "claude",
        uncached_input=700_000,
        cache_write=100_000,
        cache_write_5m=100_000,
        output=200_000,
        call_count=10,
    )
    c_1h = _known_model_row(
        "Claude Sonnet 4.6",
        "claude",
        uncached_input=700_000,
        cache_write=100_000,
        cache_write_1h=100_000,
        output=200_000,
        call_count=10,
    )
    res_ttl = _assert_reconciles_and_reversible(
        _summary(1, 10, 1_000_000, float(p_5m["est_cost_cached_usd"])),
        _summary(1, 10, 1_000_000, float(c_1h["est_cost_cached_usd"])),
        [p_5m],
        [c_1h],
    )
    assert res_ttl["components"]["caching"] == pytest.approx(0.225, abs=1e-6)
    for k in COMPONENT_KEYS:
        if k != "caching":
            assert res_ttl["components"][k] == 0.0


_SPARSE_BASE = {"uncached_input": 2.0, "cached_input": 0.2, "output": 10.0}


@pytest.mark.parametrize(
    ("write_rates", "writes", "expected_write_rate"),
    [
        pytest.param({}, {"cache_write": 100_000}, 2.0, id="generic-missing-uses-uncached"),
        pytest.param({"cache_write": 0.0}, {"cache_write": 100_000}, 0.0, id="generic-explicit-zero"),
        pytest.param({"cache_write_5m": 2.5}, {"cache_write_5m": 100_000}, 2.5, id="5m-explicit"),
        pytest.param({"cache_write_5m": 2.5}, {"cache_write_1h": 100_000}, 2.0, id="1h-missing-uses-uncached"),
        pytest.param({"cache_write_1h": 4.0}, {"cache_write_5m": 100_000}, 2.0, id="5m-missing-uses-uncached"),
        pytest.param({"cache_write_1h": 0.0}, {"cache_write_1h": 100_000}, 0.0, id="1h-explicit-zero"),
    ],
)
def test_missing_write_price_falls_back_to_uncached_input_like_pricing(write_rates, writes, expected_write_rate):
    catalog = PricingCatalog(
        [PricingEntry("codex", "sparse-write-model", PricingRates(**_SPARSE_BASE, **write_rates))]
    )
    p_mod = _known_model_row(
        "sparse-write-model", "codex", uncached_input=800_000, output=200_000, call_count=10, catalog=catalog
    )
    c_mod = _known_model_row(
        "sparse-write-model",
        "codex",
        uncached_input=300_000,
        cached_input=400_000,
        output=200_000,
        call_count=10,
        cache_write=max(writes.values()),
        catalog=catalog,
        **{k: v for k, v in writes.items() if k != "cache_write"},
    )
    # Reads save 400k*(2.0-0.2); writes cost expected_write_rate instead of the 2.0 baseline.
    expected = -400_000 * (2.0 - 0.2) / 1e6 + 100_000 * (expected_write_rate - 2.0) / 1e6
    forward = decompose_spend(
        _summary(1, 10, 1_000_000, float(p_mod["est_cost_cached_usd"])),
        _summary(1, 10, 1_000_000, float(c_mod["est_cost_cached_usd"])),
        [p_mod],
        [c_mod],
        catalog=catalog,
    )
    assert forward["components"]["caching"] == pytest.approx(expected, abs=1e-6)
    assert forward["components"]["other"] == 0.0
    assert round(sum(forward["components"].values()), 6) == round(
        float(c_mod["est_cost_cached_usd"]) - float(p_mod["est_cost_cached_usd"]), 6
    )


def test_isolates_rate_tier_deepseek_peak_to_off_peak():
    peak_ts = "2026-12-07T02:00:00Z"  # Monday 02:00 UTC -> peak
    off_ts = "2026-12-07T12:00:00Z"   # Monday 12:00 UTC -> off-peak

    p_mod = _known_model_row(
        "deepseek-v4-flash",
        "deepseek",
        uncached_input=400_000,
        cached_input=400_000,
        output=200_000,
        call_count=10,
        timestamp=peak_ts,
    )
    c_mod = _known_model_row(
        "deepseek-v4-flash",
        "deepseek",
        uncached_input=400_000,
        cached_input=400_000,
        output=200_000,
        call_count=10,
        timestamp=off_ts,
    )
    expected_delta = round(float(c_mod["est_cost_cached_usd"]) - float(p_mod["est_cost_cached_usd"]), 6)

    res = _assert_reconciles_and_reversible(
        _summary(1, 10, 1_000_000, float(p_mod["est_cost_cached_usd"])),
        _summary(1, 10, 1_000_000, float(c_mod["est_cost_cached_usd"])),
        [p_mod],
        [c_mod],
    )
    assert res["components"]["rate_tier"] == pytest.approx(expected_delta, abs=1e-6)
    for k in COMPONENT_KEYS:
        if k != "rate_tier":
            assert res["components"][k] == 0.0


def test_uncertain_price_history_and_reported_costs_go_to_other():
    # Historical price mismatch on a non-tiered catalog model must go to `other`,
    # never fabricated into token_composition / caching / rate_tier.
    p_hist = _known_model_row("gpt-4o", "codex", uncached_input=800_000, output=200_000, call_count=10)
    p_hist["est_cost_cached_usd"] = 8.00  # historical custom rate instead of catalog $4.00
    p_hist["est_cost_uncached_usd"] = 8.00
    c_now = _known_model_row("gpt-4o", "codex", uncached_input=500_000, output=500_000, call_count=10)

    res_hist = _assert_reconciles_and_reversible(
        _summary(1, 10, 1_000_000, 8.00),
        _summary(1, 10, 1_000_000, float(c_now["est_cost_cached_usd"])),
        [p_hist],
        [c_now],
    )
    assert res_hist["components"]["other"] == pytest.approx(float(c_now["est_cost_cached_usd"]) - 8.00, abs=1e-6)
    assert res_hist["components"]["token_composition"] == 0.0
    assert res_hist["components"]["caching"] == 0.0
    assert res_hist["components"]["rate_tier"] == 0.0

    # Reported cost change on same model/volume goes to `other`.
    p_rep = {**_known_model_row("Claude Sonnet 4.6", "claude", uncached_input=800_000, output=200_000),
             "pricing_status": "reported", "cost_source": "reported", "est_cost_cached_usd": 3.00, "est_cost_uncached_usd": 3.00}
    c_rep = {**_known_model_row("Claude Sonnet 4.6", "claude", uncached_input=400_000, output=600_000),
             "pricing_status": "reported", "cost_source": "reported", "est_cost_cached_usd": 5.00, "est_cost_uncached_usd": 5.00}

    res_rep = _assert_reconciles_and_reversible(
        _summary(1, 1, 1_000_000, 3.00),
        _summary(1, 1, 1_000_000, 5.00),
        [p_rep],
        [c_rep],
    )
    assert res_rep["cost_complete"] is True
    assert res_rep["components"]["other"] == pytest.approx(2.00, abs=1e-6)
    assert res_rep["components"]["token_composition"] == 0.0


def test_zero_empty_to_active_and_disjoint_periods():
    # Both periods completely empty
    empty = _summary(0, 0, 0, 0.0)
    res_empty = _assert_reconciles_and_reversible(empty, empty, [], [])
    assert res_empty["cost_complete"] is True
    assert all(v == 0.0 for v in res_empty["components"].values())

    # Empty-to-active attributes 100% of spend to `sessions`
    m_act = _known_model_row("Claude Sonnet 4.6", "claude", uncached_input=800_000, output=200_000, call_count=12, session_count=3)
    active = _summary(3, 12, 1_000_000, float(m_act["est_cost_cached_usd"]))
    res_e2a = _assert_reconciles_and_reversible(empty, active, [], [m_act])
    assert res_e2a["components"]["sessions"] == pytest.approx(float(m_act["est_cost_cached_usd"]), abs=1e-6)
    for k in COMPONENT_KEYS:
        if k != "sessions":
            assert res_e2a["components"][k] == 0.0

    # Active sessions with zero calls -> active calls attributes to calls_per_session
    zero_calls = _summary(3, 0, 0, 0.0)
    res_c2a = _assert_reconciles_and_reversible(zero_calls, active, [], [m_act])
    assert res_c2a["components"]["calls_per_session"] == pytest.approx(float(m_act["est_cost_cached_usd"]), abs=1e-6)
    for k in COMPONENT_KEYS:
        if k != "calls_per_session":
            assert res_c2a["components"][k] == 0.0

    # Disjoint models (Model A in previous, Model B in current, same volume)
    m_a = _known_model_row("gpt-5.6-luna", "codex", uncached_input=800_000, output=200_000, call_count=5)
    m_b = _known_model_row("Claude Sonnet 4.6", "claude", uncached_input=200_000, cached_input=600_000, output=200_000, call_count=5)
    delta_disjoint = round(float(m_b["est_cost_cached_usd"]) - float(m_a["est_cost_cached_usd"]), 6)
    res_disjoint = _assert_reconciles_and_reversible(
        _summary(1, 5, 1_000_000, float(m_a["est_cost_cached_usd"])),
        _summary(1, 5, 1_000_000, float(m_b["est_cost_cached_usd"])),
        [m_a],
        [m_b],
    )
    assert res_disjoint["components"]["model_mix"] == pytest.approx(delta_disjoint, abs=1e-6)
    for k in COMPONENT_KEYS:
        if k != "model_mix":
            assert res_disjoint["components"][k] == 0.0


def test_partial_pricing_and_unpriced_models():
    unpriced_prev = {
        "key": "custom|mystery-model",
        "model": "mystery-model",
        "canonical_model": "mystery-model",
        "provider": "custom",
        "tool": "custom",
        "call_count": 5,
        "session_count": 1,
        "uncached_input": 400_000,
        "cached_input": 0,
        "cache_write": 0,
        "total_input": 400_000,
        "output": 100_000,
        "total_tokens": 500_000,
        "est_cost_cached_usd": 0.0,
        "est_cost_uncached_usd": 0.0,
        "est_savings_usd": 0.0,
        "pricing_status": "unknown",
        "cost_source": "unavailable",
        "cost_available": False,
        "priced": False,
        "unpriced": True,
    }
    priced_prev = _known_model_row("gpt-5.6-luna", "codex", uncached_input=400_000, output=100_000, call_count=5)
    priced_curr = _known_model_row("gpt-5.6-luna", "codex", uncached_input=640_000, output=160_000, call_count=8)
    unpriced_curr = {
        **unpriced_prev,
        "call_count": 2,
        "uncached_input": 160_000,
        "total_input": 160_000,
        "output": 40_000,
        "total_tokens": 200_000,
    }

    res_partial = _assert_reconciles_and_reversible(
        _summary(1, 10, 1_000_000, float(priced_prev["est_cost_cached_usd"])),
        _summary(1, 10, 1_000_000, float(priced_curr["est_cost_cached_usd"])),
        [priced_prev, unpriced_prev],
        [priced_curr, unpriced_curr],
    )
    assert res_partial["cost_complete"] is False

    # Same model partially priced ("mixed" with unpriced=True) -> priced ("known"): goes to `other`.
    mixed_prev = {
        **_known_model_row("Claude Sonnet 4.6", "claude", uncached_input=400_000, output=100_000, call_count=5),
        "uncached_input": 800_000,
        "total_input": 800_000,
        "output": 200_000,
        "total_tokens": 1_000_000,
        "call_count": 10,
        "pricing_status": "mixed",
        "cost_source": "mixed",
        "cost_available": False,
        "priced": False,
        "unpriced": True,
    }
    known_curr = _known_model_row("Claude Sonnet 4.6", "claude", uncached_input=800_000, output=200_000, call_count=10)
    res_mixed = _assert_reconciles_and_reversible(
        _summary(1, 10, 1_000_000, float(mixed_prev["est_cost_cached_usd"])),
        _summary(1, 10, 1_000_000, float(known_curr["est_cost_cached_usd"])),
        [mixed_prev],
        [known_curr],
    )
    assert res_mixed["cost_complete"] is False
    expected_diff = round(float(known_curr["est_cost_cached_usd"]) - float(mixed_prev["est_cost_cached_usd"]), 6)
    assert res_mixed["components"]["other"] == pytest.approx(expected_diff, abs=1e-6)
    assert res_mixed["components"]["token_composition"] == 0.0


def test_combined_drivers_and_rounding_reconciliation_with_aggregator():
    def _build_session(
        sid: str,
        tool: str,
        model: str,
        events_spec: list[tuple[int, int, int, int, str]],
    ) -> dict[str, object]:
        events = []
        for idx, (u_in, c_in, w_in, out, ts) in enumerate(events_spec):
            events.append(UsageEvent(
                timestamp=ts,
                model=model,
                event_id=f"{sid}-e{idx}",
                usage=TokenUsage(
                    input_tokens=u_in + c_in,
                    cached_input_tokens=c_in,
                    cache_write_tokens=w_in,
                    output_tokens=out,
                    total_tokens=u_in + c_in + w_in + out,
                ),
            ))
        session = UsageSession(
            id=sid,
            tool=tool,
            model=model,
            created_at=events_spec[0][4],
            call_count=len(events),
            usage=TokenUsage(
                input_tokens=sum(e.usage.input_tokens for e in events),
                cached_input_tokens=sum(e.usage.cached_input_tokens for e in events),
                cache_write_tokens=sum(e.usage.cache_write_tokens for e in events),
                output_tokens=sum(e.usage.output_tokens for e in events),
                total_tokens=sum(e.usage.total_tokens for e in events),
            ),
            events=events,
            cost=CostEstimate(),
        )
        _refresh_estimated_session_cost(session)
        return session.to_legacy_dict()

    prev_sessions = [
        _build_session("p1", "claude-code", "Claude Sonnet 4.6", [
            (1234, 567, 111, 222, "2026-12-01T10:00:00Z"),
            (2345, 678, 0, 333, "2026-12-01T10:05:00Z"),
        ]),
        _build_session("p2", "deepseek", "deepseek-v4-flash", [
            (1111, 2222, 0, 444, "2026-12-01T02:30:00Z"),  # peak
        ]),
    ]
    curr_sessions = [
        _build_session("c1", "claude-code", "Claude Sonnet 4.6", [
            (500, 3000, 200, 900, "2026-12-08T10:00:00Z"),
            (700, 4000, 300, 1100, "2026-12-08T10:05:00Z"),
            (900, 2500, 0, 1200, "2026-12-08T10:10:00Z"),
        ]),
        _build_session("c2", "deepseek", "deepseek-v4-flash", [
            (1500, 4500, 0, 800, "2026-12-08T12:30:00Z"),  # off-peak
        ]),
        _build_session("c3", "codex", "gpt-5.6-luna", [
            (10000, 5000, 0, 2000, "2026-12-08T14:00:00Z"),
        ]),
    ]

    prev_models = _aggregate_models(prev_sessions, "all")
    curr_models = _aggregate_models(curr_sessions, "all")
    prev_summary = {**_sum_comparison_metrics(prev_sessions), "session_count": len(prev_sessions)}
    curr_summary = {**_sum_comparison_metrics(curr_sessions), "session_count": len(curr_sessions)}

    res = _assert_reconciles_and_reversible(prev_summary, curr_summary, prev_models, curr_models)
    assert res["cost_complete"] is True
    assert res["components"]["rate_tier"] < 0.0
    assert res["components"]["sessions"] > 0.0


def test_submicrodollar_rounding_preserves_sum_and_reversal_symmetry():
    # Tiny fractional costs across 3 sessions/calls where unrounded components have sub-microdollar remainders.
    p_mod = _known_model_row("gpt-5.6-luna", "codex", uncached_input=3, output=1, call_count=1, session_count=1)
    c_mod = _known_model_row("gpt-5.6-luna", "codex", uncached_input=7, output=3, call_count=2, session_count=2)
    p_sum = _summary(1, 1, 4, float(p_mod["est_cost_cached_usd"]))
    c_sum = _summary(2, 2, 10, float(c_mod["est_cost_cached_usd"]))
    _assert_reconciles_and_reversible(p_sum, c_sum, [p_mod], [c_mod])

    # Non-trivial microdollar delta where independent rounding would drift without reconciliation.
    p_mod2 = _known_model_row("Claude Sonnet 4.6", "claude", uncached_input=333, cached_input=111, output=77, call_count=3, session_count=2)
    c_mod2 = _known_model_row("Claude Sonnet 4.6", "claude", uncached_input=444, cached_input=222, output=99, call_count=5, session_count=3)
    p_sum2 = _summary(2, 3, 521, float(p_mod2["est_cost_cached_usd"]))
    c_sum2 = _summary(3, 5, 765, float(c_mod2["est_cost_cached_usd"]))
    _assert_reconciles_and_reversible(p_sum2, c_sum2, [p_mod2], [c_mod2])


def test_sparse_missing_models_and_summary_residual_are_zero_safe():
    # Summary with positive tokens/cost but empty model lists attributes price delta to `other`.
    prev = _summary(1, 2, 1000, 0.50)
    curr = _summary(1, 2, 1000, 0.80)
    res_no_models = _assert_reconciles_and_reversible(prev, curr, [], [])
    assert res_no_models["components"]["other"] == pytest.approx(0.30, abs=1e-6)

    # Zero-cost models (free/zero rate) with positive tokens must not divide by zero.
    free_prev = _known_model_row("gpt-5.6-luna", "codex", uncached_input=0, output=0, call_count=1)
    free_prev["total_tokens"] = 1000
    free_curr = {**free_prev, "total_tokens": 2000}
    res_free = _assert_reconciles_and_reversible(
        _summary(1, 1, 1000, 0.0),
        _summary(1, 1, 2000, 0.0),
        [free_prev],
        [free_curr],
    )
    assert all(v == 0.0 for v in res_free["components"].values())

    # Multi-tool model row (`tool == "all"`) still resolves via `provider`.
    p_multi_tool = {
        **_known_model_row("Claude Sonnet 4.6", "claude", uncached_input=800_000, output=200_000, call_count=4),
        "tool": "all",
    }
    c_multi_tool = {
        **_known_model_row("Claude Sonnet 4.6", "claude", uncached_input=400_000, output=600_000, call_count=4),
        "tool": "all",
    }
    res_multi_tool = _assert_reconciles_and_reversible(
        _summary(1, 4, 1_000_000, float(p_multi_tool["est_cost_cached_usd"])),
        _summary(1, 4, 1_000_000, float(c_multi_tool["est_cost_cached_usd"])),
        [p_multi_tool],
        [c_multi_tool],
    )
    expected_delta = round(float(c_multi_tool["est_cost_cached_usd"]) - float(p_multi_tool["est_cost_cached_usd"]), 6)
    assert res_multi_tool["components"]["token_composition"] == pytest.approx(expected_delta, abs=1e-6)
    assert res_multi_tool["components"]["other"] == 0.0


def test_codex_fast_cache_improvement_uses_fast_schedule():
    previous = _known_model_row('gpt-6.1-terra', 'codex', uncached_input=800_000, output=200_000)
    current = _known_model_row('gpt-6.1-terra', 'codex', uncached_input=200_000, cached_input=600_000, output=200_000)
    for row in (previous, current):
        row['est_cost_cached_usd'] *= 2
        row['est_cost_uncached_usd'] *= 2
    result = _assert_reconciles_and_reversible(
        _summary(1, 1, 1_000_000, previous['est_cost_cached_usd']),
        _summary(1, 1, 1_000_000, current['est_cost_cached_usd']), [previous], [current])
    assert result['components']['caching'] == pytest.approx(-1.14)
    assert result['components']['other'] == 0


def _codex_tier_session(event_specs, *, model='gpt-6.1-terra', timestamp='2026-12-20T12:00:00Z'):
    events = [UsageEvent(timestamp=timestamp, model=model, event_id=str(i),
                         usage=TokenUsage(input_tokens=uncached + cached, cached_input_tokens=cached,
                                          total_tokens=uncached + cached), metadata={'service_tier': tier})
              for i, (uncached, cached, tier) in enumerate(event_specs)]
    session = UsageSession(id='mixed', tool='codex', model=model, created_at=timestamp,
                           call_count=len(events), usage=TokenUsage(input_tokens=sum(e.usage.input_tokens for e in events),
                           cached_input_tokens=sum(e.usage.cached_input_tokens for e in events),
                           total_tokens=sum(e.usage.total_tokens for e in events)), events=events, cost=CostEstimate())
    _refresh_estimated_session_cost(session)
    return session.to_legacy_dict()


def test_mixed_codex_tier_decomposition_uses_each_bucket_rate():
    previous = _codex_tier_session([(500_000, 0, 'priority'), (0, 500_000, 'default')])
    current = _codex_tier_session([(500_000, 0, 'default'), (0, 500_000, 'priority')])
    prev_models = _aggregate_models([previous], 'codex', include_tier_details=True)
    curr_models = _aggregate_models([current], 'codex', include_tier_details=True)
    result = _assert_reconciles_and_reversible(_sum_comparison_metrics([previous]), _sum_comparison_metrics([current]), prev_models, curr_models)
    assert result['components']['rate_tier'] == pytest.approx(-0.475)
    assert result['components']['caching'] == 0
    assert result['components']['other'] == 0


def test_codex_ultrafast_promotion_change_is_rate_tier():
    previous = _codex_tier_session([(1_000_000, 0, 'ultrafast')], model='gpt-6.2-sol', timestamp='2027-02-28T23:59:00Z')
    current = _codex_tier_session([(1_000_000, 0, 'ultrafast')], model='gpt-6.2-sol', timestamp='2027-03-01T08:00:00Z')
    prev_models = _aggregate_models([previous], 'codex', include_tier_details=True)
    curr_models = _aggregate_models([current], 'codex', include_tier_details=True)
    result = _assert_reconciles_and_reversible(_sum_comparison_metrics([previous]), _sum_comparison_metrics([current]), prev_models, curr_models)
    assert result['components']['rate_tier'] == pytest.approx(6.0)
    assert result['components']['other'] == 0


def test_ordinary_model_rows_do_not_expose_internal_tier_details():
    session = _codex_tier_session([(500_000, 500_000, 'priority')])
    row, = _aggregate_models([session], 'codex')
    assert '_codex_rate_details' not in row


def test_public_comparison_uses_recorded_tiers_without_leaking_details():
    from datetime import datetime, timezone
    from src.parsers.aggregator import _filter_usage_data

    previous = _codex_tier_session([(500_000, 0, 'priority'), (0, 500_000, 'default')], timestamp='2026-12-20T12:00:00Z')
    current = _codex_tier_session([(500_000, 0, 'default'), (0, 500_000, 'priority')], timestamp='2026-12-21T12:00:00Z')
    previous['id'], current['id'] = 'previous', 'current'
    result = _filter_usage_data({'tool': 'codex', 'sessions': [previous, current]}, '24h', now=datetime(2026, 12, 22, tzinfo=timezone.utc))
    decomposition = result['analytics']['comparison']['decomposition']['components']
    assert decomposition['rate_tier'] == pytest.approx(-0.475)
    assert decomposition['other'] == 0
    assert all('_codex_rate_details' not in row for row in result['models'])
