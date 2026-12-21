"""Focused tests for internal model routing simulator calculations."""

from __future__ import annotations

from copy import deepcopy

import pytest

from src.parsers.compact_events import CompactUsageEvents
from src.parsers.routing_simulator import (
    classify_session_roles,
    list_simulation_models,
    simulate_model_routing,
)
from src.pricing import (
    MODEL_PRICING,
    PRICING_CATALOG,
    PricingCatalog,
    calculate_cost_strict,
)


def _session(
    tool: str,
    session_id: str,
    model: str,
    *,
    uncached_input: int = 0,
    cached_input: int = 0,
    cache_write: int = 0,
    cache_write_5m: int = 0,
    cache_write_1h: int = 0,
    output: int = 0,
    reasoning_output: int = 0,
    call_count: int = 1,
    usage_events: list[dict] | CompactUsageEvents | None = None,
    created_at: str = "2026-12-01T10:00:00Z",
    **extra,
) -> dict:
    total_input = uncached_input + cached_input + max(cache_write, cache_write_5m + cache_write_1h)
    row = {
        "id": session_id,
        "tool": tool,
        "model": model,
        "created_at": created_at,
        "activity_at": created_at,
        "uncached_input": uncached_input,
        "cached_input": cached_input,
        "cache_write": max(cache_write, cache_write_5m + cache_write_1h),
        "cache_write_5m": cache_write_5m,
        "cache_write_1h": cache_write_1h,
        "total_input": total_input,
        "output": output,
        "reasoning_output": reasoning_output,
        "total_tokens": total_input + output,
        "call_count": call_count,
        **extra,
    }
    if usage_events is not None:
        row["usage_events"] = usage_events
    return row


def _event(
    model: str,
    *,
    uncached_input: int = 0,
    cached_input: int = 0,
    cache_write: int = 0,
    cache_write_5m: int = 0,
    cache_write_1h: int = 0,
    output: int = 0,
    reasoning_output: int = 0,
    call_count: int = 1,
    timestamp: str = "2026-12-01T10:00:00Z",
    **extra,
) -> dict:
    effective_cw = max(cache_write, cache_write_5m + cache_write_1h)
    input_tokens = uncached_input + cached_input
    return {
        "model": model,
        "timestamp": timestamp,
        "input_tokens": input_tokens,
        "uncached_input_tokens": uncached_input,
        "cached_input_tokens": cached_input,
        "cache_write_tokens": effective_cw,
        "cache_write_5m_tokens": cache_write_5m,
        "cache_write_1h_tokens": cache_write_1h,
        "output_tokens": output,
        "reasoning_output_tokens": reasoning_output,
        "total_tokens": input_tokens + effective_cw + output,
        "call_count": call_count,
        **extra,
    }


def test_mixed_models_and_compact_events_preserve_untouched_usage():
    # Session 1 mixes Claude Opus 4.6 (target) and Claude Haiku 4.5 (untouched)
    opus_event = _event(
        "claude-opus-4-6",
        uncached_input=1_000_000,
        cached_input=0,
        output=200_000,
    )
    haiku_event = _event(
        "claude-haiku-4-5",
        uncached_input=500_000,
        cached_input=0,
        output=100_000,
    )
    packed = CompactUsageEvents.pack(
        [(opus_event, 1, None, None), (haiku_event, 1, None, None)],
        fallback_time="2026-12-01T10:00:00Z",
    )
    mixed_session = _session(
        "claude-code",
        "mixed-1",
        "Claude Opus 4.6",
        uncached_input=1_500_000,
        output=300_000,
        call_count=2,
        usage_events=packed,
    )
    # Session 2 uses gpt-6-luna (untouched)
    luna_session = _session(
        "codex",
        "luna-1",
        "gpt-6-luna",
        uncached_input=1_000_000,
        output=1_000_000,
    )
    sessions = [mixed_session, luna_session]
    original_catalog_entries = PRICING_CATALOG.entries()
    original_model_pricing = deepcopy(MODEL_PRICING)

    result = simulate_model_routing(
        sessions,
        source_model="Claude Opus 4.6",
        role="all",
        destination_model="Claude Sonnet 4.6",
    )

    assert result["ok"] is True
    assert result["status"] == "ok"
    assert result["cost_complete"] is True
    assert result["is_identity"] is False

    # Opus 4.6: 1M * $5 + 0.2M * $25 = $10.00 -> Sonnet 4.6: 1M * $3 + 0.2M * $15 = $6.00
    # Untouched: Haiku 4.5 (0.5M * $1 + 0.1M * $5 = $1.00) + gpt-6-luna (1M * $0.10 + 1M * $0.50 = $0.60) = $1.60
    assert result["routed"]["baseline_cost_usd"] == pytest.approx(10.0)
    assert result["routed"]["simulated_cost_usd"] == pytest.approx(6.0)
    assert result["routed"]["total_tokens"] == 1_200_000
    assert result["routed"]["call_count"] == 1
    assert result["routed"]["session_count"] == 1

    assert result["untouched"]["cost_usd"] == pytest.approx(1.60)
    assert result["untouched"]["total_tokens"] == 2_600_000
    assert result["untouched"]["call_count"] == 2
    assert result["untouched"]["session_count"] == 2

    assert result["baseline_cost_usd"] == pytest.approx(11.60)
    assert result["simulated_cost_usd"] == pytest.approx(7.60)
    assert result["savings_usd"] == pytest.approx(4.00)
    assert result["cost_delta_usd"] == pytest.approx(-4.00)
    assert result["savings_pct"] == pytest.approx(round(4.0 / 11.6 * 100.0, 2))
    assert result["excluded"]["total_tokens"] == 0

    # Never mutate global pricing configuration
    assert PRICING_CATALOG.entries() == original_catalog_entries
    assert MODEL_PRICING == original_model_pricing


