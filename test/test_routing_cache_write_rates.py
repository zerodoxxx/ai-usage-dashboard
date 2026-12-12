"""Routing simulation prices cache writes sensibly when a destination lacks write rates."""

from __future__ import annotations

import pytest

from src.parsers.routing_simulator import simulate_model_routing
from src.pricing import PricingCatalog

M = 1_000_000

# Source rates are irrelevant to the simulated side; they only need to be known.
SOURCE = {"uncached_input": 10.0, "cached_input": 1.0, "output": 20.0}
DEST_BASE = {"uncached_input": 2.0, "cached_input": 0.2, "output": 8.0}


def _catalog() -> PricingCatalog:
    catalog = PricingCatalog()
    catalog.register("claude", "src-model", SOURCE)
    catalog.register("codex", "dest-absent", DEST_BASE)
    catalog.register("codex", "dest-generic", {**DEST_BASE, "cache_write": 3.0})
    catalog.register("codex", "dest-zero", {**DEST_BASE, "cache_write": 0.0})
    catalog.register(
        "codex", "dest-ttl", {**DEST_BASE, "cache_write_5m": 2.5, "cache_write_1h": 4.0}
    )
    catalog.register("codex", "dest-5m-only", {**DEST_BASE, "cache_write_5m": 2.5})
    catalog.register("codex", "dest-creation", {**DEST_BASE, "cache_creation": 5.0})
    catalog.register(
        "deepseek",
        "ds-tiered",
        {"uncached_input": 0.30, "cached_input": 0.006, "output": 1.20},
        off_peak_rates={"uncached_input": 0.15, "cached_input": 0.003, "output": 0.60},
    )
    return catalog


def _session(sid: str, created_at: str = "2026-12-01T10:00:00Z", **tokens: int) -> dict:
    cw_5m = tokens.get("cache_write_5m", 0)
    cw_1h = tokens.get("cache_write_1h", 0)
    cw = max(tokens.get("cache_write", 0), cw_5m + cw_1h)
    u, c, out = tokens.get("uncached_input", 0), tokens.get("cached_input", 0), tokens.get("output", 0)
    return {
        "id": sid,
        "tool": "claude-code",
        "model": "src-model",
        "created_at": created_at,
        "activity_at": created_at,
        "uncached_input": u,
        "cached_input": c,
        "cache_write": cw,
        "cache_write_5m": cw_5m,
        "cache_write_1h": cw_1h,
        "total_input": u + c + cw,
        "output": out,
        "total_tokens": u + c + cw + out,
        "call_count": 1,
    }


def _simulate(session_rows: list[dict], destination: str) -> dict:
    result = simulate_model_routing(
        session_rows,
        source_model="src-model",
        role="all",
        destination_model=destination,
        catalog=_catalog(),
    )
    assert result["ok"] is True, result
    return result


def _base_cost(u: int, c: int, out: int, rates: dict[str, float]) -> float:
    return (
        u * rates["uncached_input"] + c * rates["cached_input"] + out * rates["output"]
    ) / M


# generic (untyped remainder) 300k, 5m 200k, 1h 100k -> aggregate cache_write 600k
MIXED = {
    "uncached_input": 100_000,
    "cached_input": 400_000,
    "cache_write": 600_000,
    "cache_write_5m": 200_000,
    "cache_write_1h": 100_000,
    "output": 50_000,
}


def test_absent_write_rate_falls_back_to_uncached_input_rate_not_zero():
    result = _simulate([_session("s1", cache_write=500_000, uncached_input=100_000, output=10_000)],
                       "dest-absent")
    expected = _base_cost(100_000, 0, 10_000, DEST_BASE) + 500_000 * 2.0 / M
    assert result["simulated_cost_usd"] == pytest.approx(expected)
    # A write at the plain input rate carries no premium, so it adds no savings or loss.
    assert result["cache_preservation"]["simulated_cache_savings_usd"] == pytest.approx(0.0)


@pytest.mark.parametrize(
    ("destination", "generic", "rate_5m", "rate_1h"),
    [
        ("dest-absent", 2.0, 2.0, 2.0),  # nothing explicit: uncached input rate everywhere
        ("dest-generic", 3.0, 3.0, 3.0),  # explicit generic rate applies to all buckets
        ("dest-zero", 0.0, 0.0, 0.0),  # explicit zero is preserved, never overridden
        ("dest-ttl", 2.0, 2.5, 4.0),  # explicit TTL rates; untyped remainder falls back
        ("dest-5m-only", 2.0, 2.5, 2.0),  # missing 1h rate falls back, 5m explicit stays
        ("dest-creation", 5.0, 5.0, 5.0),  # cache_creation acts as the generic write rate
    ],
)
def test_mixed_buckets_use_explicit_rates_and_fall_back_only_where_absent(
    destination, generic, rate_5m, rate_1h
):
    result = _simulate([_session("mixed", **MIXED)], destination)
    expected = (
        _base_cost(100_000, 400_000, 50_000, DEST_BASE)
        + 300_000 * generic / M  # aggregate 600k minus the 5m/1h components: not double charged
        + 200_000 * rate_5m / M
        + 100_000 * rate_1h / M
    )
    assert result["simulated_cost_usd"] == pytest.approx(expected)
    # No-cache counterfactual: every input token at the regular input rate.
    uncached_cost = _base_cost(100_000 + 400_000 + 600_000, 0, 50_000, DEST_BASE)
    assert result["cache_preservation"]["simulated_cache_savings_usd"] == pytest.approx(
        uncached_cost - expected
    )


def test_deepseek_time_tiers_fall_back_to_the_effective_tier_input_rate():
    peak = _session("ds-peak", "2026-12-07T02:00:00Z", **MIXED)  # Monday 02:00 UTC
    off_peak = _session("ds-off", "2026-12-06T12:00:00Z", **MIXED)  # Sunday 12:00 UTC
    peak_result = _simulate([peak], "ds-tiered")
    off_result = _simulate([off_peak], "ds-tiered")

    def expected(u_rate: float, c_rate: float, o_rate: float) -> float:
        rates = {"uncached_input": u_rate, "cached_input": c_rate, "output": o_rate}
        # all 600k write tokens (300k generic + 200k 5m + 100k 1h) at the tier's input rate
        return _base_cost(100_000, 400_000, 50_000, rates) + 600_000 * u_rate / M

    assert peak_result["simulated_cost_usd"] == pytest.approx(expected(0.30, 0.006, 1.20))
    assert off_result["simulated_cost_usd"] == pytest.approx(expected(0.15, 0.003, 0.60))

    both = _simulate([peak, off_peak], "ds-tiered")
    assert both["simulated_cost_usd"] == pytest.approx(
        peak_result["simulated_cost_usd"] + off_result["simulated_cost_usd"]
    )