def test_recorded_lineage_filters_driver_vs_subagent_roles():
    driver = ("claude-code", "drv-1")
    sub_codex = ("codex", "sub-1")
    nested_claude = ("claude-code", "sub-2")
    orphan_sub = ("claude-code", "sub-orphan")
    standalone = ("codex", "std-1")

    sessions = [
        _session(*driver, "Claude Opus 4.6", uncached_input=1_000_000),   # $5.00
        _session(*sub_codex, "Claude Opus 4.6", uncached_input=1_000_000),  # $5.00
        _session(*nested_claude, "Claude Opus 4.6", uncached_input=2_000_000),  # $10.00
        _session(*orphan_sub, "Claude Opus 4.6", uncached_input=1_000_000),  # $5.00
        _session(*standalone, "Claude Opus 4.6", uncached_input=1_000_000),  # $5.00
    ]
    parents = {
        sub_codex: driver,
        nested_claude: sub_codex,
        orphan_sub: ("claude-code", "filtered-out-parent"),
    }
    snapshot = deepcopy(sessions)

    # Verify explicit classification
    roles = classify_session_roles(sessions, parents)
    assert roles["roles"][0] == "driver"
    assert roles["roles"][1] == "subagent"
    assert roles["roles"][2] == "subagent"
    assert roles["roles"][3] == "subagent"
    assert roles["roles"][4] == "driver"

    # Driver-only routing: drv-1 (1M) + std-1 (1M) = 2M ($10 -> $2 on Haiku 4.5); subagents untouched ($20)
    driver_res = simulate_model_routing(
        sessions,
        source_model="Claude Opus 4.6",
        role="driver",
        destination_model="Claude Haiku 4.5",
        parents=parents,
    )
    assert driver_res["ok"] is True
    assert driver_res["routed"]["session_count"] == 2
    assert driver_res["routed"]["total_tokens"] == 2_000_000
    assert driver_res["routed"]["baseline_cost_usd"] == pytest.approx(10.0)
    assert driver_res["routed"]["simulated_cost_usd"] == pytest.approx(2.0)
    assert driver_res["untouched"]["session_count"] == 3
    assert driver_res["untouched"]["cost_usd"] == pytest.approx(20.0)
    assert driver_res["baseline_cost_usd"] == pytest.approx(30.0)
    assert driver_res["simulated_cost_usd"] == pytest.approx(22.0)
    assert driver_res["savings_usd"] == pytest.approx(8.0)

    # Subagent-only routing: sub-1 (1M) + sub-2 (2M) + sub-orphan (1M) = 4M ($20 -> $4 on Haiku 4.5)
    sub_res = simulate_model_routing(
        sessions,
        source_model="Claude Opus 4.6",
        role="subagent",
        destination_model="Claude Haiku 4.5",
        parents=parents,
    )
    assert sub_res["ok"] is True
    assert sub_res["routed"]["session_count"] == 3
    assert sub_res["routed"]["total_tokens"] == 4_000_000
    assert sub_res["routed"]["baseline_cost_usd"] == pytest.approx(20.0)
    assert sub_res["routed"]["simulated_cost_usd"] == pytest.approx(4.0)
    assert sub_res["untouched"]["session_count"] == 2
    assert sub_res["untouched"]["cost_usd"] == pytest.approx(10.0)
    assert sub_res["simulated_cost_usd"] == pytest.approx(14.0)
    assert sub_res["savings_usd"] == pytest.approx(16.0)

    # Inputs never mutated
    assert sessions == snapshot


def test_preserves_cache_reads_and_ttl_cache_writes_across_targets():
    session = _session(
        "claude-code",
        "cache-1",
        "Claude Opus 4.6",
        uncached_input=200_000,
        cached_input=1_000_000,
        cache_write_5m=400_000,
        cache_write_1h=100_000,
        output=100_000,
    )

    # Same-provider target with explicit 5m/1h cache write rates
    to_haiku = simulate_model_routing(
        [session],
        source_model="Claude Opus 4.6",
        role="all",
        destination_model="Claude Haiku 4.5",
    )
    expected_baseline = calculate_cost_strict(
        "Claude Opus 4.6",
        200_000,
        1_000_000,
        100_000,
        provider="claude",
        cache_write=500_000,
        cache_write_5m=400_000,
        cache_write_1h=100_000,
    )
    expected_haiku = calculate_cost_strict(
        "Claude Haiku 4.5",
        200_000,
        1_000_000,
        100_000,
        provider="claude",
        cache_write=500_000,
        cache_write_5m=400_000,
        cache_write_1h=100_000,
    )
    assert to_haiku["ok"] is True
    assert to_haiku["baseline_cost_usd"] == pytest.approx(expected_baseline["cost_cached_usd"])
    assert to_haiku["simulated_cost_usd"] == pytest.approx(expected_haiku["cost_cached_usd"])
    assert to_haiku["routed"]["cached_input"] == 1_000_000
    assert to_haiku["routed"]["cache_write_5m"] == 400_000
    assert to_haiku["routed"]["cache_write_1h"] == 100_000
    assert to_haiku["cache_preservation"]["simulated_cache_savings_usd"] == pytest.approx(
        expected_haiku["savings_usd"]
    )

    # Cross-provider target (gpt-6-luna): preserves cached_input rate ($0.01/M) and has no cache_write surcharge
    to_luna = simulate_model_routing(
        [session],
        source_model="Claude Opus 4.6",
        role="all",
        destination_model="gpt-6-luna",
    )
    expected_luna = calculate_cost_strict(
        "gpt-6-luna",
        200_000,
        1_000_000,
        100_000,
        provider="codex",
        cache_write=500_000,
        cache_write_5m=400_000,
        cache_write_1h=100_000,
    )
    assert to_luna["ok"] is True
    assert to_luna["simulated_cost_usd"] == pytest.approx(expected_luna["cost_cached_usd"])


def test_identity_routing_preserves_reported_baseline_and_unchanged_rates():
    # Reported cost differs slightly from pure token estimate ($7.50 vs $5.00 catalog)
    reported_session = _session(
        "claude-code",
        "rep-1",
        "claude-opus-4-6",
        uncached_input=1_000_000,
        reported_cost_usd=7.50,
        cost_cached_usd=7.50,
        cost_source="reported",
        pricing_status="reported",
    )
    identity = simulate_model_routing(
        [reported_session],
        source_model="claude-opus-4-6",
        role="all",
        destination_model="Claude Opus 4.6",
    )
    assert identity["ok"] is True
    assert identity["is_identity"] is True
    assert identity["baseline_cost_usd"] == pytest.approx(7.50)
    assert identity["simulated_cost_usd"] == pytest.approx(7.50)
    assert identity["savings_usd"] == 0.0
    assert identity["cost_delta_usd"] == 0.0
    assert identity["savings_pct"] == 0.0
    assert identity["cost_change_pct"] == 0.0

    # Different models with identical rates (Claude Opus 4.6 -> Claude Opus 4.7)
    estimated_session = _session(
        "claude-code",
        "est-1",
        "Claude Opus 4.6",
        uncached_input=1_000_000,
        output=200_000,
    )
    same_price = simulate_model_routing(
        [estimated_session],
        source_model="Claude Opus 4.6",
        role="all",
        destination_model="Claude Opus 4.7",
    )
    assert same_price["ok"] is True
    assert same_price["is_identity"] is False
    assert same_price["baseline_cost_usd"] == pytest.approx(10.0)
    assert same_price["simulated_cost_usd"] == pytest.approx(10.0)
    assert same_price["savings_usd"] == 0.0
    assert same_price["cost_delta_usd"] == 0.0
    assert same_price["savings_pct"] == 0.0
    assert same_price["cost_change_pct"] == 0.0


def test_increased_cost_yields_negative_savings_and_positive_delta():
    cheap_session = _session(
        "codex",
        "cheap-1",
        "gpt-6-luna",
        uncached_input=1_000_000,  # $0.10
        output=1_000_000,          # $0.50 -> $0.60 baseline
    )
    result = simulate_model_routing(
        [cheap_session],
        source_model="gpt-6-luna",
        role="all",
        destination_model="Claude Opus 4.6",  # $5.00 + $25.00 = $30.00
    )
    assert result["ok"] is True
    assert result["baseline_cost_usd"] == pytest.approx(0.60)
    assert result["simulated_cost_usd"] == pytest.approx(30.0)
    assert result["savings_usd"] == pytest.approx(-29.40)
    assert result["cost_delta_usd"] == pytest.approx(29.40)
    assert result["savings_pct"] == pytest.approx(-4900.0)
    assert result["cost_change_pct"] == pytest.approx(4900.0)


def test_zero_baseline_is_zero_safe_for_savings_and_percent():
    # Zero-token session
    empty_session = _session("codex", "zero-1", "gpt-6-luna", call_count=0)
    res_empty = simulate_model_routing(
        [empty_session],
        source_model="gpt-6-luna",
        role="all",
        destination_model="gpt-6-sol",
    )
    assert res_empty["ok"] is True
    assert res_empty["baseline_cost_usd"] == 0.0
    assert res_empty["simulated_cost_usd"] == 0.0
    assert res_empty["savings_usd"] == 0.0
    assert res_empty["savings_pct"] is None
    assert res_empty["cost_change_pct"] is None

    # Free $0/M source model routed to paid destination model
    custom_catalog = PricingCatalog()
    custom_catalog.register("codex", "free-preview", uncached_input=0.0, cached_input=0.0, output=0.0)
    custom_catalog.register("codex", "gpt-6-luna", uncached_input=0.10, cached_input=0.01, output=0.50)

    free_session = _session("codex", "free-1", "free-preview", uncached_input=1_000_000)
    res_free = simulate_model_routing(
        [free_session],
        source_model="free-preview",
        role="all",
        destination_model="gpt-6-luna",
        catalog=custom_catalog,
    )
    assert res_free["ok"] is True
    assert res_free["baseline_cost_usd"] == 0.0
    assert res_free["simulated_cost_usd"] == pytest.approx(0.10)
    assert res_free["savings_usd"] == pytest.approx(-0.10)
    assert res_free["cost_delta_usd"] == pytest.approx(0.10)
    assert res_free["savings_pct"] is None
    assert res_free["cost_change_pct"] is None


def test_unknown_prices_do_not_guess_rates_and_quantify_excluded_usage():
    priced_session = _session("claude-code", "p-1", "Claude Opus 4.6", uncached_input=1_000_000)
    unknown_session = _session(
        "codex",
        "u-1",
        "mystery-alpha-9000",
        uncached_input=400_000,
        output=100_000,
        call_count=3,
        cost_available=False,
        pricing_status="unknown",
        cost_cached_usd=0.0,
    )

    # 1) Untouched unknown model is excluded and quantified; priced target simulates cleanly
    partial = simulate_model_routing(
        [priced_session, unknown_session],
        source_model="Claude Opus 4.6",
        role="all",
        destination_model="Claude Haiku 4.5",
    )
    assert partial["ok"] is True
    assert partial["status"] == "partial"
    assert partial["cost_complete"] is False
    assert partial["baseline_cost_usd"] == pytest.approx(5.0)
    assert partial["simulated_cost_usd"] == pytest.approx(1.0)
    assert partial["savings_usd"] == pytest.approx(4.0)
    assert partial["excluded"]["total_tokens"] == 500_000
    assert partial["excluded"]["call_count"] == 3
    assert partial["excluded"]["session_count"] == 1
    assert partial["excluded"]["by_reason"]["unknown_price"]["total_tokens"] == 500_000
    assert partial["excluded"]["models"] == ["mystery-alpha-9000"]

    # 2) Unknown source model (without reported cost) is NOT guessed as $0 baseline
    unknown_src = simulate_model_routing(
        [priced_session, unknown_session],
        source_model="mystery-alpha-9000",
        role="all",
        destination_model="Claude Haiku 4.5",
    )
    assert unknown_src["ok"] is False
    assert unknown_src["status"] == "insufficient_input"
    assert "unknown_source_price" in unknown_src["reasons"]
    assert unknown_src["routed"]["total_tokens"] == 0
    assert unknown_src["excluded"]["by_reason"]["unknown_source_price"]["total_tokens"] == 500_000
    assert unknown_src["untouched"]["cost_usd"] == pytest.approx(5.0)

    # 3) Unknown / unpriced / ambiguous destination model fails early without fallback
    for bad_dest, expected_reason in [
        ("does-not-exist-model", "unknown_destination_model"),
        ("", "missing_destination_model"),
    ]:
        bad_res = simulate_model_routing(
            [priced_session],
            source_model="Claude Opus 4.6",
            role="all",
            destination_model=bad_dest,
        )
        assert bad_res["ok"] is False
        assert bad_res["status"] == "insufficient_input"
        assert expected_reason in bad_res["reasons"]

    # Unpriced & ambiguous catalog entries
    custom_catalog = PricingCatalog()
    custom_catalog.register("codex", "future-unpriced", None)
    custom_catalog.register("codex", "shared-name", uncached_input=1.0, cached_input=0.1, output=2.0)
    custom_catalog.register("claude", "shared-name", uncached_input=3.0, cached_input=0.3, output=6.0)
    custom_catalog.register("claude", "Claude Opus 4.6", uncached_input=5.0, cached_input=0.5, output=25.0)

    unpriced_dest = simulate_model_routing(
        [priced_session],
        source_model="Claude Opus 4.6",
        role="all",
        destination_model="future-unpriced",
        catalog=custom_catalog,
    )
    assert unpriced_dest["ok"] is False
    assert "unpriced_destination_model" in unpriced_dest["reasons"]

    ambiguous_dest = simulate_model_routing(
        [priced_session],
        source_model="Claude Opus 4.6",
        role="all",
        destination_model="shared-name",
        catalog=custom_catalog,
    )
    assert ambiguous_dest["ok"] is False
    assert "ambiguous_destination_model" in ambiguous_dest["reasons"]

    # Disambiguated destination succeeds
    disambiguated = simulate_model_routing(
        [priced_session],
        source_model="Claude Opus 4.6",
        role="all",
        destination_model="codex|shared-name",
        catalog=custom_catalog,
    )
    assert disambiguated["ok"] is True
    assert disambiguated["simulated_cost_usd"] == pytest.approx(1.0)


def test_missing_and_cyclic_lineage_never_guess_roles():
    driver_session = _session("claude-code", "drv-1", "Claude Opus 4.6", uncached_input=1_000_000)
    missing_id_session = _session("claude-code", "", "Claude Opus 4.6", uncached_input=500_000, call_count=2)
    cyc_a = _session("codex", "cyc-a", "Claude Opus 4.6", uncached_input=300_000)
    cyc_b = _session("codex", "cyc-b", "Claude Opus 4.6", uncached_input=200_000)

    # 1) parents=None with driver/subagent role -> insufficient_input early
    no_lineage = simulate_model_routing(
        [driver_session],
        source_model="Claude Opus 4.6",
        role="driver",
        destination_model="Claude Haiku 4.5",
        parents=None,
    )
    assert no_lineage["ok"] is False
    assert no_lineage["status"] == "insufficient_input"
    assert "missing_lineage" in no_lineage["reasons"]
    assert no_lineage["excluded"]["by_reason"]["missing_lineage"]["total_tokens"] == 1_000_000

    # 2) parents=None with role="all" succeeds
    all_role = simulate_model_routing(
        [driver_session],
        source_model="Claude Opus 4.6",
        role="all",
        destination_model="Claude Haiku 4.5",
        parents=None,
    )
    assert all_role["ok"] is True
    assert all_role["savings_usd"] == pytest.approx(4.0)

    # 3) Missing session identity or cyclic lineage excluded from role="driver"
    cyclic_parents = {
        ("codex", "cyc-a"): ("codex", "cyc-b"),
        ("codex", "cyc-b"): ("codex", "cyc-a"),
    }
    partial_lineage = simulate_model_routing(
        [driver_session, missing_id_session, cyc_a, cyc_b],
        source_model="Claude Opus 4.6",
        role="driver",
        destination_model="Claude Haiku 4.5",
        parents=cyclic_parents,
    )
    assert partial_lineage["ok"] is True
    assert partial_lineage["status"] == "partial"
    assert partial_lineage["cost_complete"] is False
    assert partial_lineage["routed"]["total_tokens"] == 1_000_000
    assert partial_lineage["excluded"]["by_reason"]["unknown_lineage"]["total_tokens"] == 1_000_000
    assert partial_lineage["excluded"]["session_count"] == 3


def test_historical_models_fallback_and_early_input_reporting():
    # Stripped sessions (no usage_events) alongside historical models row split
    stripped_session = _session(
        "claude-code",
        "s-stripped",
        "Claude Opus 4.6",
        uncached_input=1_500_000,
        output=300_000,
        call_count=2,
    )
    models = [
        {
            "key": "claude|Claude Opus 4.6",
            "model": "Claude Opus 4.6",
            "provider": "claude",
            "uncached_input": 1_000_000,
            "cached_input": 0,
            "cache_write": 0,
            "output": 200_000,
            "total_tokens": 1_200_000,
            "call_count": 1,
            "session_count": 1,
            "est_cost_cached_usd": 10.0,
            "est_cost_uncached_usd": 10.0,
            "est_savings_usd": 0.0,
            "pricing_status": "known",
            "cost_source": "estimated",
            "cost_available": True,
        },
        {
            "key": "claude|Claude Haiku 4.5",
            "model": "Claude Haiku 4.5",
            "provider": "claude",
            "uncached_input": 500_000,
            "cached_input": 0,
            "cache_write": 0,
            "output": 100_000,
            "total_tokens": 600_000,
            "call_count": 1,
            "session_count": 1,
            "est_cost_cached_usd": 1.0,
            "est_cost_uncached_usd": 1.0,
            "est_savings_usd": 0.0,
            "pricing_status": "known",
            "cost_source": "estimated",
            "cost_available": True,
        },
    ]

    # role="all" uses accurate historical model buckets when stripped sessions diverged
    listed = list_simulation_models([stripped_session], models)
    assert [(m["canonical_model"], m["total_tokens"], m["call_count"]) for m in listed["source_models"]] == [
        ("Claude Opus 4.6", 1_200_000, 1),
        ("Claude Haiku 4.5", 600_000, 1),
    ]

    from_models = simulate_model_routing(
        [stripped_session],
        models,
        source_model="Claude Opus 4.6",
        role="all",
        destination_model="Claude Sonnet 4.6",
    )
    assert from_models["ok"] is True
    assert from_models["data_source"] == "models"
    assert from_models["routed"]["total_tokens"] == 1_200_000
    assert from_models["untouched"]["total_tokens"] == 600_000
    assert from_models["savings_usd"] == pytest.approx(4.0)

    # role="driver" refuses to guess how stripped mixed-model tokens split by role
    stripped_role = simulate_model_routing(
        [stripped_session],
        models,
        source_model="Claude Opus 4.6",
        role="driver",
        destination_model="Claude Sonnet 4.6",
        parents={},
    )
    assert stripped_role["ok"] is False
    assert "stripped_mixed_model_sessions" in stripped_role["reasons"]

    # Empty data, missing source_model, invalid role reported early
    assert simulate_model_routing([], [], "Claude Opus 4.6", "all", "Claude Haiku 4.5")["reasons"] == ["no_usage_data"]
    assert simulate_model_routing([stripped_session], models, None, "all", "Claude Haiku 4.5")["reasons"] == ["missing_source_model"]
    assert simulate_model_routing([stripped_session], models, "Claude Opus 4.6", "worker", "Claude Haiku 4.5")["reasons"] == ["invalid_role"]


def test_deepseek_time_dependent_pricing_and_target_listing():
    # Peak UTC (Mon 02:00 UTC): $1.32/M uncached; Off-peak UTC (Sun 12:00 UTC): $0.66/M uncached
    peak_session = _session(
        "deepseek",
        "ds-peak",
        "deepseek-v4-pro",
        uncached_input=1_000_000,
        created_at="2026-12-07T02:00:00Z",  # Monday 02:00 UTC (peak)
    )
    offpeak_session = _session(
        "deepseek",
        "ds-offpeak",
        "deepseek-v4-pro",
        uncached_input=1_000_000,
        created_at="2026-12-06T12:00:00Z",  # Sunday 12:00 UTC (off-peak)
    )

    to_flash = simulate_model_routing(
        [peak_session, offpeak_session],
        source_model="deepseek-v4-pro",
        role="all",
        destination_model="deepseek-v4-flash",
    )
    assert to_flash["ok"] is True
    # Baseline: 1.32 + 0.66 = 1.98; Simulated flash: 0.30 (peak) + 0.15 (off-peak) = 0.45
    assert to_flash["baseline_cost_usd"] == pytest.approx(1.98)
    assert to_flash["simulated_cost_usd"] == pytest.approx(0.45)
    assert to_flash["savings_usd"] == pytest.approx(1.53)

    # Target listing returns selectable priced targets and observed sources
    options = list_simulation_models([peak_session, offpeak_session])
    assert any(item["canonical_model"] == "deepseek-v4-pro" for item in options["source_models"])
    # Destinations are only the priced identities observed in the same usage
    assert [item["key"] for item in options["destination_models"]] == ["deepseek|deepseek-v4-pro"]
    assert options["destination_models"][0]["has_off_peak"] is True


def test_uncataloged_reported_cost_routes_and_partial_unknown_source_excludes_unpriced():
    reported_unknown = _session(
        "codex",
        "rep-unk",
        "partner-custom-v1",
        uncached_input=1_000_000,
        reported_cost_usd=4.0,
        cost_cached_usd=4.0,
        cost_source="reported",
        pricing_status="reported",
    )
    unpriced_unknown = _session(
        "codex",
        "unp-unk",
        "partner-custom-v1",
        uncached_input=500_000,
        cost_available=False,
        pricing_status="unknown",
    )

    result = simulate_model_routing(
        [reported_unknown, unpriced_unknown],
        source_model="partner-custom-v1",
        role="all",
        destination_model="gpt-6-luna",
    )
    assert result["ok"] is True
    assert result["status"] == "partial"
    assert result["cost_complete"] is False
    assert "unknown_source_price" in result["reasons"]
    assert result["routed"]["total_tokens"] == 1_000_000
    assert result["routed"]["baseline_cost_usd"] == pytest.approx(4.0)
    assert result["routed"]["simulated_cost_usd"] == pytest.approx(0.10)
    assert result["savings_usd"] == pytest.approx(3.90)
    assert result["excluded"]["by_reason"]["unknown_source_price"]["total_tokens"] == 500_000


def test_wider_historical_models_do_not_override_filtered_sessions_and_no_match_is_clean():
    filtered_session = _session("claude-code", "drv-1", "Claude Opus 4.6", uncached_input=1_000_000)
    wider_models = [
        {
            "key": "claude|Claude Opus 4.6",
            "model": "Claude Opus 4.6",
            "provider": "claude",
            "uncached_input": 5_000_000,
            "cached_input": 0,
            "cache_write": 0,
            "output": 0,
            "total_tokens": 5_000_000,
            "call_count": 5,
            "session_count": 5,
            "pricing_status": "known",
            "cost_source": "estimated",
            "cost_available": True,
        }
    ]

    # Filtered session slice (1M) must not be overwritten by wider 5M historical models
    filtered_listed = list_simulation_models([filtered_session], wider_models)
    assert [(m["canonical_model"], m["total_tokens"]) for m in filtered_listed["source_models"]] == [
        ("Claude Opus 4.6", 1_000_000),
    ]

    filtered_res = simulate_model_routing(
        [filtered_session],
        wider_models,
        source_model="claude|Claude Opus 4.6",
        role="driver",
        destination_model="claude|Claude Haiku 4.5",
        parents={},
    )
    assert filtered_res["ok"] is True
    assert filtered_res["data_source"] == "sessions"
    assert filtered_res["routed"]["total_tokens"] == 1_000_000
    assert filtered_res["savings_usd"] == pytest.approx(4.0)

    # Zero matching usage in subagent role preserves driver cost untouched
    no_sub_match = simulate_model_routing(
        [filtered_session],
        source_model="Claude Opus 4.6",
        role="subagent",
        destination_model="Claude Haiku 4.5",
        parents={},
    )
    assert no_sub_match["ok"] is True
    assert no_sub_match["status"] == "no_matching_usage"
    assert no_sub_match["routed"]["total_tokens"] == 0
    assert no_sub_match["untouched"]["total_tokens"] == 1_000_000
    assert no_sub_match["baseline_cost_usd"] == pytest.approx(5.0)
    assert no_sub_match["simulated_cost_usd"] == pytest.approx(5.0)
    assert no_sub_match["savings_usd"] == 0.0


def test_listed_models_are_limited_to_events_inside_filtered_window():
    from datetime import datetime, timezone

    from src.parsers import aggregator

    window_start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    window_end = datetime(2026, 12, 10, tzinfo=timezone.utc)
    crossing = _session(
        "claude-code",
        "cross-1",
        "Claude Opus 4.6",
        uncached_input=3_000_000,
        call_count=3,
        created_at="2026-11-30T09:00:00Z",
        usage_events=[
            _event("claude-opus-4-6", uncached_input=1_000_000, timestamp="2026-11-30T09:00:00Z"),
            _event("claude-haiku-4-5", uncached_input=1_000_000, timestamp="2026-12-02T09:00:00Z"),
            _event("Claude Haiku 4.5", uncached_input=1_000_000, timestamp="2026-12-03T09:00:00Z"),
        ],
    )
    mixed_provider = _session(
        "codex",
        "codex-1",
        "gpt-6-luna",
        uncached_input=2_000_000,
        call_count=2,
        created_at="2026-12-04T09:00:00Z",
        usage_events=[
            _event("gpt-6-luna", uncached_input=1_000_000, timestamp="2026-12-04T09:00:00Z"),
            _event("partner-custom-v1", uncached_input=1_000_000, timestamp="2026-12-05T09:00:00Z"),
        ],
    )
    out_of_window = _session(
        "deepseek",
        "ds-old",
        "deepseek-v4-pro",
        uncached_input=1_000_000,
        created_at="2026-10-01T09:00:00Z",
        usage_events=[
            _event("deepseek-v4-pro", uncached_input=1_000_000, timestamp="2026-10-01T09:00:00Z"),
        ],
    )

    filtered = aggregator._filter_sessions_between(
        [crossing, mixed_provider, out_of_window], window_start, window_end
    )
    options = list_simulation_models(filtered)

    sources = {row["key"]: row for row in options["source_models"]}
    assert set(sources) == {
        "claude|Claude Haiku 4.5",
        "codex|gpt-6-luna",
        "codex|partner-custom-v1",
    }
    assert sources["claude|Claude Haiku 4.5"]["total_tokens"] == 2_000_000
    assert sources["claude|Claude Haiku 4.5"]["call_count"] == 2
    assert sources["claude|Claude Haiku 4.5"]["pricing_status"] == "known"
    assert sources["claude|Claude Haiku 4.5"]["priced"] is True
    assert sources["codex|partner-custom-v1"]["priced"] is False
    assert sources["codex|partner-custom-v1"]["pricing_status"] == "unknown"

    # Destinations: priced identities observed in the window, deduped across aliases;
    # no unpriced models, nothing from the out-of-window or unrelated providers.
    destinations = options["destination_models"]
    assert [row["key"] for row in destinations] == ["claude|Claude Haiku 4.5", "codex|gpt-6-luna"]
    haiku = destinations[0]
    assert haiku["provider"] == "claude"
    assert haiku["canonical_model"] == "Claude Haiku 4.5"
    assert haiku["rates"] == PRICING_CATALOG.get_entry("claude", "Claude Haiku 4.5").rates.as_dict()
    assert haiku["has_off_peak"] is False

    # Direct scenarios may still price any supported destination, including unlisted
    # ones and identity routes.
    unlisted = simulate_model_routing(
        filtered,
        source_model="Claude Haiku 4.5",
        role="all",
        destination_model="Claude Sonnet 4.6",
    )
    assert unlisted["ok"] is True
    assert unlisted["routed"]["total_tokens"] == 2_000_000
    identity = simulate_model_routing(
        filtered,
        source_model="Claude Haiku 4.5",
        role="all",
        destination_model="Claude Haiku 4.5",
    )
    assert identity["ok"] is True
    assert identity["is_identity"] is True
    assert identity["savings_usd"] == 0.0


def test_listed_models_empty_window_has_no_sources_or_destinations():
    from datetime import datetime, timezone

    from src.parsers import aggregator

    old = _session(
        "claude-code",
        "old-1",
        "Claude Opus 4.6",
        uncached_input=1_000_000,
        created_at="2026-10-01T09:00:00Z",
        usage_events=[
            _event("claude-opus-4-6", uncached_input=1_000_000, timestamp="2026-10-01T09:00:00Z"),
        ],
    )
    filtered = aggregator._filter_sessions_between(
        [old],
        datetime(2026, 12, 1, tzinfo=timezone.utc),
        datetime(2026, 12, 10, tzinfo=timezone.utc),
    )
    assert filtered == []
    assert list_simulation_models(filtered) == {"source_models": [], "destination_models": []}
    assert list_simulation_models(None) == {"source_models": [], "destination_models": []}


def _unpriced_source_usage() -> list[dict]:
    return [
        _session(
            "antigravity", "agy-unpriced", "partner-custom-v1", uncached_input=900_000,
            cost_available=False, pricing_status="unknown",
        ),
        _session(
            "antigravity", "agy-reported", "partner-custom-v1", uncached_input=100_000,
            reported_cost_usd=2.0, cost_cached_usd=2.0, cost_source="reported",
            pricing_status="reported",
        ),
        _session("codex", "codex-same-name", "partner-custom-v1", uncached_input=50_000,
                 reported_cost_usd=9.0, cost_cached_usd=9.0, cost_source="reported",
                 pricing_status="reported"),
        _session("claude-code", "sonnet-1", "Claude Sonnet 4.6", uncached_input=500_000),
    ]


def test_provider_qualified_unpriced_source_without_reported_cost_is_insufficient():
    usage = [row for row in _unpriced_source_usage() if row["id"] == "agy-unpriced" or row["tool"] == "claude-code"]
    options = list_simulation_models(usage)
    source_key = next(m["key"] for m in options["source_models"] if m["canonical_model"] == "partner-custom-v1")
    assert source_key == "antigravity|partner-custom-v1"

    result = simulate_model_routing(
        usage, source_model=source_key, destination_model="claude|Claude Sonnet 4.6", parents={}
    )
    assert result["ok"] is False
    assert result["status"] == "insufficient_input"
    assert result["reasons"] == ["unknown_source_price"]


def test_provider_qualified_unpriced_source_with_reported_cost_routes_per_provider():
    usage = _unpriced_source_usage()
    result = simulate_model_routing(
        usage,
        source_model="antigravity|partner-custom-v1",
        destination_model="claude|Claude Sonnet 4.6",
        parents={},
    )
    assert result["ok"] is True
    # Only the Antigravity reported-cost usage is routed; the Codex model of the same bare name is not merged in.
    assert result["routed"]["total_tokens"] == 100_000
    assert result["routed"]["baseline_cost_usd"] == pytest.approx(2.0)
    assert result["excluded"]["by_reason"]["unknown_source_price"]["total_tokens"] == 900_000


def test_event_reported_cost_without_cached_cost_is_not_double_counted_in_residual():
    from src.parsers.routing_simulator import _extract_session_contributions

    session = _session(
        "claude", "s1", "claude-sonnet-4",
        uncached_input=100, call_count=2,
        reported_cost_usd=1.0, cost_uncached_usd=1.0,
        usage_events=[_event("claude-sonnet-4", uncached_input=60, reported_cost_usd=0.6)],
    )
    contribs, has_events = _extract_session_contributions([session], ["driver"])

    assert has_events
    assert sum(c.reported_cost_usd or 0.0 for c in contribs) == pytest.approx(1.0)
    assert sum(c.cost_cached_usd or 0.0 for c in contribs) == pytest.approx(1.0)
    assert sum(c.cost_uncached_usd or 0.0 for c in contribs) == pytest.approx(1.0)


def test_codex_fast_events_keep_tier_through_simulation_and_compaction():
    fast = _event('gpt-6-luna', uncached_input=1_000_000, metadata={'service_tier': 'priority'})
    standard = _event('gpt-6-luna', uncached_input=1_000_000, metadata={'service_tier': 'default'})
    events = CompactUsageEvents.pack([(fast, 1, None, None), (standard, 1, None, None)], fallback_time=None)
    session = _session('codex', 'tier-mix', 'gpt-6-luna', uncached_input=2_000_000,
                       call_count=2, usage_events=events)
    identity = simulate_model_routing([session], source_model='gpt-6-luna', role='all', destination_model='gpt-6-luna')
    assert identity['baseline_cost_usd'] == pytest.approx(0.3)
    assert identity['simulated_cost_usd'] == pytest.approx(0.3)
    replacement = simulate_model_routing([session], source_model='gpt-6-luna', role='all', destination_model='gpt-6-astra')
    assert replacement['baseline_cost_usd'] == pytest.approx(0.3)
    assert replacement['simulated_cost_usd'] == pytest.approx(30.0)
    cross_provider = simulate_model_routing([session], source_model='gpt-6-luna', role='all', destination_model='Claude Opus 4.6')
    assert cross_provider['baseline_cost_usd'] == pytest.approx(0.3)
    assert cross_provider['simulated_cost_usd'] == pytest.approx(10.0)


def test_fast_pricing_is_limited_to_codex_events_and_preserves_reported_cost():
    fast = _event('gpt-6-luna', uncached_input=1_000_000, cached_input=1_000_000,
                  output=1_000_000, metadata={'service_tier': 'fast'})
    codex = _session('codex', 'fast', 'gpt-6-luna', uncached_input=1_000_000,
                     cached_input=1_000_000, output=1_000_000, usage_events=[fast])
    non_codex = _session('openai', 'ordinary', 'gpt-6-luna', uncached_input=1_000_000,
                         cached_input=1_000_000, output=1_000_000, usage_events=[fast])
    result = simulate_model_routing([codex, non_codex], source_model='gpt-6-luna',
                                    role='all', destination_model='gpt-6-luna')
    assert result['baseline_cost_usd'] == pytest.approx(1.83)
    reported = _event('gpt-6-luna', uncached_input=1_000_000, metadata={'service_tier': 'priority'},
                      reported_cost_usd=7, cost_source='reported')
    session = _session('codex', 'reported', 'gpt-6-luna', uncached_input=1_000_000, usage_events=[reported])
    result = simulate_model_routing([session], source_model='gpt-6-luna', role='all', destination_model='gpt-6-luna')
    assert result['baseline_cost_usd'] == pytest.approx(7)
    assert result['simulated_cost_usd'] == pytest.approx(7)
